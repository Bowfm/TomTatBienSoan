"""Blueprint: review — duyệt bài, lưu nháp, kiểm tra, ghép trích chọn, khôi phục."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from ...docx_io import DocxError
from ...state import DONE_STATUSES
from ...textutil import nfc
from ._helpers import get_cfg as _cfg, get_file_service as _service

bp = Blueprint("review", __name__)


def _check_not_running(stem: str) -> str | None:
    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    if mgr is None:
        return None
    if hasattr(mgr, "check_stem_busy"):
        return mgr.check_stem_busy(stem)
    bst = mgr.status()
    running = bst.get("all_running", bst.get("running", []))
    if stem in running:
        return f"File '{stem}.docx' đang được AI xử lý, vui lòng đợi hoàn tất."
    queued = bst.get("queued_rerun_stems") or []
    if stem in queued:
        return f"File '{stem}.docx' đang chờ lượt chạy AI, vui lòng đợi hoàn tất hoặc bấm Dừng AI."
    return None


@bp.post("/api/file/<stem>/check")
def api_check(stem: str):
    """Kiểm tra tức thì khi người dùng sửa nhãn / trích chọn / biên soạn."""
    svc = _service()
    payload = request.get_json(force=True) or {}
    try:
        res = svc.check_content(
            stem=stem,
            style=payload.get("style", ""),
            extract=payload.get("extract", ""),
            abstract=payload.get("abstract", ""),
            selections=payload.get("selections"),
            excerpts=payload.get("excerpts"),
        )
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/file/<stem>/assemble")
def api_assemble(stem: str):
    """Ghép bản trích chọn từ các ID đơn vị được tick trên giao diện (giữ nguyên các câu trích 1 phần)."""
    svc = _service()
    payload = request.get_json(force=True) or {}
    try:
        res = svc.assemble_extract_from_selections(
            stem=stem,
            selections=payload.get("selections") or {},
            style=payload.get("style") or "",
            abstract=payload.get("abstract") or "",
            current_extract=payload.get("current_extract"),
            excerpts=payload.get("excerpts"),
            full_units=payload.get("full_units"),
            override_units=payload.get("override_units"),
        )
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/file/<stem>/units/split")
def api_split_unit(stem: str):
    """Tách thủ công 1 đơn vị câu thành 2 đơn vị trong units.json (chặn nếu file đang chạy AI)."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    payload = request.get_json(force=True) or {}
    try:
        doc_n = int(payload.get("doc", 1))
        unit_id = int(payload.get("unit_id", 0))
        split_pos = int(payload.get("split_pos", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Tham số doc / unit_id / split_pos không hợp lệ."}), 400
    try:
        res = svc.split_unit(stem=stem, doc_n=doc_n, unit_id=unit_id, split_pos=split_pos)
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, DocxError) as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/file/<stem>/units/resplit")
def api_resplit_units(stem: str):
    """Chạy lại bộ tách câu từ file .docx gốc (giữ nguyên bản nháp & tự động ánh xạ lại selections)."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    try:
        res = svc.resplit_units_from_docx(stem=stem)
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, DocxError) as exc:
        return jsonify({"error": str(exc)}), 400


@bp.get("/api/file/<stem>/versions")
def api_versions(stem: str):
    """Lấy lịch sử phiên bản của một file."""
    svc = _service()
    try:
        return jsonify(svc.get_file_versions(stem))
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/file/<stem>/save")
def api_save(stem: str):
    """Lưu bản nháp hiện tại và (tùy chọn) ghi thêm một phiên bản vào lịch sử."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    payload = request.get_json(force=True) or {}
    auto_save = bool(payload.get("auto_save", False))
    create_version = (
        bool(payload["create_version"])
        if "create_version" in payload
        else (not auto_save)
    )
    try:
        res = svc.save_draft(
            stem=stem,
            style=payload.get("style", ""),
            extract=payload.get("extract", ""),
            abstract=payload.get("abstract", ""),
            selections=payload.get("selections"),
            note=payload.get("note", ""),
            custom_edited=bool(payload.get("custom_edited", False)),
            create_version=create_version,
            dismiss_stale=bool(payload.get("dismiss_stale", False)),
            excerpts=payload.get("excerpts"),
        )
        return jsonify({
            "ok": True,
            "version": res["version"],
            "saved_new_version": res["saved_new_version"],
            "has_unsaved_changes": res["has_unsaved_changes"],
            "previous_version": res["previous_version"],
            "state": res["state"],
            "versions": res["versions"],
            "checks": res["checks"],
        })
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/file/<stem>/restore")
def api_restore(stem: str):
    """Khôi phục một phiên bản nháp trong lịch sử (hoặc rollback về version trước)."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    payload = request.get_json(force=True) or {}
    raw_ver = payload.get("version")
    if raw_ver in (None, "", "previous"):
        ver = None
    else:
        try:
            ver = int(raw_ver)
        except (TypeError, ValueError):
            return jsonify({"error": f"Số phiên bản không hợp lệ: {raw_ver!r}"}), 400
        if ver <= 0:
            return jsonify({"error": "Số phiên bản phải >= 1."}), 400

    current_draft = None
    if any(k in payload for k in ("style", "extract", "abstract", "selections", "excerpts")):
        current_draft = {
            k: payload[k]
            for k in ("style", "extract", "abstract", "selections", "excerpts", "custom_edited")
            if k in payload
        }

    try:
        res = svc.restore_draft(stem=stem, version=ver, current_draft=current_draft)
        return jsonify({
            "ok": True,
            "version": res["version"],
            "restored_from": res["restored_from"],
            "has_unsaved_changes": res["has_unsaved_changes"],
            "previous_version": res["previous_version"],
            "state": res["state"],
            "versions": res["versions"],
        })
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400 if ver is None else 404


@bp.post("/api/file/<stem>/approve")
def api_approve(stem: str):
    """Duyệt và ghi ra output\\<file>.docx (chặn nếu còn LỖI)."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    payload = request.get_json(force=True) or {}
    try:
        docx_path = svc.resolve_file(stem)
    except FileNotFoundError:
        return jsonify({"error": f"Không tìm thấy file '{stem}'."}), 404
    ws = svc.get_workspace(docx_path)
    st = ws.load_state()

    style = nfc(payload.get("style") or st["label"]["value"]).strip()
    extract = nfc(payload.get("extract") if payload.get("extract") is not None else st["extract"]["text"])
    abstract = nfc(payload.get("abstract") if payload.get("abstract") is not None else st["abstract"]["text"])
    confirmed_warnings = bool(payload.get("confirm_warnings", False))
    allow_overwrite = bool(payload.get("allow_overwrite_content", True))

    try:
        res = svc.approve_and_export(
            stem=stem,
            style=style,
            extract=extract,
            abstract=abstract,
            confirmed_warnings=confirmed_warnings,
            allow_overwrite=allow_overwrite,
        )
        if not res.get("ok"):
            status_code = 400 if res.get("error") else 200
            return jsonify(res), status_code
        return jsonify(res)
    except DocxError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/file/<stem>/suspicious-decision")
def api_suspicious_decision(stem: str):
    """Lưu quyết định của người duyệt đối với file nghi hủy ('valid', 'invalid', hoặc '' để xem xét lại)."""
    err_running = _check_not_running(stem)
    if err_running:
        return jsonify({"error": err_running, "already_running": True}), 409

    svc = _service()
    payload = request.get_json(silent=True) or {}
    decision = payload.get("decision", "")
    note = str(payload.get("note") or "")
    enqueue_batch = bool(payload.get("enqueue_batch", True))
    try:
        res = svc.set_suspicious_decision(stem, str(decision or ""), note=note)
        mgr = current_app.config.get("TOMTAT_BATCH_MGR")
        if mgr is not None:
            st = res.get("state") or {}
            st_status = str(st.get("status") or "")
            if (
                res.get("suspicious_decision") == "valid"
                and enqueue_batch
                and st_status not in DONE_STATUSES
                and hasattr(mgr, "enqueue_batch_stem")
            ):
                eq = mgr.enqueue_batch_stem(stem)
                res["enqueued_in_batch"] = bool(eq.get("enqueued_in_batch"))
                res["batch_active"] = bool(eq.get("batch_active"))
            elif res.get("suspicious_decision") == "invalid":
                with mgr.lock:
                    if stem in getattr(mgr, "skipped_suspicious_stems", []):
                        mgr.skipped_suspicious_stems = [
                            s for s in mgr.skipped_suspicious_stems if s != stem
                        ]
        return jsonify(res)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, DocxError) as exc:
        return jsonify({"error": str(exc)}), 400
