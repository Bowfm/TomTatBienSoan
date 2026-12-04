"""Kiểm tra kết nối, sức khỏe và danh sách model trên các endpoint OpenAI-compatible (Proxy Web)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
from urllib.parse import urlparse

import requests

from ...config import get_openai_compat_config
from .json_repair import (
    _PRO_CATEGORY_ALIASES,
    _extract_error_message,
    _is_session_expired_error,
)



def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def _proxy_label(base_url: str) -> str:
    try:
        parsed = urlparse(base_url)
        host = parsed.netloc or parsed.path or base_url
    except Exception:
        host = base_url
    return f"Proxy ({host})"


def _proxy_short_tag(base_url: str, index: int) -> str:
    try:
        parsed = urlparse(base_url)
        port_or_host = f":{parsed.port}" if parsed.port else (parsed.netloc or parsed.path or base_url)
    except Exception:
        port_or_host = base_url
    return f"TK#{index} {port_or_host}"


def _probe_single_openai_endpoint(
    base_url: str,
    *,
    api_key: str,
    configured_model: str,
    hidden_set: set[str],
    timeout_s: float = 5.0,
) -> dict:
    """Kiểm tra kết nối thực tế tới 1 endpoint OpenAI-compatible bằng `GET {base_url}/models`."""
    label = _proxy_label(base_url)
    url = f"{base_url}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.monotonic()
    sess = requests.Session()
    if _is_local_url(base_url):
        sess.trust_env = False
    try:
        resp = sess.get(url, headers=headers, timeout=(min(3.0, timeout_s), timeout_s))
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if resp.status_code == 200:
            payload = resp.json() if resp.content else {}
            raw_list = payload.get("data") if isinstance(payload, dict) else []
            models: list[str] = []
            filtered_out: list[str] = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict) and item.get("id"):
                        mid = str(item["id"]).strip()
                        if not mid:
                            continue
                        if mid.lower() in hidden_set:
                            if mid not in filtered_out:
                                filtered_out.append(mid)
                            continue
                        if mid not in models:
                            models.append(mid)
            if not models:
                return {
                    "ok": False,
                    "reachable": True,
                    "base_url": base_url,
                    "label": label,
                    "configured_model": configured_model,
                    "remote_models": [],
                    "hidden_models": filtered_out,
                    "status_code": 200,
                    "latency_ms": latency_ms,
                    "error": (
                        "Proxy đang chạy nhưng danh sách model trống — nhiều khả năng Cookie Gemini Web "
                        "chưa hợp lệ hoặc đã hết hạn."
                    ),
                }
            model_matched = (
                configured_model in models
                or configured_model.lower() in {m.lower() for m in models}
                or (
                    configured_model.lower() in _PRO_CATEGORY_ALIASES
                    and any("pro" in m.lower() or "neon" in m.lower() for m in models)
                )
            )
            tool40_rejected = (
                str((getattr(resp, "headers", None) or {}).get("X-Gemini-Tool40-Rejected") or "").strip() == "1"
            )
            return {
                "ok": True,
                "reachable": True,
                "base_url": base_url,
                "label": label,
                "configured_model": configured_model,
                "model_matched": model_matched,
                "remote_models": models,
                "hidden_models": filtered_out,
                "tool40_rejected": tool40_rejected,
                "status_code": 200,
                "latency_ms": latency_ms,
                "error": "",
            }

        err_msg = _extract_error_message(resp)
        if _is_session_expired_error(resp.status_code, err_msg):
            err_msg = f"Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi ({err_msg})."
        return {
            "ok": False,
            "reachable": True,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}: {err_msg}",
        }
    except requests.ConnectionError:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": (
                f"Không kết nối được tới máy chủ OpenAI-compatible tại {base_url}. "
                "Hãy kiểm tra dịch vụ gemini-web-to-api đã được khởi động chưa."
            ),
        }
    except requests.Timeout:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": f"Quá thời gian chờ ({timeout_s}s) khi kiểm tra {url}.",
        }
    except Exception as exc:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": str(exc),
        }
    finally:
        try:
            sess.close()
        except Exception:
            pass


def probe_openai_compat(cfg: dict, timeout_s: float = 5.0) -> dict:
    """Kiểm tra kết nối thực tế tới một hoặc nhiều máy chủ OpenAI-compatible bằng `GET {base_url}/models`.

    Các tài khoản đang bị khóa tạm thủ công (`proxy_locked_accounts.json`) sẽ được bỏ qua hoàn toàn
    (không gửi HTTP request thăm dò và không tính là lỗi kết nối).
    """
    from .locks import build_proxy_lock_reason, format_remaining_vi, format_unlock_at_vi, get_proxy_lock_summary

    oc = get_openai_compat_config(cfg)
    urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    api_key = oc["api_key"]
    configured_model = oc["model"]
    hidden_set = {m.lower() for m in (oc.get("hidden_models") or []) if m}

    if not urls:
        return {
            "ok": False,
            "all_ok": False,
            "all_locked": False,
            "reachable": False,
            "base_url": "",
            "base_urls": [],
            "configured_model": configured_model,
            "model_matched": False,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": 0,
            "error": "Chưa cấu hình openai_compat.base_url.",
            "partial_warning": "",
            "endpoints": [],
            "healthy_endpoints": 0,
            "active_endpoints": 0,
            "locked_endpoints": 0,
            "total_endpoints": 0,
            "earliest_unlock": None,
        }

    now_wall = time.time()
    lock_summary = get_proxy_lock_summary(cfg, urls=urls, now=now_wall)
    locks_by_url = lock_summary["locks_by_url"]
    unlocked_urls = lock_summary["unlocked_urls"]

    def _make_locked_entry(u: str) -> dict:
        meta = locks_by_url.get(u) or {}
        ue = meta.get("unlock_at_epoch")
        rem_s = round(max(0.0, float(ue) - now_wall), 1) if ue is not None else None
        return {
            "ok": False,
            "skipped": True,
            "manual_locked": True,
            "reachable": None,
            "base_url": u,
            "label": _proxy_label(u),
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": 0,
            "error": "",
            "locked_at": str(meta.get("locked_at") or ""),
            "unlock_at": str(meta.get("unlock_at") or ""),
            "unlock_at_epoch": ue,
            "unlock_at_vi": format_unlock_at_vi(ue, now=now_wall),
            "unlock_remaining_s": rem_s,
            "lock_note": str(meta.get("note") or ""),
            "disabled_reason": build_proxy_lock_reason(meta, now=now_wall),
        }

    if not unlocked_urls:
        locked_entries = [_make_locked_entry(u) for u in urls]
        earliest = lock_summary["earliest_unlock"]
        if earliest is not None:
            err_msg = (
                f"Tất cả {len(urls)} tài khoản Proxy đang bị khóa tạm — "
                f"{earliest['short_label']} sẽ tự mở lúc {earliest['unlock_at_vi']} "
                f"(còn {format_remaining_vi(earliest['remaining_s'])})."
            )
        else:
            err_msg = f"Tất cả {len(urls)} tài khoản Proxy đang bị khóa tạm (chưa hẹn giờ mở)."
        return {
            "ok": False,
            "all_ok": False,
            "all_locked": True,
            "reachable": False,
            "base_url": urls[0],
            "base_urls": list(urls),
            "configured_model": configured_model,
            "model_matched": False,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": 0,
            "error": err_msg,
            "partial_warning": "",
            "endpoints": locked_entries,
            "healthy_endpoints": 0,
            "active_endpoints": 0,
            "locked_endpoints": len(urls),
            "total_endpoints": len(urls),
            "earliest_unlock": earliest,
        }

    probed_by_url: dict[str, dict] = {}
    if len(unlocked_urls) == 1:
        u0 = unlocked_urls[0]
        single = _probe_single_openai_endpoint(
            u0,
            api_key=api_key,
            configured_model=configured_model,
            hidden_set=hidden_set,
            timeout_s=timeout_s,
        )
        single["manual_locked"] = False
        single["skipped"] = False
        probed_by_url[u0] = single
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(unlocked_urls))) as ex:
            futs = [
                (
                    u,
                    ex.submit(
                        _probe_single_openai_endpoint,
                        u,
                        api_key=api_key,
                        configured_model=configured_model,
                        hidden_set=hidden_set,
                        timeout_s=timeout_s,
                    ),
                )
                for u in unlocked_urls
            ]
            for u, f in futs:
                item = f.result()
                item["manual_locked"] = False
                item["skipped"] = False
                probed_by_url[u] = item

    endpoints: list[dict] = [
        _make_locked_entry(u) if u in locks_by_url else probed_by_url[u]
        for u in urls
    ]
    active_eps = [ep for ep in endpoints if not ep.get("manual_locked")]
    healthy = [ep for ep in active_eps if ep.get("ok")]
    failed = [ep for ep in active_eps if not ep.get("ok")]
    all_models: list[str] = []
    hidden_out: list[str] = []
    for ep in healthy:
        for m in ep.get("remote_models") or []:
            if m not in all_models:
                all_models.append(m)
    for ep in active_eps:
        for hm in ep.get("hidden_models") or []:
            if hm not in hidden_out:
                hidden_out.append(hm)

    model_matched = bool(healthy) and all(bool(ep.get("model_matched")) for ep in healthy)
    latency_ms = max((int(ep.get("latency_ms") or 0) for ep in (healthy or active_eps)), default=0)
    err_str = ""
    partial_warn = ""
    locked_cnt = len(urls) - len(active_eps)
    if not healthy:
        err_str = " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
    elif failed:
        lock_note = f" ({locked_cnt} đang khóa)" if locked_cnt > 0 else ""
        partial_warn = (
            f"{len(failed)}/{len(active_eps)} tài khoản Proxy lỗi{lock_note}: "
            + " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
        )

    return {
        "ok": bool(healthy),
        "all_ok": len(healthy) == len(active_eps),
        "all_locked": False,
        "reachable": any(bool(ep.get("reachable")) for ep in active_eps),
        "base_url": urls[0],
        "base_urls": list(urls),
        "configured_model": configured_model,
        "model_matched": model_matched,
        "remote_models": all_models,
        "hidden_models": hidden_out,
        "status_code": 200 if healthy else (active_eps[0].get("status_code") if active_eps else None),
        "latency_ms": latency_ms,
        "error": err_str,
        "partial_warning": partial_warn,
        "endpoints": endpoints,
        "healthy_endpoints": len(healthy),
        "active_endpoints": len(active_eps),
        "locked_endpoints": len(urls) - len(active_eps),
        "total_endpoints": len(urls),
        "earliest_unlock": lock_summary["earliest_unlock"],
    }
