"""RerunService — điều phối nghiệp vụ chạy lại đơn lẻ (`/api/file/<stem>/rerun`) và xử lý batch đồng bộ (`/api/process-batch`)."""
from __future__ import annotations

import threading
import time
from typing import Callable

from .. import STYLES
from .. import config as _cfg_mod
from ..checks import resolve_suspicious_status
from ..config import Config, clamp_workers
from ..llm import (
    bind_judge_all_accounts_context,
    get_configured_models,
    get_proxy_lock_summary,
    get_rpd_status,
    normalize_model_override,
)
from ..pipeline import sync_manual_label_metadata
from ..state import STATUS_ERROR, FileWorkspace
from ..textutil import count_words, nfc
from .batch_service import (
    BatchManager,
    _client_has_available_quota,
    _is_unrecoverable_batch_error,
    _primary_llm_step_for_rerun,
)
from .client_service import make_client
from .file_service import FileService


def _parse_int_cfg(cfg: Config, key: str, default: int) -> int:
    try:
        return max(0, int(cfg.get(key, default)))
    except (TypeError, ValueError):
        return default


def _parse_float_cfg(cfg: Config, key: str, default: float) -> float:
    try:
        return max(0.0, float(cfg.get(key, default)))
    except (TypeError, ValueError):
        return default


def execute_process_batch(
    cfg: Config,
    svc: FileService,
    mgr: BatchManager,
    payload: dict,
    *,
    default_mock: bool = False,
    client_factory: Callable = make_client,
) -> tuple[dict, int]:
    """Chạy AI đồng bộ theo danh sách file (dùng cho `/api/process-batch`)."""
    use_mock = bool(payload.get("mock", default_mock))
    force = bool(payload.get("force", False))
    allow_suspicious = bool(payload.get("allow_suspicious", False))
    stems = payload.get("stems") or []

    try:
        cfg.reload()
        client = client_factory(cfg, force_mock=use_mock)
    except RuntimeError as exc:
        return {"error": str(exc)}, 400

    files_map = svc.resolve_files()
    targets = (
        [files_map[s] for s in stems if s in files_map]
        if stems
        else list(files_map.values())
    )
    ran, skipped, skipped_suspicious, errs = [], [], [], []
    for p in targets:
        acquired, err_msg, job = mgr.reserve_rerun(p.stem, "all")
        if not acquired or job is None:
            skipped.append(p.name)
            errs.append(err_msg or f"{p.name}: đang được xử lý.")
            continue

        def _run_target(ev, path=p):
            max_auto_retries = _parse_int_cfg(cfg, "batch_auto_retries", 3)
            out = svc.process(
                path,
                client,
                force=force,
                cancel_event=ev,
                skip_suspicious=not allow_suspicious,
                allow_suspicious=allow_suspicious,
            )
            retry_cd_s = _parse_float_cfg(cfg, "batch_retry_cooldown_s", 15.0)
            eff_retry_cd = retry_cd_s if float(getattr(client, "backoff_max", 0.0) or 0.0) > 0.5 else 0.0
            attempt = 0
            while (
                attempt < max_auto_retries
                and isinstance(out, dict)
                and out.get("error")
                and not out.get("cancelled")
                and not out.get("suspicious_blocked")
                and not out.get("all_models_outage")
                and not ev.is_set()
                and str(((out.get("state") or {}).get("status")) or "") == STATUS_ERROR
                and not _is_unrecoverable_batch_error(str(out.get("error") or ""))
                and _client_has_available_quota(client)
            ):
                if eff_retry_cd > 0.0 and ev.wait(timeout=eff_retry_cd):
                    out = {"skipped": True, "cancelled": True, "error": f"Đã dừng {path.name}."}
                    break
                attempt += 1
                out = svc.process(
                    path,
                    client,
                    force=True,
                    restart=False,
                    cancel_event=ev,
                    skip_suspicious=not allow_suspicious,
                    allow_suspicious=allow_suspicious,
                )
            return out, 200

        res, _ = mgr.run_rerun_job(
            job,
            _run_target,
            lambda path=p: ({"skipped": True, "cancelled": True, "error": f"Đã dừng {path.name}."}, 200),
        )
        if res.get("skipped"):
            skipped.append(p.name)
            if res.get("suspicious_blocked"):
                skipped_suspicious.append(p.name)
        else:
            ran.append(p.name)
        if res.get("error"):
            errs.append(f"{p.name}: {res['error']}")
    return {
        "ok": True,
        "ran": ran,
        "skipped": skipped,
        "skipped_suspicious": skipped_suspicious,
        "errors": errs,
    }, 200


