"""Blueprint: archive — lưu kho batch theo ngày, tra cứu, đối chiếu báo cáo chấm điểm và khôi phục."""
from __future__ import annotations

from pathlib import Path
import tempfile

from flask import Blueprint, current_app, jsonify, request

from ...memory import sync_eval_failed_flags
from ...services.archive_service import parse_stems_text
from ...textutil import nfc
from ._helpers import get_archive_service as _archive_svc, get_cfg as _cfg

bp = Blueprint("archive", __name__)


def _parse_bool_form(val: object, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _running_stems_set() -> set[str]:
    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    if mgr is None:
        return set()
    try:
        bst = mgr.status()
        out = set(bst.get("all_running", bst.get("running", [])) or [])
        out.update(bst.get("queued_rerun_stems") or [])
        return out
    except Exception:  # noqa: BLE001
        return set()


@bp.get("/api/archive/batches")
def api_archive_list_batches():
    """Trả về danh sách toàn bộ batch đã lưu trong kho `archive/`."""
    return jsonify(_archive_svc().list_batches())


@bp.get("/api/archive/batches/<batch_id>")
def api_archive_batch_detail(batch_id: str):
    """Xem chi tiết danh sách file và snapshot cấu hình của một batch."""
    try:
        return jsonify(_archive_svc().get_batch_detail(batch_id))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/archive/batches/<batch_id>/rename")
def api_archive_rename_batch(batch_id: str):
    """Đổi tên thư mục batch đã lưu và cập nhật lại `batch_meta.json` + `archive/index.json`."""
    payload = request.get_json(silent=True) or {}
    new_bid = str(payload.get("new_batch_id") or payload.get("new_name") or "").strip()
    if not new_bid:
        return jsonify({"error": "Vui lòng nhập tên batch mới."}), 400
    new_note = payload.get("note") if "note" in payload else None
    try:
        return jsonify(
            _archive_svc().rename_batch(
                batch_id,
                new_bid,
                new_note=str(new_note) if new_note is not None else None,
            )
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except OSError as exc:
        return jsonify({"error": f"Không thể đổi tên thư mục batch (hãy đóng file đang mở trong thư mục đó): {exc}"}), 409


@bp.delete("/api/archive/batches/<batch_id>")
def api_archive_delete_batch(batch_id: str):
    """Xóa thủ công một batch cũ khỏi `archive/`."""
    try:
        return jsonify(_archive_svc().delete_batch(batch_id))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.get("/api/archive/lookup")
def api_archive_lookup():
    """Tra cứu nhanh lịch sử lưu kho của 1 stem (hoặc substring)."""
    q = str(request.args.get("q") or "").strip()
    return jsonify(_archive_svc().lookup_stem(q))


@bp.post("/api/archive/save")
def api_archive_save():
    """Chốt & lưu kho các file đã làm vào `archive/YYYY-MM-DD[_tag]/`."""
    payload = request.get_json(silent=True) or {}
    mode = str(payload.get("mode") or "approved").strip().lower()
    if mode not in ("approved", "all"):
        mode = "approved"
    include_drafts = bool(payload.get("include_drafts", False))
    clear_after = bool(payload.get("clear_after", False))
    batch_date = str(payload.get("date") or "").strip() or None
    tag = str(payload.get("tag") or "").strip()
    custom_batch_id = str(payload.get("custom_name") or payload.get("batch_id") or "").strip()
    note = str(payload.get("note") or "").strip()
    raw_stems = payload.get("stems")
    stems = parse_stems_text(raw_stems) if raw_stems else None

    if clear_after:
        busy = _running_stems_set()
        if busy and (stems is None or any(s in busy for s in stems)):
            return jsonify({
                "error": "Đang có tiến trình AI chạy. Vui lòng đợi xong hoặc bấm Dừng AI trước khi bật tùy chọn dọn workspace.",
            }), 409

    try:
        res = _archive_svc().archive_batch(
            stems=stems,
            mode=mode,
            include_drafts=include_drafts,
            batch_date=batch_date,
            tag=tag,
            custom_batch_id=custom_batch_id,
            note=note,
            clear_after=clear_after,
            source="web_manual",
        )
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/archive/analyze")
def api_archive_analyze():
    """Đối chiếu báo cáo chấm điểm Excel (upload hoặc đường dẫn cục bộ) với kho `archive/`."""
    svc = _archive_svc()

    if request.content_type and "multipart/form-data" in request.content_type.lower():
        excel_file = request.files.get("excel")
        if excel_file is None or not str(excel_file.filename or "").strip():
            return jsonify({"error": "Vui lòng chọn file Excel báo cáo chấm điểm (.xlsx)."}), 400
        orig_name = Path(nfc(excel_file.filename or "report.xlsx")).name.strip()
        if not orig_name.lower().endswith((".xlsx", ".xlsm")):
            return jsonify({"error": f"File '{orig_name}' không phải định dạng Excel (.xlsx/.xlsm)."}), 400

        failed_parts: list[str] = []
        failed_upload = request.files.get("failed_file")
        if failed_upload is not None and str(failed_upload.filename or "").strip():
            raw_bytes = failed_upload.read()
            failed_parts.append(raw_bytes.decode("utf-8-sig", errors="replace"))
        failed_text = str(request.form.get("failed_text") or "").strip()
        if failed_text:
            failed_parts.append(failed_text)
        failed_stems = parse_stems_text("\n".join(failed_parts)) if failed_parts else None

        raw_batches = str(request.form.get("batch_ids") or "").strip()
        batch_ids = [b.strip() for b in raw_batches.split(",") if b.strip()] if raw_batches else None
        report_name = str(request.form.get("report_name") or "").strip() or Path(orig_name).stem
        sync_memory = _parse_bool_form(request.form.get("sync_memory"), default=False)
        save_report = _parse_bool_form(request.form.get("save_report"), default=True)

        with tempfile.TemporaryDirectory(prefix="tomtat_eval_") as tmp_dir:
            tmp_excel = Path(tmp_dir) / orig_name
            excel_file.save(str(tmp_excel))
            try:
                res = svc.analyze_grading_report(
                    tmp_excel,
                    failed_stems=failed_stems,
                    batch_ids=batch_ids,
                    report_name=report_name,
                    save_report=save_report,
                    sync_memory=sync_memory,
                )
                return jsonify(res)
            except (FileNotFoundError, ValueError) as exc:
                return jsonify({"error": str(exc)}), 400
            except Exception as exc:  # noqa: BLE001
                return jsonify({"error": f"Không đọc được file Excel báo cáo: {exc}"}), 400

    payload = request.get_json(silent=True) or {}
    raw_excel_path = str(payload.get("excel_path") or "").strip()
    if not raw_excel_path:
        return jsonify({"error": "Thiếu file Excel báo cáo chấm điểm."}), 400
    excel_p = Path(raw_excel_path)
    if not excel_p.is_absolute():
        excel_p = (_cfg().root / excel_p).resolve()

    failed_stems_raw = payload.get("failed_stems")
    failed_text = str(payload.get("failed_text") or "").strip()
    failed_stems: list[str] | None = None
    if failed_stems_raw:
        failed_stems = parse_stems_text(failed_stems_raw)
    elif failed_text:
        failed_stems = parse_stems_text(failed_text)

    raw_batches = payload.get("batch_ids")
    batch_ids = (
        [str(b).strip() for b in raw_batches if str(b or "").strip()]
        if isinstance(raw_batches, list)
        else ([b.strip() for b in str(raw_batches).split(",") if b.strip()] if raw_batches else None)
    )
    report_name = str(payload.get("report_name") or "").strip()
    sync_memory = bool(payload.get("sync_memory", False))
    save_report = bool(payload.get("save_report", True))

    try:
        res = svc.analyze_grading_report(
            excel_p,
            failed_stems=failed_stems,
            batch_ids=batch_ids,
            report_name=report_name,
            save_report=save_report,
            sync_memory=sync_memory,
        )
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/archive/sync-memory")
def api_archive_sync_memory():
    """Gắn/gỡ cờ `eval_failed` trong `work/learned_memory.json` theo kết quả chấm điểm."""
    payload = request.get_json(silent=True) or {}
    failed_stems = parse_stems_text(payload.get("failed_stems") or [])
    passed_stems = parse_stems_text(payload.get("passed_stems") or [])
    if not failed_stems and not passed_stems:
        return jsonify({"error": "Không có stem nào để đồng bộ vào bộ nhớ học."}), 400
    res = sync_eval_failed_flags(
        _cfg().work_dir,
        failed_stems=failed_stems,
        passed_stems=passed_stems,
    )
    return jsonify({"ok": True, **res})


@bp.post("/api/archive/restore")
def api_archive_restore():
    """Khôi phục bài từ `archive/` về `input/` (chế độ `clean` hoặc `with_draft`)."""
    payload = request.get_json(silent=True) or {}
    stems = parse_stems_text(payload.get("stems") or [])
    if not stems:
        return jsonify({"error": "Chưa chọn file nào để khôi phục."}), 400

    busy = _running_stems_set()
    busy_overlap = [s for s in stems if s in busy]
    if busy_overlap:
        return jsonify({
            "error": f"Không thể khôi phục khi các file đang chạy AI: {', '.join(busy_overlap[:5])}.",
        }), 409

    batch_id = str(payload.get("batch_id") or "").strip() or None
    mode = str(payload.get("mode") or "clean").strip().lower()
    overwrite = bool(payload.get("overwrite", False))
    eval_notes = payload.get("eval_notes") if isinstance(payload.get("eval_notes"), dict) else None

    try:
        res = _archive_svc().restore_files(
            stems,
            batch_id=batch_id,
            mode=mode,
            overwrite=overwrite,
            eval_notes=eval_notes,
        )
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
