"""ProviderService — quản lý trạng thái, kiểm tra sức khỏe và lưu cấu hình nguồn AI (`config.local.yaml`)."""
from __future__ import annotations

import time
from typing import Callable

from .. import config as _cfg_mod
from ..config import Config
from ..llm import (
    get_configured_models,
    get_provider_summary,
    get_rpd_status,
    lock_proxy_account_on_disk,
    probe_openai_compat,
    unlock_proxy_accounts_on_disk,
)
from ..llm.openai_compat import (
    _proxy_label,
    _proxy_short_tag,
    build_proxy_lock_reason,
    format_unlock_at_vi,
    get_proxy_lock_summary,
    normalize_proxy_url,
)
from .client_service import get_live_client_if_any, reset_cached_client

_PROXY_FLAT_KEYS = (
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


def build_proxy_endpoints_snapshot(cfg: Config, live_client=None) -> list[dict]:
    """Trả về danh sách trạng thái đầy đủ từng tài khoản Proxy (kết hợp RAM live client và trạng thái khóa tạm trên đĩa)."""
    if live_client is not None and hasattr(live_client, "get_endpoints_status"):
        return live_client.get_endpoints_status()
    oc = _cfg_mod.get_openai_compat_config(cfg)
    oc_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    if not oc_urls:
        return []
    now_wall = time.time()
    lock_sum = get_proxy_lock_summary(cfg, urls=oc_urls, now=now_wall)
    locks_by_url = lock_sum["locks_by_url"]
    out: list[dict] = []
    for idx, u in enumerate(oc_urls, start=1):
        meta = locks_by_url.get(u)
        if meta is not None:
            ue = meta.get("unlock_at_epoch")
            rem_s = round(max(0.0, float(ue) - now_wall), 1) if ue is not None else None
            out.append(
                {
                    "index": idx,
                    "base_url": u,
                    "label": _proxy_label(u),
                    "short_label": _proxy_short_tag(u, idx),
                    "in_flight": 0,
                    "active_stem": "",
                    "active_step": "",
                    "active_model": "",
                    "disabled": True,
                    "fully_disabled": True,
                    "disabled_kind": "manual_locked",
                    "disabled_reason": build_proxy_lock_reason(meta, now=now_wall),
                    "disabled_models": [],
                    "cooldown_remaining_s": 0.0,
                    "manual_locked": True,
                    "draining": False,
                    "locked_at": str(meta.get("locked_at") or ""),
                    "locked_at_epoch": float(meta.get("locked_at_epoch") or 0.0),
                    "unlock_at": str(meta.get("unlock_at") or ""),
                    "unlock_at_epoch": ue,
                    "unlock_at_vi": format_unlock_at_vi(ue, now=now_wall),
                    "unlock_remaining_s": rem_s,
                    "lock_note": str(meta.get("note") or ""),
                }
            )
        else:
            out.append(
                {
                    "index": idx,
                    "base_url": u,
                    "label": _proxy_label(u),
                    "short_label": _proxy_short_tag(u, idx),
                    "in_flight": 0,
                    "active_stem": "",
                    "active_step": "",
                    "active_model": "",
                    "disabled": False,
                    "fully_disabled": False,
                    "disabled_kind": "",
                    "disabled_reason": "",
                    "disabled_models": [],
                    "cooldown_remaining_s": 0.0,
                    "manual_locked": False,
                    "draining": False,
                    "locked_at": "",
                    "locked_at_epoch": 0.0,
                    "unlock_at": "",
                    "unlock_at_epoch": None,
                    "unlock_at_vi": "",
                    "unlock_remaining_s": None,
                    "lock_note": "",
                }
            )
    return out


def _is_batch_busy(mgr) -> bool:
    if mgr is None:
        return False
    st = mgr.status()
    return bool(
        st.get("active")
        or st.get("running")
        or st.get("all_running")
        or st.get("rerun_running")
        or st.get("queued_rerun_stems")
    )


def get_provider_status(
    cfg: Config,
    *,
    do_check: bool = False,
    check_proxy: bool = False,
    probe_fn: Callable = probe_openai_compat,
    live_client_fn: Callable = get_live_client_if_any,
) -> dict:
    """Trả về trạng thái nhà cung cấp AI hiện hành và (tùy chọn) kiểm tra kết nối thực tế tới Proxy."""
    cfg.reload()
    provider = _cfg_mod.get_llm_provider(cfg)
    oc = _cfg_mod.get_openai_compat_config(cfg)
    keys = _cfg_mod.get_api_keys()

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
    live_client = live_client_fn(cfg) if provider == "openai_compat" else None
    if check_proxy or (do_check and provider == "openai_compat"):
        probe = probe_fn(cfg)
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
    if provider == "openai_compat":
        resp["live_endpoints"] = build_proxy_endpoints_snapshot(cfg, live_client=live_client)
    elif live_client is not None and hasattr(live_client, "get_endpoints_status"):
        resp["live_endpoints"] = live_client.get_endpoints_status()
    return resp


def _validate_openai_compat_patch(cfg: Config, oc_merged: dict) -> tuple[dict | None, str | None]:
    oc_patch: dict = {}
    if "base_urls" in oc_merged:
        urls = _cfg_mod._normalize_openai_base_urls(oc_merged["base_urls"])
        if not urls or any(not (u.startswith("http://") or u.startswith("https://")) for u in urls):
            return None, "Mỗi địa chỉ Proxy trong base_urls phải bắt đầu bằng http:// hoặc https://."
        oc_patch["base_url"] = urls[0]
        oc_patch["base_urls"] = urls
    elif "base_url" in oc_merged:
        urls = _cfg_mod._normalize_openai_base_urls(oc_merged["base_url"])
        if not urls or any(not (u.startswith("http://") or u.startswith("https://")) for u in urls):
            return None, "Địa chỉ Proxy (base_url) phải bắt đầu bằng http:// hoặc https://."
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
            return None, "Tên model Proxy không được để trống."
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
    for bkey in (
        "strict_model",
        "require_reasoning",
        "retry_until_draft",
        "fallback_on_transient_errors",
        "use_response_format",
        "send_system_as_user",
    ):
        if bkey in oc_merged:
            oc_patch[bkey] = bool(oc_merged[bkey])
    if "min_interval_s" in oc_merged:
        try:
            mi = float(oc_merged["min_interval_s"])
        except (TypeError, ValueError):
            return None, "min_interval_s phải là số hợp lệ."
        if mi < 0 or mi > 300:
            return None, "min_interval_s phải nằm trong khoảng 0..300 giây."
        oc_patch["min_interval_s"] = round(mi, 2)
    if "timeout_s" in oc_merged:
        try:
            to_s = float(oc_merged["timeout_s"])
        except (TypeError, ValueError):
            return None, "timeout_s phải là số hợp lệ."
        if to_s != 0 and (to_s < 10 or to_s > 1800):
            return None, "timeout_s phải bằng 0 (không giới hạn) hoặc nằm trong khoảng 10..1800 giây."
        oc_patch["timeout_s"] = round(to_s, 1)
    if "deadline_breaker_threshold" in oc_merged:
        try:
            dbt = int(oc_merged["deadline_breaker_threshold"])
        except (TypeError, ValueError):
            return None, "deadline_breaker_threshold phải là số nguyên >= 0."
        oc_patch["deadline_breaker_threshold"] = max(0, min(dbt, 50))
    if "max_workers" in oc_merged:
        try:
            mw = int(oc_merged["max_workers"])
        except (TypeError, ValueError):
            return None, "max_workers phải là số nguyên hợp lệ."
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
    return oc_patch, None


def save_provider_config(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    probe_fn: Callable = probe_openai_compat,
    reset_client_fn: Callable = reset_cached_client,
) -> tuple[dict, int]:
    """Chuyển đổi nhà cung cấp AI và/hoặc lưu cấu hình Proxy vào `config.local.yaml`."""
    if _is_batch_busy(batch_mgr):
        return {
            "ok": False,
            "error": "Đang có tiến trình AI chạy. Vui lòng đợi chạy xong hoặc bấm Dừng AI trước khi đổi nguồn AI.",
        }, 409

    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400

    cur_provider = _cfg_mod.get_llm_provider(cfg)
    raw_prov = payload.get("provider")
    target_provider = cur_provider
    if raw_prov is not None and str(raw_prov).strip() != "":
        cand = str(raw_prov).strip().lower()
        if cand not in _cfg_mod.VALID_LLM_PROVIDERS:
            return {
                "ok": False,
                "error": f"Nhà cung cấp '{cand}' không hợp lệ (chỉ hỗ trợ: gemini, openai_compat).",
            }, 400
        target_provider = cand

    patch: dict = {"llm": {"provider": target_provider}}

    oc_in = payload.get("openai_compat") if isinstance(payload.get("openai_compat"), dict) else {}
    oc_merged = dict(oc_in)
    for fk in _PROXY_FLAT_KEYS:
        if fk in payload and fk not in oc_merged:
            oc_merged[fk] = payload[fk]

    if oc_merged:
        oc_patch, err_msg = _validate_openai_compat_patch(cfg, oc_merged)
        if err_msg:
            return {"ok": False, "error": err_msg}, 400
        if oc_patch:
            patch["openai_compat"] = oc_patch

    if hasattr(cfg, "_cli_provider_override"):
        delattr(cfg, "_cli_provider_override")

    _cfg_mod.save_local_config_override(cfg.root, patch)
    cfg.reload()
    reset_client_fn()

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
        resp["probe"] = probe_fn(cfg)
    if resp["llm_provider"] == "openai_compat":
        resp["live_endpoints"] = build_proxy_endpoints_snapshot(cfg)
    return resp, 200


def lock_proxy_account(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Khóa tạm 1 tài khoản Proxy (vô thời hạn hoặc kèm mốc hẹn giờ mở khóa); cho phép thao tác ngay khi batch đang chạy."""
    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400

    oc = _cfg_mod.get_openai_compat_config(cfg)
    configured_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    raw_url = payload.get("base_url") or payload.get("url") or ""
    target_url = normalize_proxy_url(str(raw_url))
    if not target_url:
        return {"ok": False, "error": "Thiếu địa chỉ tài khoản Proxy cần khóa (base_url)."}, 400
    if configured_urls and target_url not in configured_urls:
        return {
            "ok": False,
            "error": f"Tài khoản Proxy '{target_url}' không nằm trong cấu hình hiện hành.",
        }, 400

    unlock_at = payload.get("unlock_at")
    unlock_at_epoch = payload.get("unlock_at_epoch")
    duration_minutes = payload.get("duration_minutes")
    note = str(payload.get("note") or "").strip()

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    try:
        if live_client is not None and hasattr(live_client, "lock_account"):
            entry = live_client.lock_account(
                target_url,
                unlock_at=unlock_at,
                unlock_at_epoch=unlock_at_epoch,
                duration_minutes=duration_minutes,
                note=note,
            )
        else:
            entry = lock_proxy_account_on_disk(
                cfg,
                target_url,
                unlock_at=unlock_at,
                unlock_at_epoch=unlock_at_epoch,
                duration_minutes=duration_minutes,
                note=note,
            )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400

    if batch_mgr is not None and hasattr(batch_mgr, "notify_proxy_locks_changed"):
        batch_mgr.notify_proxy_locks_changed()

    keys = _cfg_mod.get_api_keys()
    live_endpoints = build_proxy_endpoints_snapshot(cfg, live_client=live_client)
    scaling = _cfg_mod.get_pool_scaling(cfg, api_keys=keys)
    allowed_workers = (
        batch_mgr.get_allowed_workers()
        if batch_mgr is not None and hasattr(batch_mgr, "get_allowed_workers")
        else scaling.get("effective_workers", scaling.get("recommended_workers", 1))
    )
    return {
        "ok": True,
        "entry": entry,
        "provider_info": get_provider_summary(cfg),
        "pool_scaling": scaling,
        "allowed_workers": allowed_workers,
        "live_endpoints": live_endpoints,
    }, 200


def unlock_proxy_account(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Mở khóa 1 hoặc toàn bộ tài khoản Proxy đang khóa tạm; tự xóa cờ cách ly runtime cũ và đánh thức batch ngay."""
    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400

    unlock_all = bool(payload.get("all"))
    targets: list[str] | None = None
    if not unlock_all:
        if isinstance(payload.get("base_urls"), list):
            targets = [normalize_proxy_url(str(u)) for u in payload["base_urls"] if normalize_proxy_url(str(u))]
        else:
            u = normalize_proxy_url(str(payload.get("base_url") or payload.get("url") or ""))
            if not u:
                return {"ok": False, "error": "Thiếu địa chỉ tài khoản Proxy cần mở khóa (hoặc gửi all=true)."}, 400
            targets = [u]

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    if live_client is not None and hasattr(live_client, "unlock_account"):
        unlocked = live_client.unlock_account(base_urls=None if unlock_all else targets)
    else:
        unlocked = unlock_proxy_accounts_on_disk(cfg, base_urls=None if unlock_all else targets)

    if batch_mgr is not None and hasattr(batch_mgr, "notify_proxy_locks_changed"):
        batch_mgr.notify_proxy_locks_changed()

    keys = _cfg_mod.get_api_keys()
    live_endpoints = build_proxy_endpoints_snapshot(cfg, live_client=live_client)
    scaling = _cfg_mod.get_pool_scaling(cfg, api_keys=keys)
    allowed_workers = (
        batch_mgr.get_allowed_workers()
        if batch_mgr is not None and hasattr(batch_mgr, "get_allowed_workers")
        else scaling.get("effective_workers", scaling.get("recommended_workers", 1))
    )
    return {
        "ok": True,
        "unlocked": unlocked,
        "unlocked_count": len(unlocked),
        "provider_info": get_provider_summary(cfg),
        "pool_scaling": scaling,
        "allowed_workers": allowed_workers,
        "live_endpoints": live_endpoints,
    }, 200