def _persist_screen_edits_before_rerun(
    svc: FileService,
    cfg: Config,
    docx_path,
    payload: dict,
    step: str | None,
    restart: bool,
) -> None:
    """Lưu tạm các chỉnh sửa trên màn hình trước khi chạy bước kế tiếp (không ghi đè khi restart từ đầu)."""
    if not (
        step in ("extract", "extract_abstract", "from_extract", "abstract", "from_abstract", "judge")
        or (step in (None, "all") and not restart)
    ):
        return
    ws = svc.get_workspace(docx_path)
    st = ws.load_state()
    changed = False
    if payload.get("style"):
        if sync_manual_label_metadata(st, payload["style"], cfg):
            changed = True
    if payload.get("extract") is not None and step in ("abstract", "from_abstract", "judge"):
        ext_d = st.setdefault("extract", {})
        new_ext_text = nfc(payload["extract"])
        ext_d["text"] = new_ext_text
        ext_d["words"] = count_words(new_ext_text)
        if isinstance(payload.get("selections"), dict):
            ext_d["selections"] = payload["selections"]
        if "custom_edited" in payload:
            ext_d["custom_edited"] = bool(payload["custom_edited"])
        u_comp = ws.load_units(copy_data=False)
        if u_comp:
            from ..checks import infer_excerpts_from_extract
            from ..units import normalize_excerpts

            if isinstance(payload.get("excerpts"), dict):
                exc_clean, _ = normalize_excerpts(u_comp, excerpts=payload["excerpts"])
            else:
                _, exc_clean = infer_excerpts_from_extract(u_comp, new_ext_text)
            exc_ser = {
                str(dn): {str(uid): list(sps) for uid, sps in sorted(umap.items()) if sps}
                for dn, umap in sorted(exc_clean.items())
                if umap
            }
            if exc_ser:
                ext_d["excerpts"] = exc_ser
            else:
                ext_d.pop("excerpts", None)
        total_w = ((u_comp or {}).get("budget") or {}).get("total_words", 0)
        if total_w:
            ext_d["compress"] = round(ext_d["words"] / total_w, 4)
        changed = True
    if payload.get("abstract") is not None and step == "judge":
        st.setdefault("abstract", {})["text"] = nfc(payload["abstract"])
        st["abstract"]["words"] = count_words(st["abstract"]["text"])
        changed = True
    if changed:
        ws.save_state(st)


