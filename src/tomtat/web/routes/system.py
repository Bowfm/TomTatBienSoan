"""Blueprint: system — cập nhật hệ thống, xóa file, quản lý bộ nhớ tự học & quy tắc."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from ... import config as _cfg_mod
from ...llm import (
    LLMError,
    get_rpd_status,
    probe_openai_compat,
)
from ...llm.openai_compat.json_repair import (
    _normalize_reasoning_effort,
    _strip_model_prefix,
)
from ...services.client_service import get_live_client_if_any, make_client, reset_cached_client
from ...services.provider_service import (
    get_provider_status,
    lock_proxy_account,
    reset_proxy_model_outage,
    save_provider_config,
    set_proxy_account_policy,
    set_proxy_pro_judge_backfill,
    unlock_proxy_account,
)
from ...proxy_sync import PROXY_DIR_REL
from ...services.proxy_account_service import (
    add_proxy_account,
    list_proxy_slots,
)
from ...services.proxy_chrome_sync import trigger_chrome_dbsc_sync
from ._helpers import get_cfg as _cfg, get_file_service as _service, is_mock_mode as _mock

bp = Blueprint("system", __name__)


@bp.post("/api/delete-files")
def api_delete_files():
    """Xóa một hoặc nhiều file (hoặc toàn bộ batch trong ngày) khỏi input\\, work\\ và output\\.

    Mặc định tự động sao lưu các file đã duyệt/đã xuất/đã có nháp vào `archive/YYYY-MM-DD/`
    trước khi xóa (truyền `skip_archive=true` để bỏ qua sao lưu).
    """
    payload = request.get_json(force=True) or {}
    mode = payload.get("mode", "selected")  # selected | pending | approved | all
    req_stems = [str(s).replace(".docx", "") for s in (payload.get("stems") or [])]
    skip_archive = bool(payload.get("skip_archive", False))
    tag = str(payload.get("archive_tag") or "").strip()

    svc = _service()
    res = svc.delete_files_with_archive(
        stems=req_stems,
        mode=mode,
        auto_archive=not skip_archive,
        tag=tag,
    )
    return jsonify({
        "ok": True,
        "deleted": res["deleted"],
        "count": res["count"],
        "archived_count": res["archived_count"],
        "archived_stems": res["archived_stems"],
        "archive_batch_id": res["archive_batch_id"],
        "already_archived_count": res.get("already_archived_count", 0),
        "already_archived_batches": res.get("already_archived_batches", []),
    })


@bp.get("/api/check-update")
def api_check_update():
    """Trả về thông tin cập nhật của phiên khởi động hiện tại (hoặc kiểm tra trực tiếp nếu `?live=1`)."""
    from ..app import get_startup_update_info

    live = request.args.get("live", "").strip().lower() in ("1", "true", "yes")
    info = get_startup_update_info(current_app, live=live)
    return jsonify(info)


@bp.post("/api/self-update")
def api_self_update():
    """Kéo bản cập nhật code/prompt mới nhất từ GitHub."""
    import os
    import threading
    from ... import updater as updater_mod

    mgr = current_app.config.get("TOMTAT_BATCH_MGR")
    if mgr is not None:
        st = mgr.status()
        if (
            st.get("active")
            or st.get("running")
            or st.get("all_running")
            or st.get("rerun_running")
            or st.get("queued_rerun_stems")
        ):
            return jsonify({
                "ok": False,
                "output": "Đang có tiến trình AI chạy. Vui lòng đợi chạy xong hoặc bấm Dừng AI trước khi cập nhật.",
            }), 409

    cfg = _cfg()
    if getattr(updater_mod.run_update, "__module__", "") != updater_mod.__name__:
        ok_raw, msg_raw = updater_mod.run_update(cfg.root)
        details = {
            "ok": bool(ok_raw),
            "message": str(msg_raw),
            "updated": bool(ok_raw),
            "changed_python": False,
            "current_commit": updater_mod.get_current_commit(cfg.root) if ok_raw else "",
        }
    else:
        details = updater_mod.run_update_detailed(cfg.root)

    ok = bool(details.get("ok"))
    msg = str(details.get("message") or "")
    cur_short = ""
    restarting = False
    restart_required = False
    if ok:
        cfg.reload()
        cur = str(details.get("current_commit") or updater_mod.get_current_commit(cfg.root) or "")
        cur_short = cur[:7] if cur else ""
        new_info = {
            "has_update": False,
            "status": "up_to_date",
            "current_commit": cur_short,
            "latest_commit": cur_short,
            "message": (
                f"Đã là phiên bản mới nhất ({cur_short})."
                if cur_short
                else "Đã là phiên bản mới nhất."
            ),
        }
        lock = current_app.config.get("TOMTAT_STARTUP_UPDATE_LOCK")
        if lock is not None:
            with lock:
                current_app.config["TOMTAT_STARTUP_UPDATE_INFO"] = new_info
        else:
            current_app.config["TOMTAT_STARTUP_UPDATE_INFO"] = new_info

        changed_py = bool(details.get("changed_python"))
        can_auto_restart = (
            os.environ.get("TOMTAT_RESTART_ON_EXIT") == "1"
            and not current_app.testing
        )
        if changed_py and can_auto_restart:
            restarting = True
            t = threading.Timer(0.4, os._exit, args=(42,))
            t.daemon = True
            t.start()
        elif changed_py:
            restart_required = True

    return jsonify({
        "ok": ok,
        "output": msg.strip(),
        "current_commit": cur_short,
        "changed_python": bool(details.get("changed_python")),
        "restarting": restarting,
        "restart_required": restart_required,
    })


def _resolve_openai_step_reasoning_effort(oc: dict, step: str, model: str) -> str:
    """Tính mức `reasoning_effort` thực tế của một bước trên Proxy Web (khớp OpenAICompatClient)."""
    rem = oc.get("reasoning_effort_by_model") or {}
    if isinstance(rem, dict) and model:
        m_key = _strip_model_prefix(model)
        override = None
        for mk, mv in rem.items():
            if _strip_model_prefix(mk) == m_key:
                override = mv
                break
        if isinstance(override, str):
            norm = _normalize_reasoning_effort(override)
            if norm:
                return norm
        elif isinstance(override, dict):
            raw_m = override.get(step)
            if raw_m is None and step == "label_extract":
                raw_m = override.get("extract") or override.get("label")
            if raw_m is None:
                raw_m = override.get("default") or override.get("*")
            if raw_m is not None:
                return _normalize_reasoning_effort(raw_m) or ""
    re_map = oc.get("reasoning_effort") or {}
    if isinstance(re_map, dict):
        raw = re_map.get(step)
        if raw is None and step == "label_extract":
            raw = re_map.get("extract") or re_map.get("label")
        return _normalize_reasoning_effort(raw) or ""
    return ""


@bp.get("/api/memory")
def api_memory_info():
    """Trả về thông tin chi tiết kho bộ nhớ tự học, sổ tay quy tắc và thống kê file nghi hủy."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    provider = _cfg_mod.get_llm_provider(cfg)
    distill_reasoning_effort = ""
    if provider == "openai_compat":
        oc = _cfg_mod.get_openai_compat_config(cfg)
        mbs = oc.get("model_by_step") or {}
        fbs = oc.get("fallback_models_by_step") or {}
        distill_primary = str(mbs.get("distill_rules") or oc["model"]).strip()
        raw_fbs = fbs["distill_rules"] if "distill_rules" in fbs else (oc.get("fallback_models") or [])
        distill_fallbacks = [str(m).strip() for m in (raw_fbs or []) if str(m or "").strip()]
        distill_reasoning_effort = _resolve_openai_step_reasoning_effort(
            oc, "distill_rules", distill_primary
        )
    else:
        g = cfg.get("gemini") or {}
        mbs = g.get("model_by_step") or {}
        fbs = g.get("fallback_models_by_step") or {}
        distill_primary = str(mbs.get("distill_rules") or "gemini-3.5-flash-lite").strip()
        raw_fbs = fbs["distill_rules"] if "distill_rules" in fbs else ["gemini-3.1-flash-lite"]
        distill_fallbacks = [str(m).strip() for m in (raw_fbs or []) if str(m or "").strip()]
    info = svc.get_memory_info()
    info["llm_provider"] = provider
    info["distill_primary_model"] = distill_primary
    info["distill_model_chain"] = [distill_primary, *[m for m in distill_fallbacks if m != distill_primary]]
    info["distill_reasoning_effort"] = distill_reasoning_effort
    return jsonify(info)


