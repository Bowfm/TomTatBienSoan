"""Blueprint: files — quản lý file (danh sách, tải lên, đọc, logs)."""
from __future__ import annotations

import re
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from ... import STYLES
from ... import config as _cfg_mod
from ...checks import resolve_suspicious_status
from ...config import get_pool_scaling, load_config
from ...docx_io import DocxError
from ...llm import get_configured_models, get_provider_summary, get_rpd_status
from ...services.client_service import make_client
from ...state import STATUS_VI
from ...textutil import nfc
from ._helpers import get_cfg as _cfg, get_file_service as _service, is_mock_mode as _mock

bp = Blueprint("files", __name__)


def _ensure_orphans_cleaned(svc: FileService, running_stems: list[str] | set[str]) -> None:
    started_epoch = current_app.config.get("TOMTAT_STARTED_EPOCH")
    if started_epoch is None:
        return
    if current_app.config.get("_TOMTAT_ORPHANS_CLEANED_EPOCH") != started_epoch:
        svc.cleanup_orphaned_running_states(
            active_stems=set(running_stems),
            server_started_epoch=float(started_epoch),
        )
        current_app.config["_TOMTAT_ORPHANS_CLEANED_EPOCH"] = started_epoch


@bp.get("/api/files")
def api_files():
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    g = cfg.get("gemini", {})
    keys = _cfg_mod.get_api_keys()
    scaling = get_pool_scaling(cfg, api_keys=keys)
    running_stems: list[str] = []
    running_steps: dict[str, str] = {}
    running_endpoints: dict[str, str] = {}
    proxy_endpoints: list[dict] = []
    proxy_model_outages: list[dict] = []
    stopping_stems: list[str] = []
    queued_rerun_stems: list[str] = []
    queued_rerun_steps: dict[str, str] = {}
    queued_rerun_positions: dict[str, int] = {}
    queued_rerun_outage_stems: list[str] = []
    queued_rerun_outage_s: dict[str, int] = {}
    queued_reruns: list[dict] = []
    batch_pending_stems: list[str] = []
    batch_active: bool = False
    batch_mode: str = "pipeline"
    pipeline_batch_active: bool = False
    judge_batch_active: bool = False
    judge_batch_stopped: bool = False
    judge_pending_stems: list[str] = []
    outage_pause_remaining_s: int = 0
    outage_pause_reason: str = ""
    proxy_lock_pause_remaining_s: int = 0
    proxy_lock_pause_reason: str = ""
    proxy_lock_pause_label: str = ""
    proxy_lock_pause_until_vi: str = ""
    allowed_workers = scaling.get("recommended_workers", 1)
    rpd_status = None
    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    if mgr is not None:
        bst = mgr.status()
        running_stems = bst.get("all_running", bst.get("running", []))
        running_steps = bst.get("all_running_steps", bst.get("running_steps", {}))
        running_endpoints = bst.get("running_endpoints", {})
        proxy_endpoints = bst.get("proxy_endpoints", [])
        proxy_model_outages = bst.get("proxy_model_outages", [])
        stopping_stems = bst.get("stopping_stems", [])
        queued_rerun_stems = bst.get("queued_rerun_stems", [])
        queued_rerun_steps = bst.get("queued_rerun_steps", {})
        queued_rerun_positions = bst.get("queued_rerun_positions", {})
        queued_rerun_outage_stems = bst.get("queued_rerun_outage_stems", [])
        queued_rerun_outage_s = bst.get("queued_rerun_outage_s", {})
        queued_reruns = bst.get("queued_reruns", [])
        batch_pending_stems = list(bst.get("batch_pending_stems") or [])
        batch_active = bool(bst.get("active", False))
        batch_mode = str(bst.get("mode") or "pipeline")
        pipeline_batch_active = bool(bst.get("pipeline_active", False))
        judge_batch_active = bool(bst.get("judge_active", False))
        judge_batch_stopped = bool((bst.get("judge_batch") or {}).get("stopped", False))
        judge_pending_stems = list(bst.get("judge_pending_stems") or [])
        outage_pause_remaining_s = int(bst.get("outage_pause_remaining_s", 0) or 0)
        outage_pause_reason = str(bst.get("outage_pause_reason") or "")
        proxy_lock_pause_remaining_s = int(bst.get("proxy_lock_pause_remaining_s", 0) or 0)
        proxy_lock_pause_reason = str(bst.get("proxy_lock_pause_reason") or "")
        proxy_lock_pause_label = str(bst.get("proxy_lock_pause_label") or "")
        proxy_lock_pause_until_vi = str(bst.get("proxy_lock_pause_until_vi") or "")
        allowed_workers = bst.get("allowed_workers", allowed_workers)
        rpd_status = bst.get("rpd_status")
    _ensure_orphans_cleaned(svc, running_stems)
    rows = svc.get_status_rows()
    running_set = set(running_stems)
    for r in rows:
        r_stem = Path(str(r.get("file") or "")).stem
        if r_stem not in running_set and r.get("current_step"):
            r["current_step"] = ""
    if rpd_status is None:
        rpd_status = get_rpd_status(cfg, api_keys=keys)
    provider = _cfg_mod.get_llm_provider(cfg)
    prov_info = get_provider_summary(cfg)
    has_provider_ready = (
        bool(prov_info.get("base_url") and prov_info.get("primary_model"))
        if provider == "openai_compat"
        else bool(keys)
    )
    return jsonify({
        "files": rows,
        "styles": STYLES,
        "status_vi": STATUS_VI,
        "mock": _mock(),
        "llm_provider": provider,
        "provider_info": prov_info,
        "has_api_key": has_provider_ready,
        "has_gemini_api_key": bool(keys),
        "api_key_count": len(keys),
        "pool_scaling": scaling,
        "allowed_workers": allowed_workers,
        "primary_model": prov_info.get("primary_model", g.get("model", "")),
        "fallback_models": prov_info.get("fallback_models") or [],
        "configured_models": prov_info.get("configured_models") or get_configured_models(cfg),
        "learned_count": svc.get_learned_count(),
        "memory_stats": svc.get_memory_compact_stats(),
        "eval_opt_stats": svc.get_eval_opt_compact_stats(),
        "rpd_status": rpd_status,
        "running_stems": running_stems,
        "running_steps": running_steps,
        "running_endpoints": running_endpoints,
        "proxy_endpoints": proxy_endpoints,
        "proxy_model_outages": proxy_model_outages,
        "stopping_stems": stopping_stems,
        "queued_rerun_stems": queued_rerun_stems,
        "queued_rerun_steps": queued_rerun_steps,
        "queued_rerun_positions": queued_rerun_positions,
        "queued_rerun_outage_stems": queued_rerun_outage_stems,
        "queued_rerun_outage_s": queued_rerun_outage_s,
        "queued_reruns": queued_reruns,
        "batch_pending_stems": batch_pending_stems,
        "batch_active": batch_active,
        "batch_mode": batch_mode,
        "pipeline_batch_active": pipeline_batch_active,
        "judge_batch_active": judge_batch_active,
        "judge_batch_stopped": judge_batch_stopped,
        "judge_pending_stems": judge_pending_stems,
        "outage_pause_remaining_s": outage_pause_remaining_s,
        "outage_pause_reason": outage_pause_reason,
        "proxy_lock_pause_remaining_s": proxy_lock_pause_remaining_s,
        "proxy_lock_pause_reason": proxy_lock_pause_reason,
        "proxy_lock_pause_label": proxy_lock_pause_label,
        "proxy_lock_pause_until_vi": proxy_lock_pause_until_vi,
    })


