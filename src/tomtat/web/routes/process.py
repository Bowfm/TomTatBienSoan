"""Blueprint: process — xử lý AI hàng loạt (batch/SSE) và chạy lại file (ủy quyền cho `rerun_service`)."""
from __future__ import annotations

import json
import time

from flask import Blueprint, Response, jsonify, request

from ...services.client_service import make_client
from ...services.rerun_service import execute_file_rerun, execute_process_batch
from ._helpers import (
    get_batch_mgr as _batch_mgr,
    get_cfg as _cfg,
    get_file_service as _service,
    is_mock_mode as _mock,
)

bp = Blueprint("process", __name__)


@bp.post("/api/batch/start")
def api_batch_start():
    payload = request.get_json(force=True) or {}
    stems = payload.get("stems") or []
    raw_conc = payload.get("concurrency")
    if raw_conc in (None, "", "auto", 0) or isinstance(raw_conc, bool):
        concurrency = None
    else:
        try:
            parsed = int(raw_conc)
            concurrency = parsed if parsed > 0 else None
        except (TypeError, ValueError):
            concurrency = None
    use_mock = bool(payload.get("mock", _mock()))
    raw_prio = payload.get("priority_stems")
    priority_stems = [str(s) for s in raw_prio if s] if isinstance(raw_prio, list) else None
    raw_mode = str(payload.get("mode") or "pipeline").strip().lower()
    mode = "judge" if raw_mode == "judge" else "pipeline"
    mgr = _batch_mgr()
    if mode == "judge":
        return jsonify(mgr.start(stems, concurrency, use_mock, mode="judge"))
    if priority_stems:
        return jsonify(mgr.start(stems, concurrency, use_mock, priority_stems=priority_stems))
    return jsonify(mgr.start(stems, concurrency, use_mock))


@bp.post("/api/batch/judge-start")
def api_batch_judge_start():
    """Khởi động đợt chấm bù G-Eval hàng loạt cho các bài Đã có nháp chưa chấm / stale judge (BUG-128)."""
    payload = request.get_json(silent=True) or {}
    stems = payload.get("stems") or []
    use_mock = bool(payload.get("mock", _mock()))
    return jsonify(_batch_mgr().start(stems, None, use_mock, mode="judge"))


@bp.get("/api/batch/status")
def api_batch_status():
    return jsonify(_batch_mgr().status())


@bp.get("/api/batch/events")
def api_batch_events():
    """Server-Sent Events (SSE) stream để cập nhật tiến độ batch theo thời gian thực."""
    mgr = _batch_mgr()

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
    payload = request.get_json(silent=True) or {}
    if str(payload.get("mode") or "").strip().lower() == "judge":
        return jsonify(_batch_mgr().stop_judge())
    return jsonify(_batch_mgr().stop())


@bp.post("/api/batch/judge-stop")
def api_batch_judge_stop():
    """Dừng riêng đợt chấm bù G-Eval mà không ngắt đợt Chạy AI chính hay các lượt rerun khác (BUG-139)."""
    return jsonify(_batch_mgr().stop_judge())


@bp.post("/api/process-batch")
def api_process_batch():
    """Chạy AI đồng bộ cho danh sách file chỉ định (hoặc toàn bộ file chưa xử lý)."""
    payload = request.get_json(force=True) or {}
    body, code = execute_process_batch(
        _cfg(),
        _service(),
        _batch_mgr(),
        payload,
        default_mock=_mock(),
        client_factory=make_client,
    )
    return jsonify(body), code


@bp.post("/api/file/<stem>/rerun")
def api_rerun(stem: str):
    """Chạy lại một bước (hoặc toàn bộ) bằng AI; tự xếp hàng chờ nếu đã đủ số luồng cho phép."""
    payload = request.get_json(force=True) or {}
    body, code = execute_file_rerun(
        _cfg(),
        _service(),
        _batch_mgr(),
        stem,
        payload,
        default_mock=_mock(),
        client_factory=make_client,
    )
    return jsonify(body), code


@bp.post("/api/file/<stem>/stop")
def api_stop_file(stem: str):
    """Dừng tiến trình AI đang chạy cho một file cụ thể (chạy đơn lẻ hoặc trong batch)."""
    return jsonify(_batch_mgr().stop_file(stem))
