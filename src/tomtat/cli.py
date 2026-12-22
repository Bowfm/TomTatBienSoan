"""Giao diện dòng lệnh (CLI) cho công cụ tomtat."""
from __future__ import annotations

import argparse
import concurrent.futures
import sys
import threading
import time
import webbrowser
from pathlib import Path

from .config import Config, VALID_LLM_PROVIDERS, clamp_workers, get_llm_provider, get_pool_scaling
from .llm import get_configured_models, get_provider_summary, normalize_model_override
from .pipeline import STEPS_ORDER
from .services import FileService, make_client
from .services.batch_service import _client_has_available_quota, _is_unrecoverable_batch_error
from .state import STATUS_ERROR
from .textutil import configure as configure_textutil


def _setup_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def _build_client(cfg: Config, mock: bool):
    """Tạo client qua cùng đường với Web (services.make_client), chỉ khác cách báo lỗi."""
    try:
        return make_client(cfg, force_mock=mock)
    except RuntimeError as exc:
        sys.exit(f"LỖI: {exc}")


def _print_file_summary(idx: int, total: int, res: dict) -> None:
    st = res["state"]
    if res.get("suspicious_blocked"):
        reasons = "; ".join(res.get("suspicious_reasons") or st.get("suspicious_reasons") or [])
        print(
            f"[{idx}/{total}] {st['file']}: BỎ QUA TỰ ĐỘNG (NGHI HỦY — chờ bạn xem và xác nhận hợp lệ"
            f"{f': {reasons}' if reasons else ''})"
        )
        return
    if res.get("skipped"):
        print(f"[{idx}/{total}] {st['file']}: BỎ QUA (đã ở trạng thái '{st['status_vi']}'; dùng --force để chạy lại)")
        return
    chk = st.get("checks") or {}
    m = chk.get("metrics") or {}
    lb = (st.get("label") or {}).get("value") or "(chưa có)"
    conf = (st.get("label") or {}).get("confidence") or ""
    ratio_str = f"{m.get('ratio_name', 'B/T')}={m['ratio']:.2f}" if m.get("ratio") is not None else ""
    geval = (st.get("judge") or {}).get("average")
    geval_str = f" | G-Eval={geval}" if geval is not None else ""
    print(
        f"[{idx}/{total}] {st['file']} -> {st['status_vi'].upper()} | "
        f"Nhãn: {lb} ({conf}) | "
        f"Từ: gốc {m.get('total_words', 0)}, trích {m.get('extract_words', 0)} "
        f"(Compress={m.get('compress', 0):.2f}), biên soạn {m.get('abstract_words', 0)} ({ratio_str})"
        f"{geval_str} | Lỗi: {chk.get('n_errors', 0)}, Cảnh báo: {chk.get('n_warnings', 0)}"
    )
    for fl in st.get("flags") or []:
        print(f"    ! Cờ lưu ý: {fl}")
    stale = st.get("stale_steps") or []
    if stale:
        reason = f"{st['stale_reason']}. " if st.get("stale_reason") else ""
        print(f"    ! Cần chỉnh sửa lại các phần khác: {reason}{', '.join(stale)}")
    for iss in (chk.get("issues") or [])[:5]:
        if iss.get("level") in ("error", "warning"):
            print(f"    - [{iss.get('level_vi')}] {iss.get('message')}")


def _apply_cli_provider(args: argparse.Namespace, cfg: Config) -> None:
    raw_prov = str(getattr(args, "provider", "") or "").strip().lower()
    if raw_prov and raw_prov in VALID_LLM_PROVIDERS:
        llm_sec = cfg.get("llm")
        merged = dict(llm_sec) if isinstance(llm_sec, dict) else {}
        merged["provider"] = raw_prov
        cfg["llm"] = merged
        setattr(cfg, "_cli_provider_override", raw_prov)


def cmd_process(args: argparse.Namespace, cfg: Config) -> int:
    _apply_cli_provider(args, cfg)
    service = FileService(cfg)
    target = Path(args.target) if args.target else cfg.input_dir
    if not target.is_absolute():
        target = (Path.cwd() / target).resolve()
    files = service.discover_files(target)
    if not files:
        print(f"Không tìm thấy file .docx nào trong: {target}")
        return 1

    sc = cfg.get("sentence_split", {})
    configure_textutil(sc.get("abbreviations"), sc.get("heading_words"))

    # Nếu chỉ chạy bước inspect thì không cần API key → dùng mock client
    client = _build_client(cfg, mock=args.mock or args.only == "inspect")

    user_note = str(getattr(args, "note", "") or "").strip()[:1000]
    raw_model = str(getattr(args, "model", "") or "").strip()
    model_override = normalize_model_override(raw_model)
    if model_override is not None:
        allowed_models = get_configured_models(cfg)
        if model_override not in allowed_models:
            print(
                f"LỖI: Model '{model_override}' không nằm trong danh sách model cấu hình "
                f"({', '.join(allowed_models)})."
            )
            return 2

    scaling = get_pool_scaling(cfg)
    raw_w = args.workers if args.workers is not None else cfg.get("workers")
    is_int_w = isinstance(raw_w, int) and not isinstance(raw_w, bool)
    workers = clamp_workers(raw_w if is_int_w else None, cfg)
    if is_int_w and raw_w > workers and scaling.get("max_workers"):
        print(f"[!] Yêu cầu {raw_w} luồng vượt trần max_workers={scaling['max_workers']} trong config.yaml -> dùng {workers} luồng.")
    prov_info = get_provider_summary(cfg)
    provider = get_llm_provider(cfg)
    eff_model_lbl = model_override or ("mock" if args.mock else prov_info.get("primary_model") or cfg["gemini"]["model"])
    if provider == "openai_compat" and not args.mock:
        pool_lbl = f"proxy={prov_info.get('base_url')}"
    else:
        pool_lbl = f"pool={scaling['key_count']} keys"
    print(
        f"Bắt đầu xử lý {len(files)} file (luồng song song={workers}, {pool_lbl}, "
        f"model={eff_model_lbl}{f' [khóa cứng]' if model_override else ''}"
        f"{f', chỉ bước={args.only}' if args.only else ''})..."
    )

    allow_susp = bool(getattr(args, "allow_suspicious", False))
    results_by_path: dict[Path, dict] = {}
    if workers == 1 or len(files) == 1:
        for i, fpath in enumerate(files, start=1):
            r = service.process(
                fpath, client, force=args.force, only_step=args.only,
                ignore_mismatch=args.ignore_mismatch,
                skip_suspicious=not allow_susp,
                allow_suspicious=allow_susp,
                user_note=user_note,
                model_override=model_override,
            )
            _print_file_summary(i, len(files), r)
            results_by_path[fpath] = r
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            fut_map = {
                pool.submit(
                    service.process, fpath, client,
                    force=args.force, only_step=args.only,
                    ignore_mismatch=args.ignore_mismatch,
                    skip_suspicious=not allow_susp,
                    allow_suspicious=allow_susp,
                    user_note=user_note,
                    model_override=model_override,
                ): fpath
                for fpath in files
            }
            for i, fut in enumerate(concurrent.futures.as_completed(fut_map), start=1):
                fpath = fut_map[fut]
                r = fut.result()
                _print_file_summary(i, len(files), r)
                results_by_path[fpath] = r

    raw_retries = cfg.get("batch_auto_retries", 3)
    try:
        max_auto_retries = max(0, int(raw_retries))
    except (TypeError, ValueError):
        max_auto_retries = 3
    raw_cd = cfg.get("batch_retry_cooldown_s", 15.0)
    try:
        retry_cd_s = max(0.0, float(raw_cd))
    except (TypeError, ValueError):
        retry_cd_s = 15.0

    for retry_round in range(1, max_auto_retries + 1):
        if not _client_has_available_quota(client, model_override=model_override):
            break
        retry_paths = [
            fpath
            for fpath in files
            if (
                fpath in results_by_path
                and str(((results_by_path[fpath].get("state") or {}).get("status")) or "") == STATUS_ERROR
                and not _is_unrecoverable_batch_error(str(results_by_path[fpath].get("error") or ""))
            )
        ]
        if not retry_paths:
            break
        client_backoff = float(getattr(client, "backoff_max", 0.0) or 0.0)
        if client_backoff > 0.5:
            outage_wait = max(
                (float(results_by_path[fp].get("outage_retry_after_s") or 0.0) for fp in retry_paths),
                default=0.0,
            )
            eff_wait = max(retry_cd_s, outage_wait)
            if eff_wait > 0.0:
                print(f"\n[Hạ nhiệt] Nghỉ {int(round(eff_wait))}s trước vòng tự phục hồi {retry_round}/{max_auto_retries} để bảo toàn RPD...")
                time.sleep(eff_wait)
        print(f"\n[Tự phục hồi vòng {retry_round}/{max_auto_retries}] Chạy lại {len(retry_paths)} file gặp lỗi tạm thời...")
        for idx, fpath in enumerate(retry_paths, start=1):
            if not _client_has_available_quota(client, model_override=model_override):
                break
            r = service.process(
                fpath,
                client,
                force=True,
                only_step=args.only,
                ignore_mismatch=args.ignore_mismatch,
                restart=False,
                skip_suspicious=not allow_susp,
                allow_suspicious=allow_susp,
                user_note=user_note,
                model_override=model_override,
            )
            _print_file_summary(idx, len(retry_paths), r)
            results_by_path[fpath] = r

    results = [results_by_path[fpath] for fpath in files if fpath in results_by_path]
    counts: dict[str, int] = {}
    for r in results:
        st_name = r["state"]["status_vi"]
        counts[st_name] = counts.get(st_name, 0) + 1
    summary = ", ".join(f"{k}: {v}" for k, v in counts.items())
    print(f"\nHoàn tất. Tổng kết trạng thái: {summary}")
    return 0


