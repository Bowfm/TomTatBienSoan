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
    _strip_model_prefix,
    build_policy_for_role,
    build_proxy_lock_reason,
    format_unlock_at_vi,
    get_proxy_lock_summary,
    list_policy_presets_meta,
    normalize_endpoint_policies_map,
    normalize_proxy_url,
    policy_to_status_fields,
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
    "allow_pro_judge_backfill",
    "fallback_on_transient_errors",
    "model_outage_threshold",
    "model_outage_cooldown_s",
    "min_interval_s",
    "max_workers",
    "timeout_s",
    "deadline_breaker_threshold",
    "use_response_format",
    "send_system_as_user",
    "reasoning_effort",
    "reasoning_effort_by_model",
    "endpoint_policies",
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
    policies_by_url = oc.get("endpoint_policies") or {}
    out: list[dict] = []
    for idx, u in enumerate(oc_urls, start=1):
        meta = locks_by_url.get(u)
        pol_fields = policy_to_status_fields(policies_by_url.get(u))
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
                    "refusal_cooldown_remaining_s": 0.0,
                    "refusal_cooldown_until_epoch": None,
                    "refusal_cooldown_models": [],
                    "refusal_cooldown_state": "",
                    "refusal_cooldown_reason": "",
                    "downgrade_cooldown_remaining_s": 0.0,
                    "downgrade_cooldown_until_epoch": None,
                    "downgrade_cooldown_models": [],
                    "downgrade_cooldown_state": "",
                    "downgrade_cooldown_reason": "",
                    "missing_reasoning_cooldown_remaining_s": 0.0,
                    "missing_reasoning_cooldown_until_epoch": None,
                    "missing_reasoning_cooldown_models": [],
                    "missing_reasoning_cooldown_state": "",
                    "missing_reasoning_cooldown_reason": "",
                    "manual_locked": True,
                    "draining": False,
                    "locked_at": str(meta.get("locked_at") or ""),
                    "locked_at_epoch": float(meta.get("locked_at_epoch") or 0.0),
                    "unlock_at": str(meta.get("unlock_at") or ""),
                    "unlock_at_epoch": ue,
                    "unlock_at_vi": format_unlock_at_vi(ue, now=now_wall),
                    "unlock_remaining_s": rem_s,
                    "lock_note": str(meta.get("note") or ""),
                    **pol_fields,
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
                    "refusal_cooldown_remaining_s": 0.0,
                    "refusal_cooldown_until_epoch": None,
                    "refusal_cooldown_models": [],
                    "refusal_cooldown_state": "",
                    "refusal_cooldown_reason": "",
                    "downgrade_cooldown_remaining_s": 0.0,
                    "downgrade_cooldown_until_epoch": None,
                    "downgrade_cooldown_models": [],
                    "downgrade_cooldown_state": "",
                    "downgrade_cooldown_reason": "",
                    "missing_reasoning_cooldown_remaining_s": 0.0,
                    "missing_reasoning_cooldown_until_epoch": None,
                    "missing_reasoning_cooldown_models": [],
                    "missing_reasoning_cooldown_state": "",
                    "missing_reasoning_cooldown_reason": "",
                    "manual_locked": False,
                    "draining": False,
                    "locked_at": "",
                    "locked_at_epoch": 0.0,
                    "unlock_at": "",
                    "unlock_at_epoch": None,
                    "unlock_at_vi": "",
                    "unlock_remaining_s": None,
                    "lock_note": "",
                    **pol_fields,
                }
            )
    return out