def execute_file_rerun(
    cfg: Config,
    svc: FileService,
    mgr: BatchManager,
    stem: str,
    payload: dict,
    *,
    default_mock: bool = False,
    client_factory: Callable = make_client,
) -> tuple[dict, int]:
    """Chạy lại một bước (hoặc toàn bộ) bằng AI cho 1 file; tự xếp hàng chờ nếu đã đủ số luồng."""
    try:
        docx_path = svc.resolve_file(stem)
    except FileNotFoundError:
        return {"error": f"Không tìm thấy file '{stem}'."}, 404

    step = payload.get("step") or None
    use_mock = bool(payload.get("mock", default_mock))
    ignore_mismatch = bool(payload.get("ignore_mismatch", False))
    async_mode = bool(payload.get("async", False))
    confirm_suspicious = bool(payload.get("confirm_suspicious", False) or payload.get("allow_suspicious", False))
    raw_conc = payload.get("concurrency")
    restart = bool(payload["restart"]) if "restart" in payload else (step in (None, "all"))
    user_note = nfc(str(payload.get("note") or "")).strip()[:1000]

    cfg.reload()
    requested_concurrency: int | None = None
    if isinstance(raw_conc, str) and raw_conc.strip().lower() == "auto":
        requested_concurrency = clamp_workers(None, cfg)
    elif raw_conc not in (None, "", 0) and not isinstance(raw_conc, bool):
        try:
            parsed_c = int(raw_conc)
            if parsed_c > 0:
                requested_concurrency = parsed_c
        except (TypeError, ValueError):
            requested_concurrency = None

    raw_model = payload.get("model")
    model_override: str | None = None
    if raw_model not in (None, "", "auto"):
        if not isinstance(raw_model, str):
            return {
                "error": "Tham số 'model' phải là chuỗi tên model hợp lệ (hoặc 'auto').",
                "validation_error": True,
            }, 400
        cand_model = normalize_model_override(raw_model)
        if cand_model is not None:
            allowed_models = get_configured_models(cfg)
            if cand_model not in allowed_models:
                return {
                    "error": (
                        f"Model '{cand_model}' không nằm trong danh sách model được cấu hình "
                        f"({', '.join(allowed_models)})."
                    ),
                    "validation_error": True,
                }, 400
            model_override = cand_model

    allow_suspicious = confirm_suspicious
    ws_pre = FileWorkspace(cfg.work_dir, docx_path)
    has_state_pre = ws_pre.state_path.exists()
    st_pre = ws_pre.load_state() if has_state_pre else {}
    if step != "inspect":
        units_pre = ws_pre.load_units(copy_data=False)
        if units_pre is not None or has_state_pre:
            susp_info = resolve_suspicious_status(st_pre, units_pre, work_dir=cfg.work_dir)
            if susp_info["blocked_auto"]:
                if confirm_suspicious:
                    svc.set_suspicious_decision(stem, "valid")
                    allow_suspicious = True
                else:
                    return {
                        "error": (
                            f"File '{stem}.docx' đang ở trạng thái Nghi hủy và chưa được xác nhận hợp lệ. "
                            "Hãy xem nội dung file và chọn 'Hợp lệ' trước khi chạy AI."
                        ),
                        "suspicious_blocked": True,
                        "suspicious_reasons": susp_info["suspicious_reasons"],
                    }, 400

    if step in ("from_extract", "from_abstract"):
        eff_style = nfc(
            str(payload.get("style") if "style" in payload else (st_pre.get("label") or {}).get("value") or "")
        ).strip()
        if eff_style not in STYLES:
            target_vi = "Trích chọn" if step == "from_extract" else "Biên soạn"
            return {
                "error": (
                    f"Chưa có nhãn phong cách hợp lệ để chạy từ bước {target_vi}. "
                    "Hãy chọn phong cách hoặc chạy AI Gán nhãn trước."
                ),
                "validation_error": True,
            }, 400
        if step == "from_abstract":
            eff_extract = nfc(
                str(payload.get("extract") if "extract" in payload else (st_pre.get("extract") or {}).get("text") or "")
            ).strip()
            if not eff_extract:
                return {
                    "error": (
                        "Chưa có Bản trích chọn để chạy từ bước Biên soạn. "
                        "Hãy chọn câu hoặc chạy bước Trích chọn trước."
                    ),
                    "validation_error": True,
                }, 400

    busy_msg = mgr.check_stem_busy(stem)
    if busy_msg:
        return {"error": busy_msg, "already_running": True}, 409

    if _cfg_mod.get_llm_provider(cfg) == "openai_compat" and not use_mock:
        lock_sum = get_proxy_lock_summary(cfg)
        if lock_sum.get("all_locked"):
            if not lock_sum.get("has_schedule"):
                total_ep = int(lock_sum.get("total_endpoints") or 0)
                return {
                    "error": (
                        f"Tất cả {total_ep} tài khoản Proxy đều đang bị khóa tạm (chưa hẹn giờ mở). "
                        "Hãy mở khóa ít nhất 1 tài khoản trước khi chạy AI."
                    ),
                    "all_proxy_locked": True,
                }, 400
            if not async_mode:
                earliest = lock_sum.get("earliest_unlock") or {}
                return {
                    "error": (
                        f"Tất cả {lock_sum.get('total_endpoints')} tài khoản Proxy đều đang bị khóa tạm "
                        f"(tài khoản mở sớm nhất: {earliest.get('short_label')} lúc {earliest.get('unlock_at_vi')})."
                    ),
                    "all_proxy_locked": True,
                    "proxy_lock_has_schedule": True,
                }, 400

    try:
        client = client_factory(cfg, force_mock=use_mock)
    except RuntimeError as exc:
        return {"error": str(exc)}, 400
    if (
        not mgr.is_active
        and hasattr(client, "has_any_healthy_endpoint")
        and not client.has_any_healthy_endpoint()
        and hasattr(client, "reset_endpoint_health")
    ):
        client.reset_endpoint_health()

    llm_step = _primary_llm_step_for_rerun(step, cfg)
    acquired, err_msg, job = mgr.reserve_rerun(
        stem,
        step or "all",
        concurrency=requested_concurrency,
        client=client,
        llm_step=llm_step,
        allow_outage_queue=bool(async_mode and not model_override),
    )
    if not acquired or job is None:
        return {"error": err_msg, "already_running": True}, 409

    launched = False
    try:
        cancel_ev = job["cancel_ev"]
        if cancel_ev.is_set() or job.get("cancelled"):
            mgr.abort_unstarted_rerun(job["job_id"])
            rpd = get_rpd_status(cfg)
            detail = svc.get_file_detail(stem)
            return {
                "ok": False,
                "cancelled": True,
                "message": f"Đã dừng chạy AI cho {stem}.docx theo yêu cầu.",
                "state": detail["state"],
                "units": detail["units"],
                "versions": detail["versions"],
                "rpd_status": rpd,
            }, 200

        _persist_screen_edits_before_rerun(svc, cfg, docx_path, payload, step, restart)

        def _on_cancelled() -> tuple[dict, int]:
            rpd = get_rpd_status(cfg)
            detail = svc.get_file_detail(stem)
            return {
                "ok": False,
                "cancelled": True,
                "message": f"Đã dừng chạy AI cho {stem}.docx theo yêu cầu.",
                "state": detail["state"],
                "units": detail["units"],
                "versions": detail["versions"],
                "rpd_status": rpd,
            }, 200

        run_state = {
            "effective_step": step,
            "effective_restart": restart,
        }

        def _should_use_all_accounts_judge() -> bool:
            """BUG-140 / BUG-141 / BUG-143 / BUG-145: Khi người dùng bật tùy chọn `allow_pro_judge_backfill`,
            cho phép bước G-Eval của mọi thao tác chạy lại đơn lẻ (`judge`, `all`, `from_extract`, `from_abstract`)
            huy động toàn cụm TK mở (ưu tiên TK Edu lúc khỏe & rảnh; tự động chuyển sang TK Pro bằng model chính
            khi TK Edu đang cooldown từ chối/mất Thinking/hạ cấp/khóa tạm/bận, hoặc khi hệ thống rảnh / có TK Pro dư rảnh).
            Khi tắt tùy chọn này thì tuyệt đối chỉ dùng tài khoản Chuyên Chấm G-Eval."""
            eff_step_now = run_state["effective_step"]
            if use_mock or eff_step_now not in (None, "all", "from_extract", "from_abstract", "judge"):
                return False
            if getattr(client, "provider", "") != "openai_compat":
                return False
            if not bool((_cfg_mod.get_openai_compat_config(cfg) or {}).get("allow_pro_judge_backfill", False)):
                return False
            if not (hasattr(client, "has_exclusive_judge_owner") and client.has_exclusive_judge_owner()):
                return False
            if not mgr.has_active_non_judge_work(exclude_stem=stem) or mgr.has_idle_pro_surplus(
                client=client, exclude_stem=stem
            ):
                return True
            if hasattr(client, "get_step_wait_info"):
                try:
                    return client.get_step_wait_info("judge", allow_all_accounts=False) is not None
                except TypeError:
                    return client.get_step_wait_info("judge") is not None
            return False

        def _execute(ev: threading.Event) -> tuple[dict, int]:
            eff_step = run_state["effective_step"]
            eff_restart = run_state["effective_restart"]
            max_auto_retries = _parse_int_cfg(cfg, "batch_auto_retries", 3)
            # BUG-145: Truyền hàm đánh giá động để chốt đúng trạng thái TK Edu & checkbox
            # ngay tại thời điểm vào bước `step_judge` (sau khi Trích chọn / Biên soạn hoàn tất).
            with bind_judge_all_accounts_context(_should_use_all_accounts_judge):
                out = svc.process(
                    docx_path,
                    client,
                    force=True,
                    only_step=eff_step if eff_step != "all" else None,
                    ignore_mismatch=ignore_mismatch,
                    restart=eff_restart,
                    cancel_event=ev,
                    skip_suspicious=not allow_suspicious,
                    allow_suspicious=allow_suspicious,
                    user_note=user_note,
                    model_override=model_override,
                )
            retry_cd_s = _parse_float_cfg(cfg, "batch_retry_cooldown_s", 15.0)
            eff_retry_cd = retry_cd_s if float(getattr(client, "backoff_max", 0.0) or 0.0) > 0.5 else 0.0
            attempt = 0
            while (
                attempt < max_auto_retries
                and isinstance(out, dict)
                and out.get("error")
                and not out.get("cancelled")
                and not out.get("suspicious_blocked")
                and not out.get("validation_error")
                and not out.get("all_models_outage")
                and not out.get("all_proxy_locked")
                and not ev.is_set()
                and str(((out.get("state") or {}).get("status")) or "") == STATUS_ERROR
                and not _is_unrecoverable_batch_error(str(out.get("error") or ""))
                and _client_has_available_quota(client, model_override=model_override)
            ):
                if eff_retry_cd > 0.0 and ev.wait(timeout=eff_retry_cd):
                    return _on_cancelled()
                attempt += 1
                with bind_judge_all_accounts_context(_should_use_all_accounts_judge):
                    out = svc.process(
                        docx_path,
                        client,
                        force=True,
                        only_step=eff_step if eff_step != "all" else None,
                        ignore_mismatch=ignore_mismatch,
                        restart=False if eff_step in (None, "all") else eff_restart,
                        cancel_event=ev,
                        skip_suspicious=not allow_suspicious,
                        allow_suspicious=allow_suspicious,
                        user_note=user_note,
                        model_override=model_override,
                    )
            if isinstance(out, dict) and out.get("all_models_outage"):
                if eff_step in (None, "all"):
                    run_state["effective_restart"] = False
                elif eff_step == "from_extract" and out.get("failed_step") == "abstract":
                    run_state["effective_step"] = "from_abstract"
                    job["llm_step"] = "abstract"
            rpd = get_rpd_status(cfg)
            detail = svc.get_file_detail(stem)
            if out.get("suspicious_blocked"):
                return {
                    "error": (
                        f"File '{stem}.docx' đang ở trạng thái Nghi hủy và chưa được xác nhận hợp lệ. "
                        "Hãy xem nội dung file và chọn 'Hợp lệ' trước khi chạy AI."
                    ),
                    "suspicious_blocked": True,
                    "suspicious_reasons": out.get("suspicious_reasons") or [],
                    "state": detail["state"],
                    "units": detail["units"],
                    "versions": detail["versions"],
                    "rpd_status": rpd,
                }, 400
            if out.get("cancelled"):
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": f"Đã dừng chạy AI cho {stem}.docx theo yêu cầu.",
                    "state": detail["state"],
                    "units": detail["units"],
                    "versions": detail["versions"],
                    "rpd_status": rpd,
                }, 200
            if out.get("error"):
                err_resp: dict = {
                    "error": out["error"],
                    "state": detail["state"],
                    "units": detail["units"],
                    "versions": detail["versions"],
                    "rpd_status": rpd,
                }
                if out.get("all_models_outage"):
                    err_resp["all_models_outage"] = True
                    err_resp["outage_retry_after_s"] = float(out.get("outage_retry_after_s") or 0.0)
                    err_resp["outage_models"] = list(out.get("outage_models") or [])
                if out.get("failed_step"):
                    err_resp["failed_step"] = out["failed_step"]
                return err_resp, 400
            resp: dict = {
                "ok": True,
                "state": detail["state"],
                "units": detail["units"],
                "versions": detail["versions"],
                "rpd_status": rpd,
                "model_override": model_override or "",
            }
            if out.get("judge_skipped_reason"):
                resp["judge_skipped_reason"] = out["judge_skipped_reason"]
            if step in ("label", "label_extract"):
                resp["label_changed"] = bool(out.get("label_changed"))
                resp["previous_label"] = out.get("previous_label", "")
                resp["new_label"] = out.get("new_label", "")
            return resp, 200

        if async_mode:
            was_queued = (job["status"] == "queued")
            queue_pos = mgr.get_queue_position(job["job_id"]) if was_queued else 0
            queue_reason = str(job.get("lane_queue_reason") or "") if was_queued else ""
            allowed_workers = mgr.get_allowed_workers(requested_concurrency)
            was_outage_paused = bool(was_queued and job.get("outage_waiting"))
            outage_rem_s = (
                max(0, int(round(float(job.get("outage_until") or 0.0) - time.time())))
                if was_outage_paused
                else 0
            )
            launched = True
            threading.Thread(
                target=mgr.run_rerun_job,
                args=(job, _execute, _on_cancelled),
                daemon=True,
                name=f"tomtat_rerun_{stem}",
            ).start()
            bst = mgr.status()
            return {
                "ok": True,
                "accepted": True,
                "job_id": job["job_id"],
                "stem": stem,
                "step": step or "all",
                "model_override": model_override or "",
                "queued": was_queued,
                "queue_position": queue_pos,
                "queue_reason": queue_reason,
                "outage_paused": was_outage_paused,
                "outage_pause_remaining_s": outage_rem_s,
                "active_workers": bst.get("active_worker_count", 0),
                "allowed_workers": allowed_workers,
                "batch_status": bst,
            }, 202

        launched = True
        return mgr.run_rerun_job(job, _execute, _on_cancelled)
    finally:
        if not launched:
            mgr.abort_unstarted_rerun(job["job_id"])
