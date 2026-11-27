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
            return {
                "ok": True,
                "reachable": True,
                "base_url": base_url,
                "label": label,
                "configured_model": configured_model,
                "model_matched": model_matched,
                "remote_models": models,
                "hidden_models": filtered_out,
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
    """Kiểm tra kết nối thực tế tới một hoặc nhiều máy chủ OpenAI-compatible bằng `GET {base_url}/models`."""
    oc = get_openai_compat_config(cfg)
    urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    api_key = oc["api_key"]
    configured_model = oc["model"]
    hidden_set = {m.lower() for m in (oc.get("hidden_models") or []) if m}

    if not urls:
        return {
            "ok": False,
            "all_ok": False,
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
            "total_endpoints": 0,
        }

    if len(urls) == 1:
        single = _probe_single_openai_endpoint(
            urls[0],
            api_key=api_key,
            configured_model=configured_model,
            hidden_set=hidden_set,
            timeout_s=timeout_s,
        )
        single["base_urls"] = list(urls)
        single["all_ok"] = bool(single["ok"])
        single["partial_warning"] = ""
        single["endpoints"] = [dict(single)]
        single["healthy_endpoints"] = 1 if single["ok"] else 0
        single["total_endpoints"] = 1
        return single

    with ThreadPoolExecutor(max_workers=min(8, len(urls))) as ex:
        futs = [
            ex.submit(
                _probe_single_openai_endpoint,
                u,
                api_key=api_key,
                configured_model=configured_model,
                hidden_set=hidden_set,
                timeout_s=timeout_s,
            )
            for u in urls
        ]
        endpoints = [f.result() for f in futs]

    healthy = [ep for ep in endpoints if ep.get("ok")]
    failed = [ep for ep in endpoints if not ep.get("ok")]
    all_models: list[str] = []
    hidden_out: list[str] = []
    for ep in healthy:
        for m in ep.get("remote_models") or []:
            if m not in all_models:
                all_models.append(m)
    for ep in endpoints:
        for hm in ep.get("hidden_models") or []:
            if hm not in hidden_out:
                hidden_out.append(hm)

    model_matched = bool(healthy) and all(bool(ep.get("model_matched")) for ep in healthy)
    latency_ms = max((int(ep.get("latency_ms") or 0) for ep in (healthy or endpoints)), default=0)
    err_str = ""
    partial_warn = ""
    if not healthy:
        err_str = " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
    elif failed:
        partial_warn = (
            f"{len(failed)}/{len(endpoints)} tài khoản Proxy lỗi: "
            + " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
        )

    return {
        "ok": bool(healthy),
        "all_ok": len(healthy) == len(endpoints),
        "reachable": any(bool(ep.get("reachable")) for ep in endpoints),
        "base_url": urls[0],
        "base_urls": list(urls),
        "configured_model": configured_model,
        "model_matched": model_matched,
        "remote_models": all_models,
        "hidden_models": hidden_out,
        "status_code": 200 if healthy else (endpoints[0].get("status_code") if endpoints else None),
        "latency_ms": latency_ms,
        "error": err_str,
        "partial_warning": partial_warn,
        "endpoints": endpoints,
        "healthy_endpoints": len(healthy),
        "total_endpoints": len(endpoints),
    }