def build_proxy_model_outages_snapshot(cfg: Config, live_client=None) -> list[dict]:  # noqa: ARG001
    """Trả về danh sách các model Proxy đang tạm hạ nhiệt nghẽn / đang thăm dò hồi phục (từ RAM live client)."""
    if live_client is not None and hasattr(live_client, "get_model_outages_status"):
        return live_client.get_model_outages_status()
    return []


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
            "allow_pro_judge_backfill": bool(oc.get("allow_pro_judge_backfill", False)),
            "fallback_on_transient_errors": bool(oc.get("fallback_on_transient_errors", True)),
            "model_outage_threshold": int(oc.get("model_outage_threshold", 0)),
            "model_outage_cooldown_s": float(oc.get("model_outage_cooldown_s", 600.0)),
            "min_interval_s": float(oc["min_interval_s"]),
            "max_workers": int(oc["max_workers"]),
            "timeout_s": float(oc["timeout_s"]),
            "deadline_breaker_threshold": int(oc.get("deadline_breaker_threshold", 0)),
            "use_response_format": bool(oc["use_response_format"]),
            "send_system_as_user": bool(oc["send_system_as_user"]),
            "reasoning_effort": dict(oc.get("reasoning_effort") or {}),
            "reasoning_effort_by_model": dict(oc.get("reasoning_effort_by_model") or {}),
            "endpoint_policies": dict(oc.get("endpoint_policies") or {}),
        },
        "policy_presets": list_policy_presets_meta(
            oc["model"],
            oc.get("fallback_models") or [],
            judge_model=str((oc.get("model_by_step") or {}).get("judge") or ""),
        ),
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
        if live_client is not None and hasattr(live_client, "mark_endpoint_tool40_rejected_by_url"):
            for ep in (probe.get("endpoints") or []):
                if ep.get("ok") and ep.get("base_url") and ep.get("tool40_rejected"):
                    live_client.mark_endpoint_tool40_rejected_by_url(str(ep["base_url"]), True)
    if provider == "openai_compat":
        resp["live_endpoints"] = build_proxy_endpoints_snapshot(cfg, live_client=live_client)
        resp["model_outages"] = build_proxy_model_outages_snapshot(cfg, live_client=live_client)
    elif live_client is not None and hasattr(live_client, "get_endpoints_status"):
        resp["live_endpoints"] = live_client.get_endpoints_status()
        resp["model_outages"] = build_proxy_model_outages_snapshot(cfg, live_client=live_client)
    else:
        resp["model_outages"] = []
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
        "allow_pro_judge_backfill",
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
    if "model_outage_threshold" in oc_merged:
        try:
            mot = int(oc_merged["model_outage_threshold"])
        except (TypeError, ValueError):
            return None, "model_outage_threshold phải là số nguyên >= 0."
        if mot < 0 or mot > 20:
            return None, "model_outage_threshold phải nằm trong khoảng 0..20 (0 = tắt mạch ngắt nghẽn)."
        oc_patch["model_outage_threshold"] = mot
    if "model_outage_cooldown_s" in oc_merged:
        try:
            moc = float(oc_merged["model_outage_cooldown_s"])
        except (TypeError, ValueError):
            return None, "model_outage_cooldown_s phải là số hợp lệ."
        if moc < 0 or moc > 7200:
            return None, "model_outage_cooldown_s phải nằm trong khoảng 0..7200 giây (tối đa 120 phút)."
        oc_patch["model_outage_cooldown_s"] = round(moc, 1)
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
    elif oc_patch.get("reasoning_effort"):
        # BUG-134: Khi lưu `reasoning_effort` (ví dụ từ Web UI Cấu hình Proxy) mà không gửi
        # tường minh `reasoning_effort_by_model`, đồng bộ luôn các bước vừa sửa vào bản ghi
        # ghi đè hiện có của model đang chạy bước đó để tránh bị mức cũ trong
        # `reasoning_effort_by_model` âm thầm đè lại (vẫn giữ nguyên các model dự phòng khác).
        cur_oc = _cfg_mod.get_openai_compat_config(cfg)
        cur_rem = cur_oc.get("reasoning_effort_by_model")
        if isinstance(cur_rem, dict) and cur_rem:
            eff_primary = str(oc_patch.get("model") or cur_oc.get("model") or "").strip()
            cur_mbs = cur_oc.get("model_by_step") if isinstance(cur_oc.get("model_by_step"), dict) else {}
            synced_rem: dict[str, dict[str, str]] = {}
            for sk, sv in oc_patch["reasoning_effort"].items():
                if not sv:
                    continue
                step_model = str(cur_mbs.get(sk) or eff_primary).strip()
                step_mkey = _strip_model_prefix(step_model)
                if not step_mkey:
                    continue
                for mk, mv in cur_rem.items():
                    if _strip_model_prefix(mk) != step_mkey:
                        continue
                    if mk not in synced_rem:
                        if isinstance(mv, dict):
                            synced_rem[mk] = {
                                str(k).strip(): str(v).strip().lower()
                                for k, v in mv.items()
                                if str(k).strip() and v is not None
                            }
                        elif isinstance(mv, str) and mv.strip():
                            synced_rem[mk] = {"default": mv.strip().lower()}
                        else:
                            synced_rem[mk] = {}
                    synced_rem[mk][sk] = sv
            if synced_rem:
                oc_patch["reasoning_effort_by_model"] = synced_rem
    if "endpoint_policies" in oc_merged:
        eff_model = str(oc_patch.get("model") or _cfg_mod.get_openai_compat_config(cfg).get("model") or "")
        try:
            oc_patch["endpoint_policies"] = normalize_endpoint_policies_map(
                oc_merged.get("endpoint_policies"),
                primary_model=eff_model,
                strict=True,
            )
        except ValueError as exc:
            return None, str(exc)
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
        resp["model_outages"] = []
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
        "model_outages": build_proxy_model_outages_snapshot(cfg, live_client=live_client),
    }, 200


