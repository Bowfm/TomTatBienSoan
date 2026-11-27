"""Blueprint: system — cập nhật hệ thống, xóa file, quản lý bộ nhớ tự học & quy tắc."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from ... import config as _cfg_mod
from ...llm import (
    LLMError,
    get_configured_models,
    get_provider_summary,
    get_rpd_status,
    probe_openai_compat,
)
from ...services.batch_service import get_live_client_if_any, reset_cached_client
from ...services.file_service import FileService
from ..batch import make_client

bp = Blueprint("system", __name__)


def _cfg():
    return current_app.config["TOMTAT_CFG"]


def _mock():
    return current_app.config.get("TOMTAT_MOCK", False)


def _service() -> FileService:
    return FileService(_cfg())


@bp.post("/api/delete-files")
def api_delete_files():
    """Xóa một hoặc nhiều file (hoặc toàn bộ batch trong ngày) khỏi input\\, work\\ và output\\."""
    payload = request.get_json(force=True) or {}
    mode = payload.get("mode", "selected")  # selected | pending | approved | all
    req_stems = [str(s).replace(".docx", "") for s in (payload.get("stems") or [])]

    svc = _service()
    deleted = svc.delete_files(stems=req_stems, mode=mode)
    return jsonify({
        "ok": True,
        "deleted": deleted,
        "count": len(deleted),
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


@bp.get("/api/memory")
def api_memory_info():
    """Trả về thông tin chi tiết kho bộ nhớ tự học, sổ tay quy tắc và thống kê file nghi hủy."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    provider = _cfg_mod.get_llm_provider(cfg)
    if provider == "openai_compat":
        oc = _cfg_mod.get_openai_compat_config(cfg)
        mbs = oc.get("model_by_step") or {}
        fbs = oc.get("fallback_models_by_step") or {}
        distill_primary = mbs.get("distill_rules") or oc["model"]
        distill_fallbacks = list(fbs.get("distill_rules") or oc.get("fallback_models") or [])
    else:
        g = cfg.get("gemini") or {}
        mbs = g.get("model_by_step") or {}
        fbs = g.get("fallback_models_by_step") or {}
        distill_primary = mbs.get("distill_rules") or "gemini-3.5-flash-lite"
        distill_fallbacks = list(fbs.get("distill_rules") or ["gemini-3.1-flash-lite"])
    info = svc.get_memory_info()
    info["distill_model_chain"] = [distill_primary, *[m for m in distill_fallbacks if m != distill_primary]]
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
    """Đúc kết Sổ tay quy tắc bằng model riêng `distill_rules` (Flash-Lite, 0 RPD model chính)."""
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
    cfg = _cfg()
    cfg.reload()
    provider = _cfg_mod.get_llm_provider(cfg)
    oc = _cfg_mod.get_openai_compat_config(cfg)
    keys = _cfg_mod.get_api_keys()
    do_check = request.args.get("check", "").strip().lower() in ("1", "true", "yes")
    check_proxy = request.args.get("check_proxy", "").strip().lower() in ("1", "true", "yes")

    resp: dict = {
        "ok": True,
        "llm_provider": provider,
        "provider_info": get_provider_summary(cfg),
        "openai_compat": {
            "base_url": oc["base_url"],
            "base_urls": list(oc.get("base_urls") or []),
            "has_api_key": bool(oc["api_key"]),
            "model": oc["model"],
            "fallback_models": list(oc["fallback_models"]),
            "strict_model": bool(oc["strict_model"]),
            "require_reasoning": bool(oc.get("require_reasoning", False)),
            "retry_until_draft": bool(oc.get("retry_until_draft", False)),
            "fallback_on_transient_errors": bool(oc.get("fallback_on_transient_errors", True)),
            "min_interval_s": float(oc["min_interval_s"]),
            "max_workers": int(oc["max_workers"]),
            "timeout_s": float(oc["timeout_s"]),
            "deadline_breaker_threshold": int(oc.get("deadline_breaker_threshold", 0)),
            "use_response_format": bool(oc["use_response_format"]),
            "send_system_as_user": bool(oc["send_system_as_user"]),
            "reasoning_effort": dict(oc.get("reasoning_effort") or {}),
            "reasoning_effort_by_model": dict(oc.get("reasoning_effort_by_model") or {}),
        },
        "has_gemini_api_key": bool(keys),
        "gemini_key_count": len(keys),
        "pool_scaling": _cfg_mod.get_pool_scaling(cfg, api_keys=keys),
        "configured_models": get_configured_models(cfg),
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
    }
    live_client = get_live_client_if_any(cfg) if provider == "openai_compat" else None
    if check_proxy or (do_check and provider == "openai_compat"):
        probe = probe_openai_compat(cfg)
        resp["probe"] = probe
        if live_client is not None and hasattr(live_client, "reset_endpoint_health"):
            ok_urls = [
                str(ep.get("base_url") or "")
                for ep in (probe.get("endpoints") or [])
                if ep.get("ok") and ep.get("base_url")
            ]
            if ok_urls:
                # GET /models chỉ chứng minh kết nối & cookie hợp lệ; tuyệt đối không tự gỡ cách ly
                # missing_reasoning / downgrade khi tài khoản vừa chạm trần Thinking giữa đợt chạy.
                live_client.reset_endpoint_health(
                    ok_urls,
                    only_kinds={"connection", "session_expired", "auth"},
                )
    if live_client is not None and hasattr(live_client, "get_endpoints_status"):
        resp["live_endpoints"] = live_client.get_endpoints_status()
    return jsonify(resp)