def _free_port_windows(port: int) -> None:
    """Tự động đóng các tiến trình cũ đang giữ cổng `port` trước khi khởi động server mới."""
    import os
    import subprocess

    my_pid = os.getpid()
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"],
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
        pids: set[int] = set()
        target_suffix = f":{port}"
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(target_suffix) and parts[3].upper() == "LISTENING":
                try:
                    pid = int(parts[4])
                    if pid > 0 and pid != my_pid:
                        pids.add(pid)
                except ValueError:
                    pass
        for pid in pids:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    except Exception:  # noqa: BLE001
        pass


def cmd_review(args: argparse.Namespace, cfg: Config) -> int:
    _apply_cli_provider(args, cfg)
    from .web import create_app
    from .web.app import get_startup_update_info

    host = "127.0.0.1"
    port = int(args.port or cfg.get("review", {}).get("port", 8765))
    _free_port_windows(port)
    app = create_app(cfg, mock=args.mock)
    try:
        started_ep = float(app.config.get("TOMTAT_STARTED_EPOCH") or 0.0)
        FileService(cfg).cleanup_orphaned_running_states(
            active_stems=set(),
            server_started_epoch=started_ep if started_ep > 0 else None,
        )
        app.config["_TOMTAT_ORPHANS_CLEANED_EPOCH"] = app.config.get("TOMTAT_STARTED_EPOCH")
    except Exception:  # noqa: BLE001
        pass
    threading.Thread(
        target=get_startup_update_info,
        args=(app,),
        daemon=True,
        name="startup-update-check",
    ).start()
    url = f"http://{host}:{port}"
    print(f"Đang mở giao diện duyệt tại {url} (nhấn Ctrl+C để dừng)...")
    if not args.no_browser and cfg.get("review", {}).get("open_browser", True):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)  # threaded: cần cho SSE
    return 0


def cmd_export(args: argparse.Namespace, cfg: Config) -> int:
    service = FileService(cfg)
    result = service.export_batch(args.targets, include_drafts=args.include_drafts)
    for d in result["details"]:
        if d["status"] == "exported":
            info = d["info"]
            print(
                f"[ĐÃ XUẤT] {info['output']} (nhãn='{info.get('style', '')}', trích={info['extract_words']}w, "
                f"biên soạn={info['abstract_words']}w, giữ nguyên {info['rows_kept']} hàng trên)"
            )
        elif d["status"] == "blocked":
            print(f"[CHẶN] {d['file']}: còn {d['errors']} LỖI cơ học, không thể xuất.")
        elif d["status"] == "error":
            print(f"[LỖI] {d['file']}: {d['error']}")

    print(
        f"\nKết quả xuất: thành công {result['exported']}, "
        f"bỏ qua {result['skipped']}, lỗi/chặn {result['failed']}."
    )
    return 0 if result["failed"] == 0 else 1