@bp.post("/api/memory/backfill")
def api_memory_backfill():
    """Quét các thư mục `work/<stem>/` hiện có để nạp lịch sử bài duyệt & file nghi hủy vào kho học."""
    svc = _service()
    res = svc.backfill_memory()
    return jsonify(res)


@bp.post("/api/memory/rules")
def api_memory_save_rules():
    """Lưu chỉnh sửa thủ công hoặc bật/tắt Sổ tay quy tắc tự học."""
    svc = _service()
    payload = request.get_json(silent=True) or {}
    res = svc.save_distilled_rules(payload)
    return jsonify(res)


@bp.post("/api/memory/distill")
def api_memory_distill():
    """Đúc kết Sổ tay quy tắc bằng model cấu hình cho `distill_rules` (AI Studio: Flash-Lite 0 RPD model chính; Proxy Web: theo `openai_compat`)."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    payload = request.get_json(silent=True) or {}
    use_mock = bool(payload.get("mock", _mock()))
    try:
        client = make_client(cfg, force_mock=use_mock)
        res = svc.distill_rules_with_ai(client)
        res["rpd_status"] = get_rpd_status(cfg)
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except (RuntimeError, LLMError) as exc:
        return jsonify({"error": str(exc)}), 502


@bp.post("/api/memory/suspicious/delete")
def api_memory_suspicious_delete():
    """Xóa một mẫu file nghi hủy khỏi lịch sử tự học (khi người dùng bấm nhầm)."""
    svc = _service()
    payload = request.get_json(silent=True) or {}
    stem = str(payload.get("stem") or "").strip()
    if not stem:
        return jsonify({"error": "Thiếu stem cần xóa khỏi lịch sử tự học."}), 400
    return jsonify(svc.delete_suspicious_learned_item(stem))


@bp.post("/api/memory/suspicious/reset-calibration")
def api_memory_suspicious_reset_calibration():
    """Đặt lại thống kê hiệu chỉnh để bật lại toàn bộ luật mềm nghi hủy."""
    svc = _service()
    return jsonify(svc.reset_suspicious_learning_calibration())


@bp.post("/api/memory/suspicious/calibration")
def api_memory_suspicious_toggle_calibration():
    """Bật/tắt chế độ tự động hạ luật mềm nghi hủy báo nhầm nhiều."""
    svc = _service()
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", True))
    return jsonify(svc.set_suspicious_learning_calibration_enabled(enabled))


@bp.get("/api/provider/status")
def api_provider_status():
    """Trả về trạng thái nhà cung cấp AI hiện hành và (tùy chọn) kiểm tra kết nối thực tế tới Proxy."""
    do_check = request.args.get("check", "").strip().lower() in ("1", "true", "yes")
    check_proxy = request.args.get("check_proxy", "").strip().lower() in ("1", "true", "yes")
    resp = get_provider_status(
        _cfg(),
        do_check=do_check,
        check_proxy=check_proxy,
        probe_fn=probe_openai_compat,
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp)


@bp.post("/api/provider/config")
def api_provider_save_config():
    """Chuyển đổi nhanh nhà cung cấp AI (gemini <-> openai_compat) và/hoặc lưu cấu hình Proxy vào config.local.yaml."""
    payload = request.get_json(silent=True) or {}
    resp, code = save_provider_config(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        probe_fn=probe_openai_compat,
        reset_client_fn=reset_cached_client,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-accounts/lock")
def api_proxy_account_lock():
    """Khóa tạm 1 tài khoản Proxy Web (vô thời hạn hoặc hẹn giờ mở khóa); cho phép khóa ngay khi batch đang chạy."""
    payload = request.get_json(silent=True) or {}
    resp, code = lock_proxy_account(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-accounts/unlock")
def api_proxy_account_unlock():
    """Mở khóa 1 hoặc toàn bộ tài khoản Proxy Web đang khóa tạm; tự đánh thức batch đang tạm nghỉ/co luồng."""
    payload = request.get_json(silent=True) or {}
    resp, code = unlock_proxy_account(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-accounts/policy")
def api_proxy_account_policy():
    """Đặt vai trò phân phối (`full`, `judge_only`, `custom`) cho 1 tài khoản Proxy (đồng bộ nóng khi batch đang chạy)."""
    payload = request.get_json(silent=True) or {}
    resp, code = set_proxy_account_policy(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-judge-pro-backfill")
def api_proxy_pro_judge_backfill():
    """Bật/tắt nóng tùy chọn cho phép các tài khoản Pro chấm bù G-Eval sau khi chạy xong hết bài chính."""
    payload = request.get_json(silent=True) or {}
    resp, code = set_proxy_pro_judge_backfill(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-models/reset-outage")
def api_proxy_model_reset_outage():
    """Gỡ trạng thái tạm hạ nhiệt nghẽn của 1 hoặc toàn bộ model Proxy để thử lại model chính ngay."""
    payload = request.get_json(silent=True) or {}
    resp, code = reset_proxy_model_outage(
        _cfg(),
        payload,
        live_client_fn=get_live_client_if_any,
    )
    return jsonify(resp), code


@bp.get("/api/provider/proxy-accounts/slots")
def api_proxy_account_slots():
    """Liệt kê và (tùy chọn) quét trạng thái 8 slot Proxy Web cục bộ (:4981–:4988)."""
    probe_running = request.args.get("probe", "1").strip().lower() in ("1", "true", "yes")
    check_docker = request.args.get("docker", "1").strip().lower() in ("1", "true", "yes")
    resp = list_proxy_slots(
        _cfg(),
        probe_running=probe_running,
        check_docker=check_docker,
    )
    return jsonify(resp)


@bp.post("/api/provider/proxy-accounts/add")
def api_proxy_account_add():
    """Tạo file proxyN.env, khởi chạy container Docker mới (:4981–:4988) và tự thêm vào config.local.yaml."""
    payload = request.get_json(silent=True) or {}
    resp, code = add_proxy_account(
        _cfg(),
        payload,
        batch_mgr=current_app.config.get("TOMTAT_BATCH_MGR"),
        probe_fn=probe_openai_compat,
        reset_client_fn=reset_cached_client,
    )
    return jsonify(resp), code


@bp.post("/api/provider/proxy-accounts/sync-chrome")
def api_proxy_account_sync_chrome():
    """Tự động mở/đánh thức các Chrome profile cài tiện ích để làm mới DBSC & đẩy cookie sang Proxy."""
    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    oc = cfg.get("openai_compat") or {}

    raw_profs = payload.get("profiles")
    explicit_profiles: list[str] | None = None
    if isinstance(raw_profs, list):
        cleaned = [str(x).strip() for x in raw_profs if str(x or "").strip()]
        if cleaned:
            explicit_profiles = cleaned
    elif isinstance(oc.get("chrome_sync_profiles"), list):
        cleaned = [str(x).strip() for x in oc.get("chrome_sync_profiles") if str(x or "").strip()]
        if cleaned:
            explicit_profiles = cleaned

    if "minimize" in payload:
        minimize = bool(payload.get("minimize"))
    else:
        minimize = bool(oc.get("chrome_sync_minimize", True))

    try:
        wait_timeout_s = float(payload.get("wait_timeout_s", 35.0))
    except (TypeError, ValueError):
        wait_timeout_s = 35.0
    wait_timeout_s = max(3.0, min(90.0, wait_timeout_s))

    proxy_dir = cfg.root / PROXY_DIR_REL
    sync_result = trigger_chrome_dbsc_sync(
        proxy_dir,
        minimize=minimize,
        wait_timeout_s=wait_timeout_s,
        explicit_profiles=explicit_profiles,
    )

    recovered_urls = [
        str(row.get("base_url") or "").strip().rstrip("/")
        for row in (sync_result.get("slots") or [])
        if row.get("models_ok") and row.get("base_url")
    ]
    if recovered_urls:
        live_client = get_live_client_if_any()
        if live_client is not None and hasattr(live_client, "reset_endpoint_health"):
            try:
                live_client.reset_endpoint_health(
                    urls=recovered_urls,
                    only_kinds={"session_expired", "auth", "connection", "missing_reasoning"},
                )
            except Exception:
                pass

    status_resp = get_provider_status(
        cfg,
        do_check=True,
        check_proxy=True,
        probe_fn=probe_openai_compat,
        live_client_fn=get_live_client_if_any,
    )
    sync_result["provider_status"] = status_resp
    return jsonify(sync_result), 200