@bp.get("/api/rpd")
def api_rpd():
    """Trả về thống kê RPD (Requests Per Day) hiện tại của từng model."""
    cfg = _cfg()
    cfg.reload()
    keys = _cfg_mod.get_api_keys()
    return jsonify({
        "api_key_count": len(keys),
        "pool_scaling": get_pool_scaling(cfg, api_keys=keys),
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
    })


@bp.get("/api/rpd/keys")
def api_rpd_keys():
    """Trả về chi tiết trạng thái còn/hết RPD của từng model theo từng API key để đối chiếu Google AI Studio."""
    from ...services.batch_service import get_rpd_details

    cfg = _cfg()
    cfg.reload()
    keys = _cfg_mod.get_api_keys()
    details = get_rpd_details(cfg, api_keys=keys)
    details["rpd_status"] = get_rpd_status(cfg, api_keys=keys)
    details["mock"] = _mock()
    return jsonify(details)


@bp.post("/api/rpd/unlock")
def api_rpd_unlock():
    """Mở khóa trạng thái hết RPD / strikes_429 / cooldown (hoặc khóa thủ công khi chỉ định key_id / include_manual)."""
    from ...services.batch_service import unlock_rpd_quota

    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    key_id = str(payload.get("key_id") or "").strip() or None
    model = str(payload.get("model") or "").strip() or None
    include_disabled = bool(payload.get("include_disabled", False))
    include_manual = bool(payload.get("include_manual", False))
    try:
        res = unlock_rpd_quota(
            cfg,
            key_id=key_id,
            model=model,
            include_disabled=include_disabled,
            include_manual=include_manual,
        )
        mgr = current_app.config.get("TOMTAT_BATCH_MGR")
        if mgr is not None and hasattr(mgr, "notify_outage_unlocked"):
            mgr.notify_outage_unlocked(model=model)
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/rpd/lock")
def api_rpd_lock():
    """Khóa thủ công 1 API key (toàn bộ model) hoặc 1 cặp (key, model) để không bao giờ gọi nữa."""
    from ...services.batch_service import lock_rpd_quota

    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    key_id = str(payload.get("key_id") or "").strip()
    model = str(payload.get("model") or "").strip() or None
    raw_perm = payload.get("permanent", None)
    permanent: bool | None = None if raw_perm is None else bool(raw_perm)
    note = str(payload.get("note") or "").strip()
    if not key_id:
        return jsonify({"error": "Thiếu key_id để khóa thủ công."}), 400
    try:
        return jsonify(
            lock_rpd_quota(
                cfg,
                key_id=key_id,
                model=model,
                permanent=permanent,
                note=note,
            )
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404


@bp.post("/api/rpd/probe")
def api_rpd_probe():
    """Gửi 1 request kiểm tra thực tế tới Google Gemini API cho (key_id, model) chỉ định."""
    from ...services.batch_service import probe_rpd_key_model

    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    key_id = str(payload.get("key_id") or "").strip()
    model = str(payload.get("model") or "").strip()
    if not key_id or not model:
        return jsonify({"error": "Thiếu key_id hoặc model để kiểm tra."}), 400
    try:
        return jsonify(probe_rpd_key_model(cfg, key_id=key_id, model=model, force_mock=_mock()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/api/rpd/reset-anti-sweep")
def api_rpd_reset_anti_sweep():
    """Mở lại cầu dao Anti-Sweep sau khi người dùng đã kiểm tra & dọn dẹp danh sách API key."""
    from ...services.batch_service import reset_anti_sweep_breaker

    cfg = _cfg()
    cfg.reload()
    return jsonify(reset_anti_sweep_breaker(cfg))


@bp.post("/api/upload")
def api_upload():
    """Tải một hoặc nhiều file .docx từ trình duyệt vào thư mục input\\ (và tùy chọn chạy AI ngay)."""
    cfg = _cfg()
    svc = _service()
    uploaded = request.files.getlist("files")
    if not uploaded:
        return jsonify({"error": "Chưa chọn file .docx nào."}), 400
    run_now = request.form.get("run_now", "false").lower() in ("1", "true", "yes", "on")
    use_mock = request.form.get("mock", "false").lower() in ("1", "true", "yes", "on") or _mock()
    overwrite = request.form.get("overwrite", "false").lower() in ("1", "true", "yes", "on")

    uploaded.sort(
        key=lambda f: [int(t) if t.isdigit() else t.lower()
                       for t in re.split(r"(\d+)", str(getattr(f, "filename", "") or ""))],
        reverse=True,
    )

    cfg.input_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    skipped_existing: list[str] = []
    errors: list[str] = []

    for f in uploaded:
        raw_name = Path(nfc(f.filename or "")).name.strip()
        if not raw_name or not raw_name.lower().endswith(".docx") or raw_name.startswith("~$"):
            errors.append(f"Bỏ qua '{raw_name or '(trống)'}': chỉ nhận file .docx hợp lệ.")
            continue
        dst = cfg.input_dir / raw_name
        if dst.exists() and not overwrite:
            skipped_existing.append(raw_name)
            continue
        f.save(str(dst))
        saved_paths.append(dst)

    if skipped_existing and not overwrite:
        return jsonify({
            "need_overwrite": True,
            "existing": skipped_existing,
            "added": [p.name for p in saved_paths],
            "message": (
                f"Có {len(skipped_existing)} file đã tồn tại trong danh sách "
                f"({', '.join(skipped_existing[:5])}{'...' if len(skipped_existing) > 5 else ''}). "
                "Bạn có muốn ghi đè và làm lại không?"
            ),
        })

    processed_stems: list[str] = []
    suspicious_stems: list[str] = []
    suspicious_reasons_map: dict[str, list[str]] = {}
    for dst in saved_paths:
        try:
            _, st_inspected, units_inspected = svc.inspect_file(dst, force=True, reset=overwrite)
            processed_stems.append(dst.stem)
            susp_info = resolve_suspicious_status(st_inspected, units_inspected, work_dir=cfg.work_dir)
            if susp_info["blocked_auto"]:
                suspicious_stems.append(dst.stem)
                suspicious_reasons_map[dst.stem] = susp_info["suspicious_reasons"]
        except DocxError as exc:
            errors.append(f"{dst.name}: {exc}")
            continue

    processed_stems.sort()
    susp_set = set(suspicious_stems)
    skipped_suspicious: list[str] = []

    if run_now and processed_stems:
        try:
            client = make_client(cfg, force_mock=use_mock)
            for stem in processed_stems:
                if stem in susp_set:
                    skipped_suspicious.append(stem)
                    continue
                dst = cfg.input_dir / f"{stem}.docx"
                res = svc.process(dst, client, force=True, skip_suspicious=True)
                if res.get("suspicious_blocked"):
                    skipped_suspicious.append(stem)
                elif res.get("error"):
                    errors.append(f"{dst.name}: {res['error']}")
        except RuntimeError as exc:
            errors.append(str(exc))

    return jsonify({
        "ok": True,
        "added": sorted([p.name for p in saved_paths]),
        "stems": processed_stems,
        "suspicious_stems": suspicious_stems,
        "suspicious_reasons": suspicious_reasons_map,
        "skipped_suspicious": skipped_suspicious,
        "skipped_existing": skipped_existing,
        "errors": errors,
    })


@bp.get("/api/file/<stem>")
def api_get_file(stem: str):
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    running_stems: list[str] = []
    if mgr is not None:
        if hasattr(mgr, "get_active_stems"):
            running_stems = mgr.get_active_stems()
        else:
            bst = mgr.status()
            running_stems = bst.get("all_running", bst.get("running", []))
    _ensure_orphans_cleaned(svc, running_stems)
    try:
        detail = svc.get_file_detail(stem)
        if stem not in set(running_stems) and (detail.get("state") or {}).get("current_step"):
            detail["state"]["current_step"] = None
        detail["rpd_status"] = get_rpd_status(cfg)
        return jsonify(detail)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except DocxError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.get("/api/file/<stem>/logs")
def api_get_logs(stem: str):
    """Trả về danh sách các lần gọi Gemini (logs) của file để xem trực tiếp trên web."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    running_stems: list[str] = []
    running_steps: dict[str, str] = {}
    running_endpoints: dict[str, str] = {}
    proxy_endpoints: list[dict] = []
    proxy_model_outages: list[dict] = []
    stopping_stems: list[str] = []
    queued_rerun_stems: list[str] = []
    queued_rerun_steps: dict[str, str] = {}
    queued_rerun_positions: dict[str, int] = {}
    allowed_workers = 0
    batch_active = False
    rpd_status = None
    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    if mgr is not None:
        bst = mgr.status()
        batch_active = bst.get("active", False)
        running_stems = bst.get("all_running", bst.get("running", []))
        running_steps = bst.get("all_running_steps", bst.get("running_steps", {}))
        running_endpoints = bst.get("running_endpoints", {})
        proxy_endpoints = bst.get("proxy_endpoints", [])
        proxy_model_outages = bst.get("proxy_model_outages", [])
        stopping_stems = bst.get("stopping_stems", [])
        queued_rerun_stems = bst.get("queued_rerun_stems", [])
        queued_rerun_steps = bst.get("queued_rerun_steps", {})
        queued_rerun_positions = bst.get("queued_rerun_positions", {})
        allowed_workers = bst.get("allowed_workers", 0)
        rpd_status = bst.get("rpd_status")
    _ensure_orphans_cleaned(svc, running_stems)
    is_stem_running = (stem in running_stems) or (
        mgr is not None and (stem in mgr.running_stems or stem in mgr.rerun_stems)
    )
    res = svc.get_file_logs(
        stem,
        is_running=is_stem_running,
        server_started_epoch=current_app.config.get("TOMTAT_STARTED_EPOCH"),
    )
    res["rpd_status"] = rpd_status if rpd_status is not None else get_rpd_status(cfg)
    res["batch_active"] = batch_active
    res["running_stems"] = running_stems
    res["running_steps"] = running_steps
    res["running_endpoints"] = running_endpoints
    res["proxy_endpoints"] = proxy_endpoints
    res["proxy_model_outages"] = proxy_model_outages
    res["stopping_stems"] = stopping_stems
    res["queued_rerun_stems"] = queued_rerun_stems
    res["queued_rerun_steps"] = queued_rerun_steps
    res["queued_rerun_positions"] = queued_rerun_positions
    res["allowed_workers"] = allowed_workers
    return jsonify(res)
