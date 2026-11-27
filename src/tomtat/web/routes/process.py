"""Blueprint: process — xử lý AI hàng loạt và chạy lại file."""
from __future__ import annotations

import json
import threading
import time

from flask import Blueprint, Response, current_app, jsonify, request

from ... import STYLES
from ...checks import resolve_suspicious_status
from ...config import clamp_workers
from ...llm import get_configured_models, get_rpd_status, normalize_model_override
from ...pipeline import sync_manual_label_metadata
from ...services.batch_service import (
    _client_has_available_quota,
    _is_unrecoverable_batch_error,
    _primary_llm_step_for_rerun,
)
from ...services.file_service import FileService
from ...state import STATUS_ERROR, FileWorkspace
from ...textutil import count_words, nfc
from ..batch import BatchManager, make_client

bp = Blueprint("process", __name__)


def _cfg():
    return current_app.config["TOMTAT_CFG"]


def _mock():
    return current_app.config.get("TOMTAT_MOCK", False)


def _service() -> FileService:
    return FileService(_cfg())


def _batch_mgr() -> BatchManager:
    # BatchManager được tạo một lần trong create_app() và gắn vào app.config
    return current_app.config["TOMTAT_BATCH_MGR"]


@bp.post("/api/batch/start")
def api_batch_start():
    payload = request.get_json(force=True) or {}
    stems = payload.get("stems") or []
    raw_conc = payload.get("concurrency")
    if raw_conc in (None, "", "auto", 0) or isinstance(raw_conc, bool):
        # Để None để BatchManager.start() tự lấy recommended_workers sau khi reload config.yaml
        concurrency = None
    else:
        try:
            parsed = int(raw_conc)
            concurrency = parsed if parsed > 0 else None
        except (TypeError, ValueError):
            concurrency = None
    use_mock = bool(payload.get("mock", _mock()))
    return jsonify(_batch_mgr().start(stems, concurrency, use_mock))


@bp.get("/api/batch/status")
def api_batch_status():
    return jsonify(_batch_mgr().status())


@bp.get("/api/batch/events")
def api_batch_events():
    """Server-Sent Events (SSE) stream để cập nhật tiến độ batch theo thời gian thực."""
    mgr = _batch_mgr()  # lấy trước khi vào generator (generator chạy ngoài app context)

    def stream():
        last_dump = None
        while True:
            st = mgr.status()
            dump = json.dumps(st, ensure_ascii=False)
            if dump != last_dump:
                last_dump = dump
                yield f"data: {dump}\n\n"
            if not st["active"]:
                break
            time.sleep(0.5)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@bp.post("/api/batch/stop")
def api_batch_stop():
    return jsonify(_batch_mgr().stop())


@bp.post("/api/process-batch")
def api_process_batch():
    """Chạy AI cho tất cả các file chưa xử lý (hoặc danh sách chỉ định) ngay từ trình duyệt."""
    cfg = _cfg()
    svc = _service()
    payload = request.get_json(force=True) or {}
    use_mock = bool(payload.get("mock", _mock()))
    force = bool(payload.get("force", False))
    allow_suspicious = bool(payload.get("allow_suspicious", False))
    stems = payload.get("stems") or []

    try:
        cfg.reload()
        client = make_client(cfg, force_mock=use_mock)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400

    files_map = svc.resolve_files()
    targets = (
        [files_map[s] for s in stems if s in files_map]
        if stems
        else list(files_map.values())
    )
    ran, skipped, skipped_suspicious, errs = [], [], [], []
    mgr = _batch_mgr()
    for p in targets:
        acquired, err_msg, job = mgr.reserve_rerun(p.stem, "all")
        if not acquired or job is None:
            skipped.append(p.name)
            errs.append(err_msg or f"{p.name}: đang được xử lý.")
            continue

        def _run_target(ev, path=p):
            raw_retries = cfg.get("batch_auto_retries", 3)
            try:
                max_auto_retries = max(0, int(raw_retries))
            except (TypeError, ValueError):
                max_auto_retries = 3
            out = svc.process(
                path,
                client,
                force=force,
                cancel_event=ev,
                skip_suspicious=not allow_suspicious,
                allow_suspicious=allow_suspicious,
            )
            raw_cd = cfg.get("batch_retry_cooldown_s", 15.0)
            try:
                retry_cd_s = max(0.0, float(raw_cd))
            except (TypeError, ValueError):
                retry_cd_s = 15.0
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
    return jsonify({
        "ok": True,
        "ran": ran,
        "skipped": skipped,
        "skipped_suspicious": skipped_suspicious,
        "errors": errs,
    })