@bp.post("/api/provider/config")
def api_provider_save_config():
    """Chuyển đổi nhanh nhà cung cấp AI (gemini <-> openai_compat) và/hoặc lưu cấu hình Proxy vào config.local.yaml."""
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
                "error": "Đang có tiến trình AI chạy. Vui lòng đợi chạy xong hoặc bấm Dừng AI trước khi đổi nguồn AI.",
            }), 409

    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}), 400

    cur_provider = _cfg_mod.get_llm_provider(cfg)
    raw_prov = payload.get("provider")
    target_provider = cur_provider
    if raw_prov is not None and str(raw_prov).strip() != "":
        cand = str(raw_prov).strip().lower()
        if cand not in _cfg_mod.VALID_LLM_PROVIDERS:
            return jsonify({
                "ok": False,
                "error": f"Nhà cung cấp '{cand}' không hợp lệ (chỉ hỗ trợ: gemini, openai_compat).",
            }), 400
        target_provider = cand

    patch: dict = {"llm": {"provider": target_provider}}

    oc_in = payload.get("openai_compat") if isinstance(payload.get("openai_compat"), dict) else {}
    # Hỗ trợ truyền phẳng các trường proxy ngay ở top-level payload cho gọn
    flat_keys = (
        "base_url",
        "base_urls",
        "api_key",
        "clear_api_key",
        "model",
        "fallback_models",
        "strict_model",
        "require_reasoning",
        "retry_until_draft",
        "fallback_on_transient_errors",
        "min_interval_s",
        "max_workers",
        "timeout_s",
        "deadline_breaker_threshold",
        "use_response_format",
        "send_system_as_user",
        "reasoning_effort",
        "reasoning_effort_by_model",
    )
    oc_merged = dict(oc_in)
    for fk in flat_keys:
        if fk in payload and fk not in oc_merged:
            oc_merged[fk] = payload[fk]

    if oc_merged:
        oc_patch: dict = {}
        if "base_urls" in oc_merged:
            urls = _cfg_mod._normalize_openai_base_urls(oc_merged["base_urls"])
            if not urls or any(not (u.startswith("http://") or u.startswith("https://")) for u in urls):
                return jsonify({
                    "ok": False,
                    "error": "Mỗi địa chỉ Proxy trong base_urls phải bắt đầu bằng http:// hoặc https://.",
                }), 400
            oc_patch["base_url"] = urls[0]
            oc_patch["base_urls"] = urls
        elif "base_url" in oc_merged:
            urls = _cfg_mod._normalize_openai_base_urls(oc_merged["base_url"])
            if not urls or any(not (u.startswith("http://") or u.startswith("https://")) for u in urls):
                return jsonify({
                    "ok": False,
                    "error": "Địa chỉ Proxy (base_url) phải bắt đầu bằng http:// hoặc https://.",
                }), 400
            oc_patch["base_url"] = urls[0]
            oc_patch["base_urls"] = urls if len(urls) > 1 else []
        if oc_merged.get("clear_api_key"):
            oc_patch["api_key"] = ""
        elif "api_key" in oc_merged:
            ak = str(oc_merged["api_key"] or "").strip()
            if ak != "***":
                oc_patch["api_key"] = ak
        if "model" in oc_merged:
            m_val = str(oc_merged["model"] or "").strip()
            if not m_val:
                return jsonify({"ok": False, "error": "Tên model Proxy không được để trống."}), 400
            oc_patch["model"] = m_val
        if "fallback_models" in oc_merged:
            raw_fb = oc_merged["fallback_models"]
            if isinstance(raw_fb, str):
                fbs = [x.strip() for x in raw_fb.replace("\n", ",").split(",") if x.strip()]
            elif isinstance(raw_fb, list):
                fbs = [str(x).strip() for x in raw_fb if str(x or "").strip()]
            else:
                fbs = []
            oc_patch["fallback_models"] = fbs
        if "strict_model" in oc_merged:
            oc_patch["strict_model"] = bool(oc_merged["strict_model"])
        if "require_reasoning" in oc_merged:
            oc_patch["require_reasoning"] = bool(oc_merged["require_reasoning"])
        if "retry_until_draft" in oc_merged:
            oc_patch["retry_until_draft"] = bool(oc_merged["retry_until_draft"])
        if "fallback_on_transient_errors" in oc_merged:
            oc_patch["fallback_on_transient_errors"] = bool(oc_merged["fallback_on_transient_errors"])
        if "use_response_format" in oc_merged:
            oc_patch["use_response_format"] = bool(oc_merged["use_response_format"])
        if "send_system_as_user" in oc_merged:
            oc_patch["send_system_as_user"] = bool(oc_merged["send_system_as_user"])
        if "min_interval_s" in oc_merged:
            try:
                mi = float(oc_merged["min_interval_s"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "min_interval_s phải là số hợp lệ."}), 400
            if mi < 0 or mi > 300:
                return jsonify({"ok": False, "error": "min_interval_s phải nằm trong khoảng 0..300 giây."}), 400
            oc_patch["min_interval_s"] = round(mi, 2)
        if "timeout_s" in oc_merged:
            try:
                to_s = float(oc_merged["timeout_s"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "timeout_s phải là số hợp lệ."}), 400
            if to_s != 0 and (to_s < 10 or to_s > 1800):
                return jsonify({"ok": False, "error": "timeout_s phải bằng 0 (không giới hạn) hoặc nằm trong khoảng 10..1800 giây."}), 400
            oc_patch["timeout_s"] = round(to_s, 1)
        if "deadline_breaker_threshold" in oc_merged:
            try:
                dbt = int(oc_merged["deadline_breaker_threshold"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "deadline_breaker_threshold phải là số nguyên >= 0."}), 400
            oc_patch["deadline_breaker_threshold"] = max(0, min(dbt, 50))
        if "max_workers" in oc_merged:
            try:
                mw = int(oc_merged["max_workers"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "max_workers phải là số nguyên hợp lệ."}), 400
            global_cap = cfg.get("max_workers")
            base_cap = int(global_cap) if isinstance(global_cap, int) and global_cap > 0 else 3
            eff_urls = (
                oc_patch.get("base_urls")
                if "base_urls" in oc_patch and oc_patch.get("base_urls")
                else (_cfg_mod.get_openai_compat_config(cfg).get("base_urls") or [])
            )
            cap_limit = max(base_cap, min(len(eff_urls), _cfg_mod.MAX_PROXY_WORKERS))
            oc_patch["max_workers"] = max(1, min(mw, cap_limit))
        if isinstance(oc_merged.get("reasoning_effort"), dict):
            cleaned_re = {}
            for k_re, v_re in oc_merged["reasoning_effort"].items():
                ks = str(k_re or "").strip()
                vs = str(v_re or "").strip().lower()
                if ks and vs in ("", "low", "medium", "high"):
                    cleaned_re[ks] = vs
            if cleaned_re:
                oc_patch["reasoning_effort"] = cleaned_re
        if isinstance(oc_merged.get("reasoning_effort_by_model"), dict):
            cleaned_rem: dict = {}
            for mk, mv in oc_merged["reasoning_effort_by_model"].items():
                mks = str(mk or "").strip()
                if not mks:
                    continue
                if isinstance(mv, str):
                    vs = mv.strip().lower()
                    if vs in ("low", "medium", "high"):
                        cleaned_rem[mks] = vs
                elif isinstance(mv, dict):
                    sub: dict[str, str] = {}
                    for sk, sv in mv.items():
                        sks = str(sk or "").strip()
                        svs = str(sv or "").strip().lower()
                        if sks and svs in ("", "low", "medium", "high"):
                            sub[sks] = svs
                    if sub:
                        cleaned_rem[mks] = sub
            oc_patch["reasoning_effort_by_model"] = cleaned_rem
        if oc_patch:
            patch["openai_compat"] = oc_patch

    # Nếu trước đó server chạy với --provider từ CLI, thao tác đổi từ Web UI sẽ gỡ override tạm đó
    if hasattr(cfg, "_cli_provider_override"):
        delattr(cfg, "_cli_provider_override")

    _cfg_mod.save_local_config_override(cfg.root, patch)
    cfg.reload()
    reset_cached_client()

    keys = _cfg_mod.get_api_keys()
    resp: dict = {
        "ok": True,
        "llm_provider": _cfg_mod.get_llm_provider(cfg),
        "provider_info": get_provider_summary(cfg),
        "has_gemini_api_key": bool(keys),
        "gemini_key_count": len(keys),
        "pool_scaling": _cfg_mod.get_pool_scaling(cfg, api_keys=keys),
        "configured_models": get_configured_models(cfg),
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
    }
    if payload.get("probe") and resp["llm_provider"] == "openai_compat":
        resp["probe"] = probe_openai_compat(cfg)
    return jsonify(resp)