def set_proxy_pro_judge_backfill(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Bật/tắt nóng tùy chọn cho phép các tài khoản Pro chấm bù G-Eval sau khi chạy xong hết bài chính (`BUG-141`).

    Lưu bền vững vào `config.local.yaml` (`openai_compat.allow_pro_judge_backfill`) và đồng bộ ngay
    vào `BatchManager` kể cả khi đang chạy AI hoặc đang chấm bù G-Eval.
    """
    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400
    if "enabled" in payload:
        enabled = bool(payload.get("enabled"))
    elif "allow_pro_judge_backfill" in payload:
        enabled = bool(payload.get("allow_pro_judge_backfill"))
    else:
        return {"ok": False, "error": "Thiếu tham số boolean 'enabled' (hoặc 'allow_pro_judge_backfill')."}, 400

    _cfg_mod.save_local_config_override(
        cfg.root,
        {"openai_compat": {"allow_pro_judge_backfill": enabled}},
    )
    cfg.reload()
    if batch_mgr is not None and hasattr(batch_mgr, "notify_proxy_locks_changed"):
        batch_mgr.notify_proxy_locks_changed()

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    return {
        "ok": True,
        "allow_pro_judge_backfill": enabled,
        "provider_info": get_provider_summary(cfg),
        "live_endpoints": build_proxy_endpoints_snapshot(cfg, live_client=live_client),
        "model_outages": build_proxy_model_outages_snapshot(cfg, live_client=live_client),
    }, 200


def reset_proxy_model_outage(
    cfg: Config,
    payload: dict | None = None,
    *,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Xóa trạng thái tạm hạ nhiệt nghẽn của model Proxy hoặc tạm nghỉ do từ chối của tài khoản Proxy để thử lại ngay."""
    cfg.reload()
    data = payload if isinstance(payload, dict) else {}
    target_models: list[str] | str | None = None
    target_urls: list[str] | None = None
    if not data.get("all"):
        if isinstance(data.get("models"), list):
            cleaned = [str(m).strip() for m in data["models"] if str(m or "").strip()]
            target_models = cleaned if cleaned else None
        elif data.get("model"):
            m_str = str(data.get("model") or "").strip()
            target_models = m_str or None
        if isinstance(data.get("base_urls"), list):
            cleaned_u = [normalize_proxy_url(str(u)) for u in data["base_urls"] if normalize_proxy_url(str(u))]
            target_urls = cleaned_u if cleaned_u else None
        elif data.get("base_url") or data.get("url"):
            u_str = normalize_proxy_url(str(data.get("base_url") or data.get("url") or ""))
            target_urls = [u_str] if u_str else None

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    cleared: list[str] = []
    cleared_endpoints: list[str] = []
    if live_client is not None:
        if target_urls is not None:
            cleared_ep_set: list[str] = []
            if hasattr(live_client, "reset_endpoint_refusal_cooldowns"):
                for u_clr in live_client.reset_endpoint_refusal_cooldowns(
                    target_urls,
                    models=target_models,
                ):
                    if u_clr not in cleared_ep_set:
                        cleared_ep_set.append(u_clr)
            if hasattr(live_client, "reset_endpoint_downgrade_cooldowns"):
                for u_clr in live_client.reset_endpoint_downgrade_cooldowns(
                    target_urls,
                    models=target_models,
                ):
                    if u_clr not in cleared_ep_set:
                        cleared_ep_set.append(u_clr)
            if hasattr(live_client, "reset_endpoint_missing_reasoning_cooldowns"):
                for u_clr in live_client.reset_endpoint_missing_reasoning_cooldowns(
                    target_urls,
                    models=target_models,
                ):
                    if u_clr not in cleared_ep_set:
                        cleared_ep_set.append(u_clr)
            cleared_endpoints = cleared_ep_set
        elif hasattr(live_client, "reset_model_outages"):
            cleared = live_client.reset_model_outages(target_models)

    return {
        "ok": True,
        "cleared": cleared,
        "cleared_endpoints": cleared_endpoints,
        "cleared_count": len(cleared) + len(cleared_endpoints),
        "model_outages": build_proxy_model_outages_snapshot(cfg, live_client=live_client),
        "provider_info": get_provider_summary(cfg),
        "live_endpoints": build_proxy_endpoints_snapshot(cfg, live_client=live_client),
    }, 200


def set_proxy_account_policy(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Đặt vai trò / chính sách phân phối (`full`, `judge_only`, `custom`) cho 1 tài khoản Proxy.

    Lưu bền vững vào `config.local.yaml` (`openai_compat.endpoint_policies`) và đồng bộ nóng vào pool RAM
    ngay cả khi batch đang chạy AI (lượt gọi đang chạy dở vẫn hoàn tất bình thường).
    """
    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400

    oc = _cfg_mod.get_openai_compat_config(cfg)
    configured_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    raw_url = payload.get("base_url") or payload.get("url") or ""
    target_url = normalize_proxy_url(str(raw_url))
    if not target_url:
        return {"ok": False, "error": "Thiếu địa chỉ tài khoản Proxy cần phân vai (base_url)."}, 400
    if configured_urls and target_url not in configured_urls:
        return {
            "ok": False,
            "error": f"Tài khoản Proxy '{target_url}' không nằm trong cấu hình hiện hành.",
        }, 400

    role = str(payload.get("role") or "full").strip().lower()
    primary_model = str(oc.get("model") or "").strip()
    try:
        policy = build_policy_for_role(
            role,
            primary_model=primary_model,
            label=str(payload.get("label") or "") if "label" in payload else "",
            allowed_steps=payload.get("allowed_steps") if "allowed_steps" in payload else None,
            disabled_models=payload.get("disabled_models") if "disabled_models" in payload else None,
            prefer_for_allowed_steps=(
                bool(payload.get("prefer_for_allowed_steps"))
                if "prefer_for_allowed_steps" in payload and payload.get("prefer_for_allowed_steps") is not None
                else None
            ),
            exclusive_for_allowed_steps=(
                bool(payload.get("exclusive_for_allowed_steps"))
                if "exclusive_for_allowed_steps" in payload
                and payload.get("exclusive_for_allowed_steps") is not None
                else None
            ),
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400

    next_policies = {
        normalize_proxy_url(k): dict(v)
        for k, v in (oc.get("endpoint_policies") or {}).items()
        if normalize_proxy_url(k) and isinstance(v, dict)
    }
    if policy is None:
        next_policies.pop(target_url, None)
    else:
        next_policies[target_url] = policy

    _cfg_mod.save_local_config_override(
        cfg.root,
        {"openai_compat": {"endpoint_policies": next_policies}},
    )
    cfg.reload()
    new_oc = _cfg_mod.get_openai_compat_config(cfg)

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    if live_client is not None and hasattr(live_client, "sync_config"):
        live_client.sync_config(cfg)

    live_endpoints = build_proxy_endpoints_snapshot(cfg, live_client=live_client)
    warnings: list[str] = []
    judge_step_model = str((new_oc.get("model_by_step") or {}).get("judge") or "").strip()
    is_judge_only_covered = bool(
        policy is not None
        and set(policy.get("allowed_steps") or []) == {"judge"}
        and judge_step_model
        and judge_step_model not in (policy.get("disabled_models") or [])
    )
    if (
        policy is not None
        and primary_model
        and primary_model in (policy.get("disabled_models") or [])
        and not (new_oc.get("fallback_models") or [])
        and not is_judge_only_covered
    ):
        warnings.append(
            f"Lưu ý: chưa cấu hình model dự phòng (fallback_models) trong khi vai trò mới bỏ qua '{primary_model}'. "
            "Hãy thêm model dự phòng (vd gemini-everyday-help) trong ⚙️ Cấu hình Proxy."
        )
    open_eps = [e for e in live_endpoints if not e.get("manual_locked")]
    if open_eps and not any(
        not (e.get("policy_allowed_steps") or []) or "abstract" in (e.get("policy_allowed_steps") or [])
        for e in open_eps
    ):
        warnings.append(
            "Lưu ý: hiện không còn tài khoản Proxy đang mở nào được phân công chạy bước Biên soạn (abstract). "
            "Hãy mở khóa ít nhất 1 tài khoản Pro (Đầy đủ) hoặc đổi vai trò tài khoản."
        )

    keys = _cfg_mod.get_api_keys()
    scaling = _cfg_mod.get_pool_scaling(cfg, api_keys=keys)
    allowed_workers = (
        batch_mgr.get_allowed_workers()
        if batch_mgr is not None and hasattr(batch_mgr, "get_allowed_workers")
        else scaling.get("effective_workers", scaling.get("recommended_workers", 1))
    )
    return {
        "ok": True,
        "base_url": target_url,
        "policy": policy,
        "warning": " ".join(warnings),
        "warnings": warnings,
        "endpoint_policies": dict(new_oc.get("endpoint_policies") or {}),
        "provider_info": get_provider_summary(cfg),
        "pool_scaling": scaling,
        "allowed_workers": allowed_workers,
        "live_endpoints": live_endpoints,
        "model_outages": build_proxy_model_outages_snapshot(cfg, live_client=live_client),
    }, 200


def set_proxy_pro_judge_backfill(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    live_client_fn: Callable = get_live_client_if_any,
) -> tuple[dict, int]:
    """Bật/tắt nóng tùy chọn cho phép các tài khoản Pro chấm bù G-Eval sau khi chạy xong hết bài chính (`BUG-141`).

    Lưu bền vững vào `config.local.yaml` (`openai_compat.allow_pro_judge_backfill`) và đồng bộ ngay
    vào `BatchManager` kể cả khi đang chạy AI hoặc đang chấm bù G-Eval.
    """
    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400
    if "enabled" in payload:
        enabled = bool(payload.get("enabled"))
    elif "allow_pro_judge_backfill" in payload:
        enabled = bool(payload.get("allow_pro_judge_backfill"))
    else:
        return {"ok": False, "error": "Thiếu tham số boolean 'enabled' (hoặc 'allow_pro_judge_backfill')."}, 400

    _cfg_mod.save_local_config_override(
        cfg.root,
        {"openai_compat": {"allow_pro_judge_backfill": enabled}},
    )
    cfg.reload()
    if batch_mgr is not None and hasattr(batch_mgr, "notify_proxy_locks_changed"):
        batch_mgr.notify_proxy_locks_changed()

    live_client = live_client_fn(cfg) if _cfg_mod.get_llm_provider(cfg) == "openai_compat" else None
    return {
        "ok": True,
        "allow_pro_judge_backfill": enabled,
        "provider_info": get_provider_summary(cfg),
        "live_endpoints": build_proxy_endpoints_snapshot(cfg, live_client=live_client),
        "model_outages": build_proxy_model_outages_snapshot(cfg, live_client=live_client),
    }, 200
