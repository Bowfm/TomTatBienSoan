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