def cmd_status(args: argparse.Namespace, cfg: Config) -> int:
    service = FileService(cfg)
    rows = service.get_status_rows()
    if not rows:
        print(f"Chưa có file nào trong '{cfg.input_dir}' hoặc '{cfg.work_dir}'.")
        return 0

    header = (
        f"{'TÊN FILE':<18} {'LOẠI':<5} {'TRẠNG THÁI':<15} {'NHÃN PHONG CÁCH':<22} "
        f"{'GỐC':>5} {'TRÍCH':>5} {'BSOẠN':>5} {'COMP':>6} {'TỈ LỆ':<11} {'G-EVAL':>6} {'LỖI/CB':>7}"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        comp_s = f"{r['compress']:.2f}" if isinstance(r["compress"], (int, float)) and r["compress"] else "—"
        ge_s = f"{r['geval']:.2f}" if isinstance(r["geval"], (int, float)) else "—"
        err_w = f"{r['n_errors']}/{r['n_warnings']}"
        print(
            f"{r['file'][:18]:<18} {r['kind'] + '(' + str(r['n_docs']) + ')':<5} "
            f"{r['status_vi']:<15} {(r['label'] or '—')[:22]:<22} "
            f"{r['total_words']:>5} {r['extract_words']:>5} {r['abstract_words']:>5} "
            f"{comp_s:>6} {(r['ratio_display'] or '—'):<11} {ge_s:>6} {err_w:>7}"
        )
        if r["warnings"]:
            print(f"   ↳ Cảnh báo: {r['warnings'][:140]}{'...' if len(r['warnings']) > 140 else ''}")

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status_vi"]] = counts.get(r["status_vi"], 0) + 1
    print("-" * len(header))
    print("Tổng hợp:", ", ".join(f"{k}: {v}" for k, v in counts.items()))
    if args.report:
        xlsx_path, csv_path = service.write_reports()
        print(f"Đã ghi báo cáo: {xlsx_path} và {csv_path}")
    return 0


def cmd_report(args: argparse.Namespace, cfg: Config) -> int:
    service = FileService(cfg)
    out = Path(args.out) if args.out else None
    xlsx_path, csv_path = service.write_reports(out_xlsx=out)
    print(f"Đã xuất báo cáo tổng hợp:\n  - Excel: {xlsx_path}\n  - CSV  : {csv_path}")
    return 0


def cmd_versions(args: argparse.Namespace, cfg: Config) -> int:
    service = FileService(cfg)
    stem = Path(args.target).stem
    try:
        if args.save:
            detail = service.get_file_detail(stem)
            st = detail["state"]
            res = service.save_draft(
                stem=stem,
                style=(st.get("label") or {}).get("value", ""),
                extract=(st.get("extract") or {}).get("text", ""),
                abstract=(st.get("abstract") or {}).get("text", ""),
                selections=(st.get("extract") or {}).get("selections"),
                note=args.note or "Lưu thủ công (CLI)",
                custom_edited=bool((st.get("extract") or {}).get("custom_edited", False)),
                create_version=True,
            )
            print(f"Đã lưu phiên bản v{res['version']:03d} cho {stem}.docx.")
            return 0
        if args.rollback is not None:
            ver = None if args.rollback == "previous" else int(args.rollback)
            res = service.restore_draft(stem=stem, version=ver)
            print(
                f"Đã rollback {stem}.docx về v{res['restored_from']:03d} "
                f"(ghi thành phiên bản mới v{res['version']:03d})."
            )
            return 0
        info = service.get_file_versions(stem)
    except (FileNotFoundError, ValueError) as exc:
        print(f"LỖI: {exc}", file=sys.stderr)
        return 1

    versions = info["versions"]
    if not versions:
        print(f"{stem}.docx: chưa có phiên bản nào được lưu.")
        return 0
    print(
        f"Lịch sử phiên bản của {stem}.docx (hiện tại: v{info['current_version']:03d}):"
    )
    for v in versions:
        ver_num = int(v.get("version") or 0)
        mark = "*" if ver_num == info["current_version"] and not info["has_unsaved_changes"] else " "
        lb = (v.get("label") or {}).get("value") or "—"
        ew = (v.get("extract") or {}).get("words", 0)
        aw = (v.get("abstract") or {}).get("words", 0)
        chk = v.get("checks_summary") or {}
        ok_str = "Đạt" if chk.get("ok") else f"Lỗi:{chk.get('n_errors', 0)}"
        note_str = f" — {v['note']}" if v.get("note") else ""
        print(
            f" {mark} v{ver_num:03d} | {v.get('saved_at', '')} | {v.get('source', '')} | "
            f"{lb} | trích {ew}w, bsoạn {aw}w | {ok_str}{note_str}"
        )
    return 0


def _resolve_cli_key_selector(keys: list[str], selector: str) -> str | None:
    """Tìm key theo số thứ tự (`1` / `#1`), `key_id` (`k_1_xxxx`), 4 ký tự cuối, hoặc chuỗi key gốc."""
    from .llm.base import _safe_key_id

    sel = (selector or "").strip()
    if not sel or not keys:
        return None
    if sel in keys:
        return sel
    idx_str = sel[1:] if sel.startswith("#") else sel
    if idx_str.isdigit():
        idx = int(idx_str)
        if 1 <= idx <= len(keys):
            return keys[idx - 1]
    for k in keys:
        if _safe_key_id(k) == sel:
            return k
    tail_matches = [k for k in keys if (k[-4:] if len(k) > 6 else "***") == sel]
    if len(tail_matches) == 1:
        return tail_matches[0]
    if len(tail_matches) > 1:
        raise ValueError(
            f"Có {len(tail_matches)} API key cùng kết thúc bằng '{sel}'; hãy truyền Key # (vd --key 1) hoặc key_id."
        )
    return None


def cmd_rpd(args: argparse.Namespace, cfg: Config) -> int:
    from .config import get_api_keys
    from .llm import get_key_rpd_details
    from .llm.base import _safe_key_id
    from .services.batch_service import lock_rpd_quota, unlock_rpd_quota

    if getattr(args, "lock", False) and getattr(args, "unlock", False):
        print("Lỗi: Không thể dùng đồng thời --lock và --unlock.", file=sys.stderr)
        return 2

    target_key_id: str | None = None
    if getattr(args, "key", ""):
        all_keys = get_api_keys()
        try:
            resolved_key = _resolve_cli_key_selector(all_keys, args.key)
        except ValueError as exc:
            print(f"Lỗi: {exc}", file=sys.stderr)
            return 2
        if not resolved_key:
            print(f"Lỗi: Không tìm thấy API key khớp '{args.key}' trong cấu hình hiện hành.", file=sys.stderr)
            return 2
        target_key_id = _safe_key_id(resolved_key)

    if getattr(args, "lock", False):
        if not target_key_id:
            print("Lỗi: Khi dùng --lock bắt buộc phải chỉ định --key (vd: --key 1 hoặc --key k_1_xxxx).", file=sys.stderr)
            return 2
        perm_arg: bool | None = None
        if getattr(args, "permanent", False):
            perm_arg = True
        elif getattr(args, "today_only", False):
            perm_arg = False
        res = lock_rpd_quota(
            cfg,
            key_id=target_key_id,
            model=args.model or None,
            permanent=perm_arg,
            note=getattr(args, "note", "") or "",
        )
        scope_vi = f"trên model {args.model}" if args.model else "trên TOÀN BỘ model"
        print(f"Đã khóa thủ công key ({scope_vi}; {res['locked']} mục). Hệ thống sẽ không gọi key này nữa.")

    if args.unlock:
        res = unlock_rpd_quota(
            cfg,
            key_id=target_key_id,
            model=args.model or None,
            include_manual=bool(getattr(args, "include_manual", False)),
        )
        print(f"Đã mở khóa {res['unlocked']} mục RPD/cooldown.")

    details = get_key_rpd_details(cfg)
    disabled_cnt = int(details.get("disabled_keys_count") or 0)
    manual_cnt = int(details.get("manual_locked_keys_count") or 0)
    manual_pair_cnt = int(details.get("manual_locked_pairs_count") or 0)
    active_cnt = int(details.get("active_key_count", details["key_count"]))
    zero_cnt = int(details.get("zero_quota_suspected_count") or 0)
    dis_note = f" | Bị khóa/suspended: {disabled_cnt} (còn hoạt động: {active_cnt})" if disabled_cnt else ""
    man_note = (
        f" | Khóa thủ công: {manual_cnt} key"
        + (f" + {manual_pair_cnt} cặp" if manual_pair_cnt else "")
        + (f" (còn hoạt động: {active_cnt})" if not disabled_cnt and manual_cnt else "")
        if (manual_cnt or manual_pair_cnt)
        else ""
    )
    zero_note = f" | Nghi 0 quota vùng: {zero_cnt}" if zero_cnt else ""
    print(
        f"Chu kỳ RPD: {details['cycle_date']} (reset: {details['next_reset_local']}) | "
        f"Tổng keys: {details['key_count']}{dis_note}{man_note}{zero_note}"
    )
    if disabled_cnt:
        dis_labels = ", ".join(str(x.get("key_label") or "") for x in (details.get("disabled_keys") or []))
        print(f"[CẢNH BÁO] {disabled_cnt} API key đang bị Google khóa/vô hiệu hóa (đã cách ly qua reset 15:00 VN): {dis_labels}")
    if manual_cnt or manual_pair_cnt:
        mk_labels = ", ".join(str(x.get("key_label") or "") for x in (details.get("manual_locked_keys") or []))
        mp_labels = ", ".join(f"{x.get('key_label')}@{x.get('model')}" for x in (details.get("manual_locked_pairs") or []))
        parts_man = [p for p in (f"cả key: {mk_labels}" if mk_labels else "", f"theo model: {mp_labels}" if mp_labels else "") if p]
        print(f"[KHÓA THỦ CÔNG] Hệ thống đang chặn gọi tới: {'; '.join(parts_man)}")
    if zero_cnt:
        z_labels = ", ".join(str(x.get("key_label") or "") for x in (details.get("zero_quota_keys") or []))
        print(f"[CẢNH BÁO] {zero_cnt} API key nghi project bị cấp quota=0 theo vùng (OK=0): {z_labels}")
    for m_info in details["models"]:
        qps_note = f", QPS={m_info.get('qps_429_used', 0)}" if m_info.get("qps_429_used") else ""
        reg_note = (
            f", RPM_vùng={m_info.get('regional_rpm_429_used', 0)}"
            if m_info.get("regional_rpm_429_used")
            else ""
        )
        bg_note = (
            f", 429_nền={m_info.get('bg_429_used', 0)}"
            if m_info.get("bg_429_used")
            else ""
        )
        print(
            f" - {m_info['model']}: tổng {m_info['used']}/{m_info['limit']} "
            f"(OK={m_info['ok_used']}, 503/Timeout/Hủy={m_info['transient_used']}{qps_note}{reg_note}{bg_note}) | "
            f"còn {m_info['available_keys']}/{details['key_count']} key"
        )
    models_to_show = [args.model] if args.model else [m["model"] for m in details["models"]]
    for row in details["keys"]:
        parts = []
        for m in models_to_show:
            cell = row["models"].get(m)
            if not cell:
                continue
            if (
                args.exhausted_only
                and not cell["exhausted"]
                and not cell["strikes_429"]
                and cell.get("status") not in ("cooldown_regional_rpm", "cooldown_bg_overload")
            ):
                continue
            qps_cell = f", QPS={cell['qps_429_count']}, gửi={cell['total_sent_with_qps']}" if cell.get("qps_429_count") else ""
            reg_cell = (
                f", RPM_vùng={cell['regional_rpm_429_count']}"
                if cell.get("regional_rpm_429_count")
                else ""
            )
            bg_cell = (
                f", 429_nền={cell['bg_429_count']}"
                if cell.get("bg_429_count")
                else ""
            )
            parts.append(
                f"{m}=[{cell['status_vi']}; OK={cell['ok_used']}, 503/TO={cell['transient_used']}{qps_cell}{reg_cell}{bg_cell}, "
                f"tổng={cell['used']}/{cell['rpd_limit']}]"
            )
        if parts:
            print(f"  {row['key_label']}: " + " | ".join(parts))
    return 0


def cmd_archive(args: argparse.Namespace, cfg: Config) -> int:
    """Lưu kho batch theo ngày, tra cứu, đối chiếu báo cáo chấm điểm Excel và khôi phục bài không đạt."""
    from .services.archive_service import ArchiveService, parse_stems_text
    from .state import read_json

    svc = ArchiveService(cfg)
    action = getattr(args, "archive_action", "")

    if action == "save":
        stems = list(args.stems) if getattr(args, "stems", None) else None
        try:
            res = svc.archive_batch(
                stems=stems,
                mode=args.mode,
                include_drafts=bool(args.include_drafts),
                batch_date=args.date or None,
                tag=args.tag or "",
                custom_batch_id=getattr(args, "name", "") or "",
                note=args.note or "",
                clear_after=bool(args.clear),
                source="cli",
            )
        except ValueError as exc:
            print(f"LỖI: {exc}", file=sys.stderr)
            return 2
        if res["archived_count"] == 0:
            print(
                f"Không có file nào đủ điều kiện lưu kho (đã bỏ qua {res['skipped_count']} file "
                "chưa xử lý/hủy bài/chưa duyệt; dùng --include-drafts nếu muốn lưu cả bài nháp)."
            )
            return 0
        size_mb = res["size_bytes"] / (1024 * 1024)
        extra_clear = f" | Đã dọn {res['cleared_count']} file đã lưu khỏi workspace" if res["cleared_count"] else ""
        print(
            f"[ĐÃ LƯU KHO] Batch '{res['batch_id']}': lưu {res['archived_count']} file "
            f"(tổng trong batch: {res.get('total_in_batch', res['archived_count'])}, dung lượng: {size_mb:.2f} MB)"
            f"{extra_clear}."
        )
        print(f"  Thư mục: {res['batch_dir']}")
        return 0

    if action == "list":
        data = svc.list_batches()
        batches = data.get("batches") or []
        if not batches:
            print(f"Chưa có batch nào trong '{data['archive_dir']}'.")
            return 0
        tot_mb = data["total_size_bytes"] / (1024 * 1024)
        print(
            f"Kho lưu trữ batch: {data['archive_dir']} "
            f"({data['total_batches']} batch | {data['total_unique_stems']} bài duy nhất | {tot_mb:.2f} MB)"
        )
        print(f"{'MÃ BATCH':<24} {'SỐ BÀI':>6} {'DUYỆT':>6} {'NHÁP':>5} {'COMP TB':>8} {'DUNG LƯỢNG':>10} {'COMMIT':<9} GHI CHÚ")
        print("-" * 92)
        for b in batches:
            comp_s = f"{b['avg_compress']:.1%}" if isinstance(b.get("avg_compress"), (int, float)) else "—"
            sz_mb = f"{int(b.get('size_bytes') or 0) / (1024 * 1024):.2f} MB"
            note_s = str(b.get("note") or "")[:36]
            print(
                f"{str(b.get('batch_id') or '')[:24]:<24} "
                f"{int(b.get('file_count') or 0):>6} "
                f"{int(b.get('approved_count') or 0):>6} "
                f"{int(b.get('draft_count') or 0):>5} "
                f"{comp_s:>8} {sz_mb:>10} {str(b.get('git_commit') or '—')[:8]:<9} {note_s}"
            )
        return 0

    if action == "lookup":
        res = svc.lookup_stem(args.query)
        matches = res.get("matches") or []
        if not matches:
            print(f"Không tìm thấy bài nào khớp '{args.query}' trong kho archive/.")
            return 0
        print(f"Tìm thấy {len(matches)} bài khớp '{args.query}':")
        for m in matches:
            hist_str = ", ".join(
                f"{h['batch_id']} ({h.get('style') or '—'}, comp={h['compress']:.1%})"
                if isinstance(h.get("compress"), (int, float))
                else f"{h['batch_id']} ({h.get('style') or '—'})"
                for h in (m.get("history") or [])
            )
            print(f"  - {m['stem']} ({m['versions_count']} bản): {hist_str}")
        return 0

    if action == "analyze":
        excel_p = Path(args.excel)
        if not excel_p.is_absolute():
            excel_p = (Path.cwd() / excel_p).resolve()
        failed_stems: list[str] | None = None
        if getattr(args, "failed_file", ""):
            fp = Path(args.failed_file)
            if not fp.is_absolute():
                fp = (Path.cwd() / fp).resolve()
            if not fp.is_file():
                print(f"LỖI: Không tìm thấy file danh sách lỗi: {fp}", file=sys.stderr)
                return 2
            failed_stems = parse_stems_text(fp.read_text(encoding="utf-8-sig"))
        batch_ids = (
            [b.strip() for b in str(args.batches).split(",") if b.strip()]
            if getattr(args, "batches", "")
            else None
        )
        try:
            rep = svc.analyze_grading_report(
                excel_p,
                failed_stems=failed_stems,
                batch_ids=batch_ids,
                report_name=args.name or "",
                save_report=not bool(args.no_save),
                sync_memory=bool(args.sync_memory),
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"LỖI: {exc}", file=sys.stderr)
            return 2

        ov = rep["overview"]
        print(
            f"[ĐỐI CHIẾU] {rep['excel_file']}: khớp {ov['matched_total']} bài | "
            f"Đạt {ov['passed_count']} ({ov['pass_rate']:.1%}) | "
            f"Không đạt {ov['failed_count']} (có trong kho: {ov['archived_failed_count']})"
        )
        if rep["by_metric"]:
            top_m = ", ".join(f"{k}={v}" for k, v in rep["by_metric"].items())
            print(f"  Tiêu chí trượt: {top_m}")
        if rep.get("memory_sync"):
            ms = rep["memory_sync"]
            print(
                f"  Đã đồng bộ bộ nhớ học: gắn eval_failed={ms.get('marked_failed', 0)}, "
                f"gỡ cờ={ms.get('cleared_passed', 0)}."
            )
        if rep.get("saved_report_md"):
            print(f"  Báo cáo Markdown: {rep['saved_report_md']}")
            print(f"  Dữ liệu JSON    : {rep['saved_report_json']}")
        return 0

    if action == "restore":
        target_stems = list(args.stems or [])
        eval_notes: dict[str, str] = {}
        if getattr(args, "from_report", ""):
            rp = Path(args.from_report)
            if not rp.is_absolute():
                rp = (Path.cwd() / rp).resolve()
            rep_data = read_json(rp)
            if not isinstance(rep_data, dict):
                print(f"LỖI: Không đọc được file báo cáo JSON: {rp}", file=sys.stderr)
                return 2
            for item in rep_data.get("failed_details") or []:
                st_k = str(item.get("stem") or "").strip()
                if st_k and item.get("can_restore", True):
                    if st_k not in target_stems:
                        target_stems.append(st_k)
                    if item.get("summary_note"):
                        eval_notes[st_k] = str(item["summary_note"])
        if not target_stems:
            print("LỖI: Cần truyền ít nhất 1 stem hoặc --from-report <file.json>.", file=sys.stderr)
            return 2
        try:
            res = svc.restore_files(
                target_stems,
                batch_id=args.batch or None,
                mode=args.mode,
                overwrite=bool(args.overwrite),
                eval_notes=eval_notes,
            )
        except ValueError as exc:
            print(f"LỖI: {exc}", file=sys.stderr)
            return 2
        print(
            f"[KHÔI PHỤC] Chế độ={res['mode']} | Thành công: {res['restored_count']} | "
            f"Bỏ qua (đã có trong input/): {res['skipped_existing_count']} | "
            f"Chưa có trong kho: {res['missing_in_archive_count']}"
        )
        if res["skipped_existing"]:
            print("  Bỏ qua (dùng --overwrite để ghi đè):", ", ".join(res["skipped_existing"][:15]))
        if res["missing_in_archive"]:
            print("  Không có trong archive/:", ", ".join(res["missing_in_archive"][:15]))
        return 0

    if action == "rename":
        try:
            res = svc.rename_batch(
                args.batch_id,
                args.new_batch_id,
                new_note=args.note if args.note is not None else None,
            )
        except (FileNotFoundError, ValueError, OSError) as exc:
            print(f"LỖI: {exc}", file=sys.stderr)
            return 2
        print(f"[ĐÃ ĐỔI TÊN] {res['old_batch_id']} -> {res['batch_id']} (ngày: {res['date']})")
        return 0

    print("LỖI: Thiếu hành động archive (save | list | lookup | rename | analyze | restore).", file=sys.stderr)
    return 2


def cmd_eval(args: argparse.Namespace, cfg: Config) -> int:
    """Quản lý kho dữ liệu bài đã chấm (`work/eval_corpus.sqlite`): nhập `.docx` + Excel, xem tổng quan, phân tích sâu."""
    from .eval_opt import (
        build_corpus_analysis,
        get_eval_corpus_summary,
        import_graded_corpus,
        load_calibration,
        predict_file_risk_live,
        render_corpus_analysis_markdown,
        run_calibration,
        set_calibration_enabled,
    )
    from .services.archive_service import parse_stems_text
    from .state import write_json_atomic

    action = str(getattr(args, "eval_action", "") or "").strip().lower()
    work_dir = cfg.work_dir

    if action == "status":
        s = get_eval_corpus_summary(work_dir)
        if not s["exists"]:
            print(f"Chưa khởi tạo kho dữ liệu chấm điểm ({s['db_path']}). Dùng `tomtat eval import ...` để nhập.")
            return 0
        print(
            f"[KHO ĐÃ CHẤM] {s['db_path']} | {s['reports_count']} báo cáo | "
            f"Đạt: {s['verified_pass']} | Không đạt: {s['verified_fail']} ({s['pass_rate']:.2%}) | "
            f"Chưa chấm: {s['ungraded']} | Cặp Trượt→Đạt: {s['paired_improvements']}"
        )
        for rep in s["reports"]:
            print(
                f"  - {rep['report_id']} ({rep['imported_at']}): "
                f"Đạt={rep['matched_pass']}, Không đạt={rep['matched_fail']} ({rep['pass_rate']:.1%}), "
                f"Chưa chấm={rep['ungraded_count']} [{rep['excel_file'] or 'danh sách tay'}]"
            )
        return 0

    if action == "import":
        excel_p = None
        if getattr(args, "excel", ""):
            excel_p = Path(args.excel)
            if not excel_p.is_absolute():
                excel_p = (Path.cwd() / excel_p).resolve()
            if not excel_p.is_file():
                print(f"LỖI: Không tìm thấy file Excel báo cáo: {excel_p}", file=sys.stderr)
                return 2

        docx_dirs: list[Path] = []
        for raw_d in (getattr(args, "docx_dir", None) or []):
            dp = Path(raw_d)
            if not dp.is_absolute():
                dp = (Path.cwd() / dp).resolve()
            docx_dirs.append(dp)

        arch_dir = None
        if getattr(args, "from_archive", False):
            arch_dir = cfg.archive_dir

        if not docx_dirs and not arch_dir:
            print("LỖI: Cần truyền ít nhất một `--docx-dir <thư_mục>` hoặc `--from-archive`.", file=sys.stderr)
            return 2

        passed_stems = None
        if getattr(args, "passed_file", ""):
            pf = Path(args.passed_file)
            if not pf.is_absolute():
                pf = (Path.cwd() / pf).resolve()
            passed_stems = parse_stems_text(pf.read_text(encoding="utf-8-sig"))

        failed_stems = None
        if getattr(args, "failed_file", ""):
            ff = Path(args.failed_file)
            if not ff.is_absolute():
                ff = (Path.cwd() / ff).resolve()
            failed_stems = parse_stems_text(ff.read_text(encoding="utf-8-sig"))

        write_passed = getattr(args, "write_passed_list", "") or None
        if write_passed:
            wp = Path(write_passed)
            if not wp.is_absolute():
                wp = (Path.cwd() / wp).resolve()
            write_passed = wp

        res = import_graded_corpus(
            work_dir,
            cfg,
            excel_path=excel_p,
            docx_dirs=docx_dirs or None,
            archive_dir=arch_dir,
            passed_stems=passed_stems,
            failed_stems=failed_stems,
            report_name=getattr(args, "name", "") or "",
            include_ungraded=not bool(getattr(args, "graded_only", False)),
            sync_memory=not bool(getattr(args, "no_sync_memory", False)),
            write_passed_list_to=write_passed,
            recompute_features=bool(getattr(args, "recompute", False)),
        )
        print(
            f"[EVAL IMPORT] report={res['report_id']} | phát hiện={res['total_discovered']} .docx "
            f"(cache={res['cache_hits']}, bỏ qua={res['skipped_count']})"
        )
        print(
            f"  Đạt: {res['imported_pass']} | Không đạt: {res['imported_fail']} "
            f"(tỷ lệ Đạt: {res['pass_rate']:.2%}) | Chưa chấm: {res['imported_ungraded']}"
        )
        if res.get("memory_sync"):
            ms = res["memory_sync"]
            print(
                f"  Đồng bộ learned_memory.json: thêm={ms.get('inserted', 0)}, cập nhật={ms.get('updated', 0)}, "
                f"tổng verified_pass={ms.get('verified_pass_total', 0)}, verified_fail={ms.get('verified_fail_total', 0)}"
            )
        if write_passed:
            print(f"  Đã ghi danh sách file Đạt: {write_passed}")
        return 0

    if action == "analyze":
        rep_id = (getattr(args, "report_id", "") or "").strip() or None
        analysis = build_corpus_analysis(work_dir, report_id=rep_id)
        ov = analysis["overview"]
        if ov["total_graded"] == 0:
            print("Chưa có bài đã chấm nào trong kho eval_corpus.sqlite. Hãy chạy `tomtat eval import` trước.")
            return 0
        md = render_corpus_analysis_markdown(analysis)
        out_md = getattr(args, "out", "") or ""
        if out_md:
            op = Path(out_md)
            if not op.is_absolute():
                op = (Path.cwd() / op).resolve()
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(md, encoding="utf-8")
            write_json_atomic(op.with_suffix(".json"), analysis)
            print(f"[EVAL ANALYZE] Tổng={ov['total_graded']} | Đạt={ov['verified_pass']} ({ov['pass_rate']:.2%}) | Không đạt={ov['verified_fail']}")
            print(f"  Đã lưu báo cáo: {op}")
            print(f"  Đã lưu JSON   : {op.with_suffix('.json')}")
        else:
            print(md)
        return 0

    if action == "calibrate":
        if getattr(args, "disable", False):
            try:
                cal = set_calibration_enabled(work_dir, False)
            except FileNotFoundError as exc:
                print(f"LỖI: {exc}", file=sys.stderr)
                return 2
            print(f"[EVAL CALIBRATE] Đã TẮT hồ sơ hiệu chỉnh ({work_dir / 'eval_calibration.json'}).")
            return 0

        rep_id = (getattr(args, "report_id", "") or "").strip() or None
        apply_flag = not bool(getattr(args, "no_apply", False))
        l2_val = float(getattr(args, "l2", 10.0) or 10.0)
        try:
            cal = run_calibration(
                work_dir,
                cfg,
                report_id=rep_id,
                apply=apply_flag,
                l2_reg=l2_val,
            )
        except ValueError as exc:
            print(f"LỖI: {exc}", file=sys.stderr)
            return 2

        status_vi = "ĐANG BẬT (đã áp dụng)" if cal.get("enabled") else "CHỈ THỬ NGHIỆM (chưa bật)"
        print(
            f"[EVAL CALIBRATE] run=#{cal.get('run_id')} | {status_vi} | "
            f"n={cal['sample_count']} (Đạt={cal['pass_count']}, Trượt={cal['fail_count']}, {cal['pass_rate']:.2%})"
        )
        print("  Mô hình dự báo rủi ro (5-fold Stratified CV):")
        for m_name in ("rouge", "geval", "bartscore"):
            m = (cal.get("risk_models") or {}).get(m_name) or {}
            if m.get("mode") == "l2_logistic":
                hm = m.get("high_risk_metrics") or {}
                wm = m.get("warn_metrics") or {}
                act_s = "ACTIVE" if m.get("active") else f"INACTIVE ({m.get('reason')})"
                print(
                    f"    - {m_name:9s} [{act_s}]: CV AUC={m.get('cv_auc'):.3f}, AP={m.get('cv_ap'):.3f}, "
                    f"Brier={m.get('cv_brier'):.4f} | "
                    f"High(thr={m.get('high_risk_threshold'):.2f}): Recall={hm.get('recall', 0):.1%}, "
                    f"Prec={hm.get('precision', 0):.1%}, FPR={hm.get('fpr', 0):.1%} | "
                    f"Warn(thr={m.get('warn_threshold'):.2f}): Recall={wm.get('recall', 0):.1%}, FPR={wm.get('fpr', 0):.1%}"
                )
            else:
                print(f"    - {m_name:9s} [HEURISTIC]: {m.get('reason')}")

        bt = cal.get("backtest") or {}
        bp = bt.get("on_verified_pass") or {}
        bf = bt.get("on_verified_fail_all") or {}
        br = bt.get("on_rouge_fail") or {}
        bg = bt.get("on_geval_fail") or {}
        print("  Backtest tổng hợp (0 API vs luật ERROR cũ):")
        print(
            f"    - Trên {bf.get('total', 0)} bài Trượt     : "
            f"ERROR cũ={bf.get('current_error_caught', 0)} ({bf.get('current_error_rate', 0):.1%}) -> "
            f"HighRisk={bf.get('high_risk_flagged', 0)} ({bf.get('high_risk_rate', 0):.1%}), "
            f"Med+High={bf.get('medium_or_high_flagged', 0)} ({bf.get('medium_or_high_rate', 0):.1%})"
        )
        print(
            f"    - Trên {br.get('total', 0)} bài trượt ROUGE : "
            f"HighRisk={br.get('high_risk_flagged', 0)} ({br.get('high_risk_rate', 0):.1%}) | "
            f"Trên {bg.get('total', 0)} bài trượt G-Eval: HighRisk={bg.get('high_risk_flagged', 0)} ({bg.get('high_risk_rate', 0):.1%})"
        )
        print(
            f"    - Trên {bp.get('total', 0)} bài Đạt (FPR) : "
            f"ERROR cũ={bp.get('current_error_caught', 0)} ({bp.get('current_error_rate', 0):.1%}) | "
            f"HighRisk={bp.get('high_risk_flagged', 0)} ({bp.get('high_risk_rate', 0):.1%}), "
            f"Med+High={bp.get('medium_or_high_flagged', 0)} ({bp.get('medium_or_high_rate', 0):.1%})"
        )
        segs = (cal.get("budget_profile") or {}).get("segments") or {}
        changed_segs = [
            v for k, v in sorted(segs.items())
            if not k.startswith("*|") and (v.get("mid_scale") != 1.0 or v.get("high_scale") != 1.0)
        ]
        if changed_segs:
            print(f"  Phân khúc ngân sách được tinh chỉnh ({len(changed_segs)} nhóm):")
            for seg in changed_segs[:12]:
                print(
                    f"    - {seg['style']:20s} | {seg['length_bucket']:10s} (n={seg['n']:3d}, Đạt={seg['pass_rate']:.1%}): "
                    f"mid {seg['base_target_mid']}->{seg['target_mid']}w, high {seg['base_target_high']}->{seg['target_high']}w"
                )
        return 0

    if action == "predict":
        cal = load_calibration(work_dir)
        if not isinstance(cal, dict) or not cal.get("enabled", False):
            print("Chưa có hồ sơ hiệu chỉnh đang bật. Hãy chạy `tomtat eval calibrate` trước.", file=sys.stderr)
            return 2
        from .services import FileService
        from .state import FileWorkspace

        svc = FileService(cfg)
        target_stems = [Path(str(s)).stem for s in (getattr(args, "stems", None) or []) if str(s).strip()]
        if target_stems:
            docx_paths = [svc.resolve_file(s) for s in target_stems]
        else:
            docx_paths = sorted(cfg.input_dir.glob("*.docx"))

        if not docx_paths:
            print("Không có file .docx nào trong input/ để dự báo.")
            return 0

        results: list[tuple[float, str, dict]] = []
        for dp in docx_paths:
            ws = FileWorkspace(work_dir, dp)
            st = ws.load_state()
            u = ws.load_units()
            if not u:
                continue
            ext_t = str((st.get("extract") or {}).get("text") or "").strip()
            abs_t = str((st.get("abstract") or {}).get("text") or "").strip()
            if not ext_t:
                continue
            style_v = str((st.get("label") or {}).get("value") or "").strip()
            pred = predict_file_risk_live(
                u,
                style_v,
                ext_t,
                abs_t,
                cfg,
                work_dir=work_dir,
                stage="full" if abs_t else "extract",
            )
            results.append((float(pred.get("pass_prob") if pred.get("pass_prob") is not None else 1.0), dp.stem, pred))

        if not results:
            print("Chưa có file nào đã trích chọn/biên soạn trong work/ để dự báo.")
            return 0

        results.sort(key=lambda x: (x[0], x[1]))
        limit_n = len(results) if getattr(args, "all", False) else int(getattr(args, "top", 25) or 25)
        high_c = sum(1 for _, _, p in results if p["risk_level"] == "high")
        med_c = sum(1 for _, _, p in results if p["risk_level"] == "medium")
        low_c = sum(1 for _, _, p in results if p["risk_level"] == "low")
        print(f"[DỰ BÁO ĐẠT] {len(results)} bài | Đỏ (rủi ro cao): {high_c} | Vàng (cần rà): {med_c} | Xanh (an toàn): {low_c}")
        for prob, stem, pred in results[:limit_n]:
            lvl_vi = {"high": "ĐỎ  ", "medium": "VÀNG", "low": "XANH"}.get(pred["risk_level"], "????")
            r_p = f"{pred['rouge_fail_prob']:.0%}" if pred["rouge_fail_prob"] is not None else "-"
            g_p = f"{pred['geval_fail_prob']:.0%}" if pred["geval_fail_prob"] is not None else "-"
            reason = (pred.get("top_reasons") or ["Không phát hiện rủi ro nổi bật."])[0]
            print(f"  [{lvl_vi}] {stem:10s} | Đạt={prob:5.1%} (P_rouge={r_p:>4s}, P_geval={g_p:>4s}) | {reason}")
        return 0

    if action == "distill":
        from .llm import MockClient
        from .services import FileService, build_client

        svc = FileService(cfg)
        client = MockClient(cfg) if getattr(args, "mock", False) else build_client(cfg, force_mock=False)
        try:
            res = svc.distill_rules_with_ai(client)
        except Exception as exc:  # noqa: BLE001
            print(f"LỖI đúc kết quy tắc: {exc}", file=sys.stderr)
            return 2
        dr = (res.get("summary") or {}).get("distilled_rules") or {}
        print(
            f"[EVAL DISTILL] model={res.get('model_used')} ({res.get('duration_s')}s) | "
            f"cặp đối chiếu={res.get('contrastive_pairs_used', 0)}"
        )
        print(
            f"  Quy tắc: nhãn={len(dr.get('label_rules') or [])}, trích chọn={len(dr.get('extract_rules') or [])}, "
            f"biên soạn={len(dr.get('abstract_rules') or [])}, hiệu chỉnh G-Eval={len(dr.get('judge_calibration_notes') or [])}"
        )
        if dr.get("summary"):
            print(f"  Tóm tắt: {dr['summary']}")
        return 0

    print("LỖI: Thiếu hành động eval (status | import | analyze | calibrate | predict | distill).", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tomtat",
        description="Bộ công cụ tự động hóa hoàn thiện file .docx cho dự án Tóm tắt - Biên soạn.",
    )
    p.add_argument("--config", default=None, help="Đường dẫn file config.yaml")
    sub = p.add_subparsers(dest="command", required=True)

    # process
    p_proc = sub.add_parser("process", help="Chạy pipeline tự động cho các file trong input/")
    p_proc.add_argument("target", nargs="?", default=None, help="File .docx hoặc thư mục cần xử lý")
    p_proc.add_argument(
        "--only",
        choices=(*STEPS_ORDER, "label_extract", "extract_abstract", "from_extract", "from_abstract"),
        default=None,
        help="Chỉ chạy một bước hoặc chạy nối tiếp từ một bước",
    )
    p_proc.add_argument("--force", action="store_true", help="Chạy lại ngay cả khi đã hoàn thành")
    p_proc.add_argument("--mock", action="store_true", help="Chạy ở chế độ giả lập (không gọi Gemini)")
    p_proc.add_argument("--workers", type=int, default=None, help="Số luồng xử lý song song")
    p_proc.add_argument(
        "--provider",
        choices=VALID_LLM_PROVIDERS,
        default=None,
        help="Chọn tạm nhà cung cấp AI cho phiên chạy này (gemini | openai_compat)",
    )
    p_proc.add_argument("--model", default="", help="Khóa cứng một model đã cấu hình (vd gemini-4-hydrogen hoặc gemini-pro)")
    p_proc.add_argument("--note", default="", help="Ghi chú bổ sung gửi cho AI ở bước chạy lại")
    p_proc.add_argument("--ignore-mismatch", action="store_true", help="Bỏ qua cảnh báo lệch cấu trúc")
    p_proc.add_argument("--allow-suspicious", action="store_true", help="Cho phép chạy cả các file có dấu hiệu nghi hủy")
    p_proc.set_defaults(func=cmd_process)

    # review
    p_rev = sub.add_parser("review", help="Mở giao diện web để duyệt và chỉnh sửa nháp")
    p_rev.add_argument("--port", type=int, default=None, help="Cổng chạy server (mặc định 8765)")
    p_rev.add_argument("--no-browser", action="store_true", help="Không tự động mở trình duyệt")
    p_rev.add_argument("--mock", action="store_true", help="Chạy review ở chế độ giả lập")
    p_rev.add_argument(
        "--provider",
        choices=VALID_LLM_PROVIDERS,
        default=None,
        help="Chọn tạm nhà cung cấp AI cho phiên duyệt web này (gemini | openai_compat)",
    )
    p_rev.set_defaults(func=cmd_review)

    # export
    p_exp = sub.add_parser("export", help="Ghi kết quả đã duyệt ra thư mục output/")
    p_exp.add_argument("targets", nargs="*", default=None, help="Danh sách tên file cần xuất")
    p_exp.add_argument("--include-drafts", action="store_true", help="Xuất cả các file mới có nháp (chưa duyệt)")
    p_exp.set_defaults(func=cmd_export)

    # status
    p_stat = sub.add_parser("status", help="Xem bảng tổng quan trạng thái các file")
    p_stat.add_argument("--report", action="store_true", help="Cập nhật lại file baocao.xlsx")
    p_stat.set_defaults(func=cmd_status)

    # report
    p_rep = sub.add_parser("report", help="Xuất lại file báo cáo baocao.xlsx và baocao.csv")
    p_rep.add_argument("--out", default=None, help="Đường dẫn file Excel đích")
    p_rep.set_defaults(func=cmd_report)

    # versions
    p_ver = sub.add_parser("versions", help="Xem, lưu và rollback phiên bản của một file")
    p_ver.add_argument("target", help="Tên file (.docx) hoặc stem cần xem/rollback")
    p_ver.add_argument("--save", action="store_true", help="Lưu trạng thái hiện tại thành version mới")
    p_ver.add_argument("--note", default="", help="Ghi chú khi lưu version mới")
    p_ver.add_argument(
        "--rollback",
        nargs="?",
        const="previous",
        default=None,
        help="Rollback về version trước (mặc định) hoặc số version chỉ định",
    )
    p_ver.set_defaults(func=cmd_versions)

    # rpd
    p_rpd = sub.add_parser("rpd", help="Xem trạng thái còn/hết RPD của từng model theo từng API key")
    p_rpd.add_argument("--model", default="", help="Lọc/khóa/mở theo tên model cụ thể")
    p_rpd.add_argument("--exhausted-only", action="store_true", help="Chỉ hiện các key đang bị khóa hoặc có cảnh báo 429")
    p_rpd.add_argument("--key", default="", help="Chọn API key cụ thể theo số thứ tự (vd: 1, #1), key_id (k_1_xxxx) hoặc 4 ký tự cuối")
    p_rpd.add_argument("--lock", action="store_true", help="Tự khóa thủ công --key (mặc định giữ qua reset 15:00 VN nếu không truyền --model)")
    p_rpd.add_argument("--permanent", action="store_true", help="Khi dùng --lock --model: khóa vĩnh viễn qua cả reset 15:00 VN tới khi tự mở")
    p_rpd.add_argument("--today-only", action="store_true", help="Khi dùng --lock: chỉ khóa hết chu kỳ hôm nay tới 15:00 VN")
    p_rpd.add_argument("--note", default="", help="Ghi chú lý do khi tự khóa thủ công (--lock)")
    p_rpd.add_argument("--unlock", action="store_true", help="Mở khóa trạng thái hết RPD/cooldown hiện tại")
    p_rpd.add_argument("--include-manual", action="store_true", help="Khi dùng --unlock hàng loạt: mở khóa cả các mục bạn đã tự khóa thủ công")
    p_rpd.set_defaults(func=cmd_rpd)

    # archive
    p_arch = sub.add_parser("archive", help="Lưu kho batch theo ngày, đối chiếu báo cáo chấm điểm và khôi phục bài không đạt")
    arch_sub = p_arch.add_subparsers(dest="archive_action", required=True)

    p_arch_save = arch_sub.add_parser("save", help="Chốt & lưu các file đã làm vào archive/YYYY-MM-DD-<N>file[_tag]/")
    p_arch_save.add_argument("stems", nargs="*", default=None, help="Danh sách stem cụ thể (bỏ trống = toàn bộ file đủ điều kiện)")
    p_arch_save.add_argument("--mode", choices=("approved", "all"), default="approved", help="Mặc định 'approved' (chỉ bài đã duyệt/xuất); 'all' để lưu kèm bài nháp")
    p_arch_save.add_argument("--include-drafts", action="store_true", help="Lưu kèm cả các bài mới có nháp (da_co_nhap)")
    p_arch_save.add_argument("--date", default="", help="Ngày batch tùy chỉnh (YYYY-MM-DD, mặc định hôm nay)")
    p_arch_save.add_argument("--tag", default="", help="Nhãn đợt tùy chọn (vd: dot16 -> 2026-12-08-120file_dot16)")
    p_arch_save.add_argument("--name", default="", help="Tên thư mục batch tùy chỉnh (ghi đè quy tắc tự đặt tên)")
    p_arch_save.add_argument("--note", default="", help="Ghi chú cho batch lưu trữ")
    p_arch_save.add_argument("--clear", action="store_true", help="Dọn sạch CHỈ những file đã lưu thành công khỏi input/, output/, work/")
    p_arch_save.set_defaults(func=cmd_archive)

    p_arch_rename = arch_sub.add_parser("rename", help="Đổi tên một batch đã lưu trong archive/")
    p_arch_rename.add_argument("batch_id", help="Mã batch hiện tại (vd: 2026-12-11-120file_dot18)")
    p_arch_rename.add_argument("new_batch_id", help="Mã batch mới (vd: 2026-12-10-120file_dot18)")
    p_arch_rename.add_argument("--note", default=None, help="Cập nhật lại ghi chú batch (tùy chọn)")
    p_arch_rename.set_defaults(func=cmd_archive)

    p_arch_list = arch_sub.add_parser("list", help="Liệt kê toàn bộ các batch đã lưu trong archive/")
    p_arch_list.set_defaults(func=cmd_archive)

    p_arch_lookup = arch_sub.add_parser("lookup", help="Tra cứu nhanh lịch sử lưu kho của 1 stem")
    p_arch_lookup.add_argument("query", help="Tên file hoặc một phần stem (vd: S104910)")
    p_arch_lookup.set_defaults(func=cmd_archive)

    p_arch_analyze = arch_sub.add_parser("analyze", help="Đối chiếu file Excel báo cáo chấm điểm với kho archive/")
    p_arch_analyze.add_argument("excel", help="Đường dẫn file Excel báo cáo chấm điểm (sheet ĐƠN / LỖI)")
    p_arch_analyze.add_argument("--failed-file", default="", help="Đường dẫn file failed_files.txt (tùy chọn)")
    p_arch_analyze.add_argument("--batches", default="", help="Lọc theo mã batch phân tách bởi dấu phẩy (vd: 2026-12-08,2026-12-09)")
    p_arch_analyze.add_argument("--name", default="", help="Tên báo cáo lưu vào report/")
    p_arch_analyze.add_argument("--sync-memory", action="store_true", help="Tự động cập nhật cờ eval_failed trong work/learned_memory.json")
    p_arch_analyze.add_argument("--no-save", action="store_true", help="Không ghi file .md/.json ra thư mục report/")
    p_arch_analyze.set_defaults(func=cmd_archive)

    p_arch_restore = arch_sub.add_parser("restore", help="Khôi phục bài từ archive/ về input/ để làm lại")
    p_arch_restore.add_argument("stems", nargs="*", default=None, help="Danh sách stem cần khôi phục")
    p_arch_restore.add_argument("--from-report", default="", help="Đọc danh sách bài không đạt từ file JSON báo cáo đối chiếu")
    p_arch_restore.add_argument("--batch", default="", help="Lấy từ mã batch cụ thể (mặc định: bản mới nhất)")
    p_arch_restore.add_argument("--mode", choices=("clean", "with_draft"), default="clean", help="'clean' (mặc định: file gốc sạch) hoặc 'with_draft' (kèm nháp cũ)")
    p_arch_restore.add_argument("--overwrite", action="store_true", help="Cho phép ghi đè nếu file đã tồn tại trong input/")
    p_arch_restore.set_defaults(func=cmd_archive)

    # eval (kho bài đã chấm & tối ưu tỷ lệ đạt)
    p_eval = sub.add_parser("eval", help="Nhập kho .docx đã chấm + Excel báo cáo và phân tích tối ưu tỷ lệ đạt")
    eval_sub = p_eval.add_subparsers(dest="eval_action", required=True)

    p_eval_st = eval_sub.add_parser("status", help="Xem thống kê kho bài đã chấm (work/eval_corpus.sqlite)")
    p_eval_st.set_defaults(func=cmd_eval)

    p_eval_imp = eval_sub.add_parser("import", help="Nhập các file .docx đã chấm và báo cáo Excel vào work/eval_corpus.sqlite")
    p_eval_imp.add_argument("--excel", default="", help="Đường dẫn file Excel báo cáo chấm điểm (sheet ĐƠN / ĐA / LỖI)")
    p_eval_imp.add_argument("--docx-dir", action="append", default=[], help="Thư mục chứa file .docx (quét đệ quy, có thể truyền nhiều lần)")
    p_eval_imp.add_argument("--from-archive", action="store_true", help="Nhập thêm các file đã xuất từ kho archive/")
    p_eval_imp.add_argument("--passed-file", default="", help="File danh sách stem Đạt (tùy chọn)")
    p_eval_imp.add_argument("--failed-file", default="", help="File danh sách stem Không đạt (tùy chọn)")
    p_eval_imp.add_argument("--name", default="", help="Tên đợt/báo cáo (mặc định lấy từ tên file Excel)")
    p_eval_imp.add_argument("--write-passed-list", default="", help="Xuất danh sách stem Đạt ra file .txt")
    p_eval_imp.add_argument("--graded-only", action="store_true", help="Chỉ lưu bài Đạt/Không đạt, bỏ qua bài chưa chấm")
    p_eval_imp.add_argument("--no-sync-memory", action="store_true", help="Không đồng bộ sang work/learned_memory.json")
    p_eval_imp.add_argument("--recompute", action="store_true", help="Tính lại toàn bộ đặc trưng (bỏ qua cache SHA-256)")
    p_eval_imp.set_defaults(func=cmd_eval)

    p_eval_ana = eval_sub.add_parser("analyze", help="Phân tích định lượng tập Đạt vs Không đạt trong kho eval_corpus.sqlite")
    p_eval_ana.add_argument("--report-id", default="", help="Chỉ phân tích 1 đợt báo cáo cụ thể (bỏ trống = toàn bộ kho)")
    p_eval_ana.add_argument("--out", default="", help="Đường dẫn file .md xuất báo cáo (tự kèm file .json)")
    p_eval_ana.set_defaults(func=cmd_eval)

    p_eval_cal = eval_sub.add_parser("calibrate", help="Hiệu chỉnh ngân sách theo phân khúc & huấn luyện bộ dự báo rủi ro 5-fold CV (0 API)")
    p_eval_cal.add_argument("--report-id", default="", help="Chỉ hiệu chỉnh trên 1 đợt báo cáo cụ thể (bỏ trống = toàn bộ kho)")
    p_eval_cal.add_argument("--no-apply", action="store_true", help="Chỉ chạy kiểm định thử nghiệm, chưa bật áp dụng vào pipeline")
    p_eval_cal.add_argument("--disable", action="store_true", help="Tắt hồ sơ hiệu chỉnh hiện có (hoàn tác về ngân sách mặc định)")
    p_eval_cal.add_argument("--l2", type=float, default=10.0, help="Hệ số điều chuẩn L2 cho mô hình Logistic (mặc định 10.0)")
    p_eval_cal.set_defaults(func=cmd_eval)

    p_eval_pred = eval_sub.add_parser("predict", help="Dự báo xác suất Đạt & rủi ro trượt (0 API) cho các bài đang có trong input/")
    p_eval_pred.add_argument("stems", nargs="*", default=None, help="Danh sách stem cụ thể (bỏ trống = toàn bộ bài đã có nháp trong input/)")
    p_eval_pred.add_argument("--top", type=int, default=25, help="Số bài rủi ro cao nhất cần hiển thị (mặc định 25)")
    p_eval_pred.add_argument("--all", action="store_true", help="Hiển thị toàn bộ danh sách bài")
    p_eval_pred.set_defaults(func=cmd_eval)

    p_eval_dis = eval_sub.add_parser("distill", help="Đúc kết Sổ tay quy tắc đối chiếu (Đạt vs Không đạt) gồm cả extract_rules & judge_calibration_notes")
    p_eval_dis.add_argument("--mock", action="store_true", help="Chạy giả lập (--mock, 0 API)")
    p_eval_dis.set_defaults(func=cmd_eval)

    return p


def main(argv: list[str] | None = None) -> int:
    _setup_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    from .config import load_config
    cfg = load_config(args.config)
    return args.func(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