@bp.post("/api/file/<stem>/rerun")
def api_rerun(stem: str):
    """Chạy lại một bước (hoặc toàn bộ) bằng AI; tự xếp hàng chờ nếu đã đủ số luồng cho phép."""
    cfg = _cfg()
    svc = _service()
    try:
        docx_path = svc.resolve_file(stem)
    except FileNotFoundError:
        return jsonify({"error": f"Không tìm thấy file '{stem}'."}), 404
    payload = request.get_json(force=True) or {}
    step = payload.get("step") or None
    use_mock = bool(payload.get("mock", _mock()))
    ignore_mismatch = bool(payload.get("ignore_mismatch", False))
    async_mode = bool(payload.get("async", False))
    confirm_suspicious = bool(payload.get("confirm_suspicious", False) or payload.get("allow_suspicious", False))
    raw_conc = payload.get("concurrency")
    # Khi chạy lại cả bài (step == "all" hoặc None), mặc định phải chạy lại từ đầu (restart=True)
    # trừ khi caller truyền tường minh `"restart": false`.
    restart = bool(payload["restart"]) if "restart" in payload else (step in (None, "all"))
    user_note = nfc(str(payload.get("note") or "")).strip()[:1000]

    cfg.reload()
    requested_concurrency: int | None = None
    if isinstance(raw_conc, str) and raw_conc.strip().lower() == "auto":
        # Chọn rõ "Tự động" trên giao diện -> khôi phục mức mặc định của cấu hình (vẫn kẹp theo batch nếu đang chạy)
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
            return jsonify({
                "error": "Tham số 'model' phải là chuỗi tên model hợp lệ (hoặc 'auto').",
                "validation_error": True,
            }), 400
        cand_model = normalize_model_override(raw_model)
        if cand_model is not None:
            allowed_models = get_configured_models(cfg)
            if cand_model not in allowed_models:
                return jsonify({
                    "error": (
                        f"Model '{cand_model}' không nằm trong danh sách model được cấu hình "
                        f"({', '.join(allowed_models)})."
                    ),
                    "validation_error": True,
                }), 400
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
                    return jsonify({
                        "error": (
                            f"File '{stem}.docx' đang ở trạng thái Nghi hủy và chưa được xác nhận hợp lệ. "
                            "Hãy xem nội dung file và chọn 'Hợp lệ' trước khi chạy AI."
                        ),
                        "suspicious_blocked": True,
                        "suspicious_reasons": susp_info["suspicious_reasons"],
                    }), 400

    # Kiểm tra trước điều kiện tiên quyết cho chế độ chạy nối tiếp từ một bước
    # (không tự gọi AI chạy bù bước trước nếu đang trống).
    if step in ("from_extract", "from_abstract"):
        eff_style = nfc(
            str(payload.get("style") if "style" in payload else (st_pre.get("label") or {}).get("value") or "")
        ).strip()
        if eff_style not in STYLES:
            target_vi = "Trích chọn" if step == "from_extract" else "Biên soạn"
            return jsonify({
                "error": (
                    f"Chưa có nhãn phong cách hợp lệ để chạy từ bước {target_vi}. "
                    "Hãy chọn phong cách hoặc chạy AI Gán nhãn trước."
                ),
                "validation_error": True,
            }), 400
        if step == "from_abstract":
            eff_extract = nfc(
                str(payload.get("extract") if "extract" in payload else (st_pre.get("extract") or {}).get("text") or "")
            ).strip()
            if not eff_extract:
                return jsonify({
                    "error": (
                        "Chưa có Bản trích chọn để chạy từ bước Biên soạn. "
                        "Hãy chọn câu hoặc chạy bước Trích chọn trước."
                    ),
                    "validation_error": True,
                }), 400

    mgr = _batch_mgr()
    busy_msg = mgr.check_stem_busy(stem)
    if busy_msg:
        return jsonify({"error": busy_msg, "already_running": True}), 409

    try:
        client = make_client(cfg, force_mock=use_mock)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400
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
        return jsonify({"error": err_msg, "already_running": True}), 409

    launched = False
    try:
        cancel_ev = job["cancel_ev"]
        if cancel_ev.is_set() or job.get("cancelled"):
            mgr.abort_unstarted_rerun(job["job_id"])
            rpd = get_rpd_status(cfg)
            detail = svc.get_file_detail(stem)
            return jsonify({
                "ok": False,
                "cancelled": True,
                "message": f"Đã dừng chạy AI cho {stem}.docx theo yêu cầu.",
                "state": detail["state"],
                "units": detail["units"],
                "versions": detail["versions"],
                "rpd_status": rpd,
            })

        # Lưu tạm các chỉnh sửa trên màn hình trước khi chạy bước tiếp theo
        # (không ghi đè state cũ khi chuẩn bị chạy lại từ bước label hoặc restart cả bài)
        if step in ("extract", "extract_abstract", "from_extract", "abstract", "from_abstract", "judge") or (
            step in (None, "all") and not restart
        ):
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

        def _execute(ev: threading.Event) -> tuple[dict, int]:
            eff_step = run_state["effective_step"]
            eff_restart = run_state["effective_restart"]
            raw_retries = cfg.get("batch_auto_retries", 3)
            try:
                max_auto_retries = max(0, int(raw_retries))
            except (TypeError, ValueError):
                max_auto_retries = 3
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
            raw_cd = cfg.get("batch_retry_cooldown_s", 15.0)
            try:
                retry_cd_s = max(0.0, float(raw_cd))
            except (TypeError, ValueError):
                retry_cd_s = 15.0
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
                and not ev.is_set()
                and str(((out.get("state") or {}).get("status")) or "") == STATUS_ERROR
                and not _is_unrecoverable_batch_error(str(out.get("error") or ""))
                and _client_has_available_quota(client, model_override=model_override)
            ):
                if eff_retry_cd > 0.0 and ev.wait(timeout=eff_retry_cd):
                    return _on_cancelled()
                attempt += 1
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
                # Chuẩn bị bước nối tiếp an toàn cho lần tự thăm dò sau khi hết hạ nhiệt bão 503
                # (tránh chạy lại các bước đã xong trên đĩa làm tốn thêm RPD).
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
            return jsonify({
                "ok": True,
                "accepted": True,
                "job_id": job["job_id"],
                "stem": stem,
                "step": step or "all",
                "model_override": model_override or "",
                "queued": was_queued,
                "queue_position": queue_pos,
                "outage_paused": was_outage_paused,
                "outage_pause_remaining_s": outage_rem_s,
                "active_workers": bst.get("active_worker_count", 0),
                "allowed_workers": allowed_workers,
                "batch_status": bst,
            }), 202

        launched = True
        resp_payload, status_code = mgr.run_rerun_job(job, _execute, _on_cancelled)
        return jsonify(resp_payload), status_code
    finally:
        if not launched:
            mgr.abort_unstarted_rerun(job["job_id"])


@bp.post("/api/file/<stem>/stop")
def api_stop_file(stem: str):
    """Dừng tiến trình AI đang chạy cho một file cụ thể (chạy đơn lẻ hoặc trong batch)."""
    return jsonify(_batch_mgr().stop_file(stem))
