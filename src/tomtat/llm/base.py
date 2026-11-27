"""Lớp cơ sở, kiểu dữ liệu và tiện ích dùng chung cho tất cả LLM client."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _pacific_dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
    """Tính mốc chuyển đổi giờ mùa hè US/Pacific (PST <-> PDT) theo chuẩn UTC."""
    import calendar

    w_mar = calendar.weekday(year, 3, 1)
    dst_start = datetime(year, 3, 1 + (6 - w_mar) % 7 + 7, 10, 0, tzinfo=timezone.utc)
    w_nov = calendar.weekday(year, 11, 1)
    dst_end = datetime(year, 11, 1 + (6 - w_nov) % 7, 9, 0, tzinfo=timezone.utc)
    return dst_start, dst_end


def _get_quota_cycle_date() -> str:
    """Trả về ngày theo chu kỳ reset hạn mức của Google Gemini (00:00 Pacific Time, tức 15h VN mùa đông / 14h VN mùa hè)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:
        pass
    # Tự tính chuẩn theo múi giờ US/Pacific (PST UTC-8 / PDT UTC-7) không phụ thuộc thư viện ngoài
    now_utc = datetime.now(timezone.utc)
    dst_start, dst_end = _pacific_dst_bounds_utc(now_utc.year)
    offset_hours = -7 if dst_start <= now_utc < dst_end else -8
    pt_time = now_utc + timedelta(hours=offset_hours)
    return pt_time.strftime("%Y-%m-%d")


TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
_RPM_WINDOW_S = 60.0        # cửa sổ trượt đếm RPM (giây)
_COOLDOWN_S = 30             # thời gian cooldown sau khi key bị 429 (giây)
_QUOTA_FILE_LOCK = threading.Lock()

DEFAULT_RPD_LIMITS: dict[str, int] = {
    "gemini-4-hydrogen": 20,
    "gemini-3.8-flash": 20,
    "gemini-3.6-flash": 20,
    "gemini-3.5-flash-lite": 500,
    "gemini-3.1-flash-lite": 500,
}

DEFAULT_RPM_LIMITS: dict[str, int] = {
    "gemini-4-hydrogen": 5,
    "gemini-3.8-flash": 5,
    "gemini-3.6-flash": 5,
    "gemini-3.5-flash-lite": 15,
    "gemini-3.1-flash-lite": 15,
}

DEFAULT_MIN_INTERVAL_S: dict[str, float] = {
    "gemini-4-hydrogen": 13.0,
    "gemini-3.8-flash": 13.0,
    "gemini-3.6-flash": 13.0,
    "gemini-3.5-flash-lite": 4.5,
    "gemini-3.1-flash-lite": 4.5,
}

DEFAULT_TIMEOUT_S: dict[str, float] = {
    "gemini-4-hydrogen": 600.0,
    "gemini-4-argon": 600.0,
    "gemini-3.8-flash": 420.0,
    "gemini-3.6-flash": 360.0,
    "gemini-3.5-flash-lite": 180.0,
    "gemini-3.1-flash-lite": 180.0,
}


def get_model_rpd_per_key(model: str, cfg: dict | None = None) -> int:
    """Trả về hạn mức RPD (requests/ngày) trên mỗi API key của một model."""
    if cfg:
        custom = (cfg.get("gemini") or {}).get("rpd_limits") or {}
        if model in custom:
            try:
                return max(1, int(custom[model]))
            except (TypeError, ValueError):
                pass
    if model in DEFAULT_RPD_LIMITS:
        return DEFAULT_RPD_LIMITS[model]
    return 500 if "lite" in (model or "").lower() else 20


def get_model_rpm_per_key(model: str, cfg: dict | None = None) -> int:
    """Trả về hạn mức RPM (requests/phút) trên mỗi API key của một model."""
    if cfg:
        custom = (cfg.get("gemini") or {}).get("rpm_limits") or {}
        if model in custom:
            try:
                return max(1, int(custom[model]))
            except (TypeError, ValueError):
                pass
    if model in DEFAULT_RPM_LIMITS:
        return DEFAULT_RPM_LIMITS[model]
    return 15 if "lite" in (model or "").lower() else 5


def get_model_min_interval_s(model: str, cfg: dict | None = None) -> float:
    """Trả về khoảng cách tối thiểu (giây) giữa 2 lần gọi API trên cùng 1 key đối với một model."""
    if cfg:
        custom = (cfg.get("gemini") or {}).get("min_interval_s")
        if isinstance(custom, (int, float)) and not isinstance(custom, bool):
            return max(0.0, float(custom))
        if isinstance(custom, dict) and model in custom:
            try:
                return max(0.0, float(custom[model]))
            except (TypeError, ValueError):
                pass
    if model in DEFAULT_MIN_INTERVAL_S:
        return DEFAULT_MIN_INTERVAL_S[model]
    rpm = get_model_rpm_per_key(model, cfg)
    return round((60.0 / rpm) + 1.0, 2) if rpm <= 5 else round((60.0 / rpm) + 0.5, 2)


def _parse_timeout_value(val) -> tuple[bool, float | None]:
    """Chuẩn hóa giá trị timeout từ config: (được_cấu_hình, số_giây_hoặc_None_nếu_không_giới_hạn)."""
    if val is None or val is False:
        return True, None
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("", "none", "null", "off", "unlimited", "inf", "no"):
            return True, None
        try:
            num = float(s)
        except ValueError:
            return False, None
        return True, (num if num > 0 else None)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        num = float(val)
        return True, (num if num > 0 else None)
    return False, None


def get_model_timeout_s(model: str, cfg: dict | None = None) -> float | None:
    """Trả về timeout (giây) cho một model, hoặc None nếu tắt client-side read timeout (chờ tới khi model chạy xong).

    Ưu tiên: timeout_s_by_model[model] -> timeout_s[model] -> timeout_s (nếu được cấu hình) -> None (không giới hạn).
    """
    g = (cfg.get("gemini") or {}) if cfg else {}
    by_model = g.get("timeout_s_by_model") or {}
    if isinstance(by_model, dict) and model in by_model:
        found, parsed = _parse_timeout_value(by_model[model])
        if found:
            return max(1.0, parsed) if parsed is not None else None
    if "timeout_s" in g:
        raw_timeout = g.get("timeout_s")
        if isinstance(raw_timeout, dict):
            if model in raw_timeout:
                found, parsed = _parse_timeout_value(raw_timeout[model])
                if found:
                    return max(1.0, parsed) if parsed is not None else None
        else:
            found, parsed = _parse_timeout_value(raw_timeout)
            if found:
                return max(1.0, parsed) if parsed is not None else None
    return None


def _error_consumes_rpd(err_str: str, status_code: int | None = None) -> bool:
    """Kiểm tra xem một lượt gọi API bị lỗi có bị Google tính là 1 RPD hay không.

    Trên Google Gemini API, các lỗi 503 (high demand / service unavailable), 500, 502, 504,
    Timeout (APITimeoutError), hoặc lỗi parse JSON sau khi nhận phản hồi có thể đã đi qua
    cổng kiểm soát nên được tính vào tổng ước tính RPD. Chỉ các lỗi bị chặn trước khi xử lý
    (429 RateLimit, 401/403 Auth, 404 NotFound, 400 BadRequest, 402 Billing, hoặc lỗi kết nối mạng cục bộ)
    là không tính thêm RPD.
    """
    if not err_str and status_code is None:
        return True
    if status_code is not None:
        if status_code in (500, 502, 503, 504, 408):
            return True
        if status_code in (400, 401, 402, 403, 404, 429):
            return False
    low = (err_str or "").lower()
    if any(k in low for k in (
        "429", "too_many_requests", "exceeded a quota", "quota exceeded",
        "resource has been exhausted", "unauthenticated", "not valid",
        "permission_denied", "not_found", "401", "403", "404",
        "bad_request", "invalid_argument", "payment_required", "400", "402",
        "account_state_invalid", "consumer_suspended", "api_key_invalid",
        "deleted or disabled", "has been suspended", "service_disabled", "key expired",
    )):
        return False
    if _is_connection_error(None, low):
        return False
    if any(k in low for k in (
        "503", "500", "502", "504", "high demand", "service_unavailable",
        "internalservererror", "overloaded", "timeout", "timed out", "json",
    )):
        return True
    return True


def _get_quota_cycle_start_utc(cycle_date: str) -> datetime:
    """Tính thời điểm 00:00 Pacific Time của `cycle_date` dưới dạng UTC aware datetime."""
    try:
        from zoneinfo import ZoneInfo

        pt_tz = ZoneInfo("America/Los_Angeles")
        dt_pt = datetime.strptime(cycle_date, "%Y-%m-%d").replace(tzinfo=pt_tz)
        return dt_pt.astimezone(timezone.utc)
    except Exception:
        dt_naive = datetime.strptime(cycle_date, "%Y-%m-%d")
        dst_start, dst_end = _pacific_dst_bounds_utc(dt_naive.year)
        approx_utc = dt_naive.replace(tzinfo=timezone.utc) + timedelta(hours=8)
        offset_hours = -7 if dst_start <= approx_utc < dst_end else -8
        pt_tz = timezone(timedelta(hours=offset_hours))
        return dt_naive.replace(tzinfo=pt_tz).astimezone(timezone.utc)


def _get_quota_cycle_start_local_prefix(cycle_date: str) -> str:
    """Tính tiền tố tên file log 'YYYYMMDD-HHMMSS' theo giờ máy cục bộ tại thời điểm bắt đầu chu kỳ quota (00:00 Pacific Time)."""
    try:
        dt_local = _get_quota_cycle_start_utc(cycle_date).astimezone()
        return dt_local.strftime("%Y%m%d-%H%M%S")
    except Exception:
        return f"{cycle_date.replace('-', '')}-150000"


def _get_next_quota_reset_local_str(cycle_date: str) -> str:
    """Trả về thời điểm reset chu kỳ tiếp theo theo giờ máy cục bộ (dạng 'YYYY-MM-DD HH:MM')."""
    try:
        next_day = (datetime.strptime(cycle_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        dt_local = _get_quota_cycle_start_utc(next_day).astimezone()
        return dt_local.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "15:00 giờ VN"


def _safe_key_id(key: str) -> str:
    """Mã định danh an toàn (hash ngắn) cho API key dùng trong API/UI, tuyệt đối không lộ key thật."""
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:12]


def _format_key_label(index: int, key: str) -> str:
    """Nhãn hiển thị an toàn của API key: Key #<idx> (...xxxx)."""
    tail = key[-4:] if key and len(key) > 6 else "***"
    return f"Key #{index} (...{tail})"


_KEY_LABEL_RE = re.compile(r"Key\s*#(\d+)\s*\(\.\.\.([^)]+)\)")


def _match_log_key_label(key_label: str, api_keys: list[str]) -> str | None:
    """Ánh xạ `key_label` từ log về đúng API key hiện hành trong `api_keys` (ưu tiên khớp 4 ký tự cuối)."""
    if not key_label or not api_keys:
        return None
    idx_hint: int | None = None
    tail = ""
    m = _KEY_LABEL_RE.search(key_label)
    if m:
        try:
            idx_hint = int(m.group(1))
        except ValueError:
            idx_hint = None
        tail = m.group(2).strip()
    elif "(..." in key_label and key_label.endswith(")"):
        tail = key_label.rsplit("(...", 1)[-1][:-1].strip()

    if tail and tail != "***":
        matches = [k for k in api_keys if len(k) > 6 and k[-4:] == tail]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            if idx_hint is not None and 1 <= idx_hint <= len(api_keys) and api_keys[idx_hint - 1] in matches:
                return api_keys[idx_hint - 1]
            return matches[0]
        return None

    if tail == "***" and idx_hint is not None and 1 <= idx_hint <= len(api_keys):
        cand = api_keys[idx_hint - 1]
        if len(cand) <= 6:
            return cand
    return None


def _get_configured_models_chain(cfg: dict) -> list[str]:
    """Lấy toàn bộ danh sách model đã cấu hình (chuỗi chính + fallback + model riêng theo bước)."""
    g = cfg.get("gemini") or {}
    primary = g.get("model") or "gemini-4-hydrogen"
    fallbacks = g.get("fallback_models") or []
    models_chain = [primary] + [m for m in fallbacks if m and m != primary]
    for m_step in (g.get("model_by_step") or {}).values():
        if isinstance(m_step, str) and m_step.strip() and m_step.strip() not in models_chain:
            models_chain.append(m_step.strip())
    for fb_list in (g.get("fallback_models_by_step") or {}).values():
        if isinstance(fb_list, (list, tuple)):
            for m_fb in fb_list:
                if isinstance(m_fb, str) and m_fb.strip() and m_fb.strip() not in models_chain:
                    models_chain.append(m_fb.strip())
    return models_chain


def _get_openai_compat_models_chain(cfg: dict) -> list[str]:
    """Lấy toàn bộ danh sách model đã cấu hình trong mục `openai_compat`."""
    from ..config import get_openai_compat_config

    oc = get_openai_compat_config(cfg)
    primary = oc.get("model") or "gemini-pro"
    fallbacks = oc.get("fallback_models") or []
    models_chain = [primary] + [m for m in fallbacks if m and m != primary]
    for m_step in (oc.get("model_by_step") or {}).values():
        if isinstance(m_step, str) and m_step.strip() and m_step.strip() not in models_chain:
            models_chain.append(m_step.strip())
    for fb_list in (oc.get("fallback_models_by_step") or {}).values():
        if isinstance(fb_list, (list, tuple)):
            for m_fb in fb_list:
                if isinstance(m_fb, str) and m_fb.strip() and m_fb.strip() not in models_chain:
                    models_chain.append(m_fb.strip())
    return models_chain


def get_configured_models(cfg: dict) -> list[str]:
    """API public trả về danh sách các model hợp lệ đã cấu hình theo nhà cung cấp LLM hiện hành."""
    from ..config import get_llm_provider

    if get_llm_provider(cfg) == "openai_compat":
        return _get_openai_compat_models_chain(cfg)
    return _get_configured_models_chain(cfg)


def get_provider_summary(cfg: dict) -> dict:
    """Trả về thông tin tóm tắt của nhà cung cấp LLM hiện hành cho Web UI, API và CLI."""
    from ..config import get_llm_provider, get_openai_compat_config

    provider = get_llm_provider(cfg)
    if provider == "openai_compat":
        oc = get_openai_compat_config(cfg)
        return {
            "provider": "openai_compat",
            "primary_model": oc["model"],
            "fallback_models": list(oc["fallback_models"]),
            "configured_models": _get_openai_compat_models_chain(cfg),
            "base_url": oc["base_url"],
            "base_urls": list(oc.get("base_urls") or []),
            "endpoint_count": len(oc.get("base_urls") or []),
            "has_api_key": bool(oc["api_key"]),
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
        }
    g = (cfg.get("gemini") or {}) if isinstance(cfg, dict) else {}
    return {
        "provider": "gemini",
        "primary_model": g.get("model", ""),
        "fallback_models": list(g.get("fallback_models") or []),
        "configured_models": _get_configured_models_chain(cfg),
        "base_url": "",
        "has_api_key": True,
        "strict_model": False,
        "require_reasoning": False,
    }


def _classify_log_rpd_entry(d: dict) -> dict | None:
    """Phân loại một bản ghi log gọi API để thống kê RPD thành công vs lỗi 503/Timeout/429."""
    if str(d.get("provider") or "").strip().lower() == "openai_compat":
        return None
    model = d.get("model")
    if not model:
        return None
    phase = d.get("phase") or ""
    in_prog = bool(d.get("in_progress", False))
    act = str(d.get("action") or "")
    st = str(d.get("status") or "")
    err = str(d.get("error") or "")
    err_low = err.lower()
    key_label = str(d.get("key_label") or "")
    started_at = str(d.get("started_at") or "")
    try:
        api_hops = max(1, int(d.get("api_hops") or 1))
    except (TypeError, ValueError):
        api_hops = 1
    try:
        completed_hops = max(0, int(d.get("completed_hops") or 0))
    except (TypeError, ValueError):
        completed_hops = 0

    if in_prog:
        if phase == "calling_api":
            return {
                "in_progress": True,
                "model": str(model),
                "key_label": key_label,
                "bucket": "in_progress",
                "is_qps_429": False,
                "is_regional_rpm_429": False,
                "is_zero_quota_regional": False,
                "is_bg_429": False,
                "is_quota_429": False,
                "api_hops": api_hops,
                "completed_hops": completed_hops,
                "action": act,
                "error": "",
                "started_at": started_at,
            }
        return None

    is_qps_429 = False
    is_regional_rpm_429 = False
    is_zero_quota_regional = False
    is_bg_429 = False
    is_quota_429 = False
    if st == "skipped" or act in ("cancelled_while_waiting", "requeue_after_wait"):
        bucket = "no_rpd"
    elif act == "cancelled_in_flight" or st == "cancelled":
        bucket = "cancelled"
    elif not err:
        bucket = "ok"
    elif not _error_consumes_rpd(err):
        bucket = "no_rpd"
        if _is_payload_qps_429(err_low) or act == "backoff_payload_qps":
            is_qps_429 = True
        elif _is_regional_rpm_429(err_low) or act == "cooldown_regional_rpm":
            is_regional_rpm_429 = True
            is_zero_quota_regional = _is_zero_quota_limit_token(err_low) or (
                str(d.get("rate_limit_kind") or "") == "zero_quota_regional"
            )
            if act == "mark_exhausted_rpd" and is_zero_quota_regional:
                is_quota_429 = True
        elif _is_transient_processing_429(err_low) or act in ("next_key_bg_overload", "cooldown_bg_overload"):
            is_bg_429 = True
            if act == "mark_exhausted_rpd":
                is_quota_429 = True
        elif (
            "429" in err_low
            or "resource_exhausted" in err_low
            or "resource has been exhausted" in err_low
            or "exceeded a quota" in err_low
            or "quota exceeded" in err_low
            or "too_many_requests" in err_low
            or act in ("mark_exhausted_rpd", "cooldown_rpm", "cooldown_429_strike", "cooldown_project_quota")
        ):
            is_quota_429 = True
    elif any(tok in err_low for tok in ("json", "max_output_tokens", "phản hồi rỗng")):
        bucket = "ok"
    elif _is_timeout_error(None, err_low):
        bucket = "timeout"
    else:
        bucket = "503"

    return {
        "in_progress": False,
        "model": str(model),
        "key_label": key_label,
        "bucket": bucket,
        "is_qps_429": is_qps_429,
        "is_regional_rpm_429": is_regional_rpm_429,
        "is_zero_quota_regional": is_zero_quota_regional,
        "is_bg_429": is_bg_429,
        "is_quota_429": is_quota_429,
        "api_hops": api_hops,
        "completed_hops": completed_hops,
        "action": act,
        "error": err[:280] if err else "",
        "started_at": started_at,
    }


_LOG_RPD_CACHE_LOCK = threading.Lock()
_LOG_RPD_CACHE: dict = {
    "cycle_date": "",
    "work_dir": "",
    "done_files": {},   # key_path -> (mtime_ns, classified dict)
    "raw_records": {},  # key_path -> (mtime_ns, size, raw summary dict)
    "version": 0,
    "sorted_records": [],
    "reconciled_details": None,
    "heal_index_cache": {},  # (version, keys_tuple, include_tr) -> (last_exh_k, last_exh_t, strike_k, strike_t)
}


def _get_cached_cycle_log_records(work_path: Path, cycle_date: str) -> list[dict]:
    """Quét nhanh thư mục work/*/logs/*.json của chu kỳ hiện tại với os.scandir và bộ nhớ đệm tăng dần.

    - Dùng chung cho cả `_reconcile_rpd_details_from_logs`, `_heal_regional_rpm_exhausted_items`
      và `_heal_qps_exhausted_items` để tránh đọc/parse lại hàng nghìn file log JSON trên mỗi request.
    """
    import os

    work_dir_str = str(work_path.resolve()) if work_path.exists() else str(work_path)
    start_prefix = _get_quota_cycle_start_local_prefix(cycle_date)

    with _LOG_RPD_CACHE_LOCK:
        if (
            _LOG_RPD_CACHE.get("cycle_date") != cycle_date
            or _LOG_RPD_CACHE.get("work_dir") != work_dir_str
        ):
            _LOG_RPD_CACHE["cycle_date"] = cycle_date
            _LOG_RPD_CACHE["work_dir"] = work_dir_str
            _LOG_RPD_CACHE["done_files"] = {}
            _LOG_RPD_CACHE["raw_records"] = {}
            _LOG_RPD_CACHE["version"] = int(_LOG_RPD_CACHE.get("version") or 0) + 1
            _LOG_RPD_CACHE["sorted_records"] = []
            _LOG_RPD_CACHE["reconciled_details"] = None
            _LOG_RPD_CACHE["heal_index_cache"] = {}

        done_files: dict[str, tuple[int, dict]] = _LOG_RPD_CACHE.setdefault("done_files", {})
        raw_records: dict[str, tuple[int, int, dict]] = _LOG_RPD_CACHE.setdefault("raw_records", {})
        existing_keys: set[str] = set()
        in_progress_records: list[dict] = []
        changed_any = False

        if work_path.exists():
            try:
                work_entries = list(os.scandir(work_path))
            except OSError:
                work_entries = []

            for d_ent in work_entries:
                try:
                    if not d_ent.is_dir():
                        continue
                except OSError:
                    continue
                logs_dir_path = os.path.join(d_ent.path, "logs")
                if not os.path.isdir(logs_dir_path):
                    continue
                stem_name = d_ent.name
                try:
                    log_entries = list(os.scandir(logs_dir_path))
                except OSError:
                    continue

                for f_ent in log_entries:
                    fname = f_ent.name
                    if (
                        fname < start_prefix
                        or not fname.endswith(".json")
                        or fname.startswith(".")
                        or fname.endswith(".tmp")
                    ):
                        continue
                    try:
                        st_info = f_ent.stat()
                        mtime_ns = st_info.st_mtime_ns
                        fsize = st_info.st_size
                    except OSError:
                        continue
                    key_path = f"{stem_name}/{fname}"
                    existing_keys.add(key_path)

                    cached_raw = raw_records.get(key_path)
                    if cached_raw is not None and cached_raw[0] == mtime_ns and cached_raw[1] == fsize:
                        rec = cached_raw[2]
                        if rec.get("classified") is not None and not rec.get("in_progress"):
                            if key_path not in done_files:
                                done_files[key_path] = (mtime_ns, rec["classified"])
                        continue

                    try:
                        with open(f_ent.path, encoding="utf-8") as fp:
                            d = json.load(fp)
                    except Exception:
                        continue
                    if not isinstance(d, dict):
                        continue

                    changed_any = True
                    classified = _classify_log_rpd_entry(d)
                    in_prog = bool(d.get("in_progress", False))
                    err_str = str(d.get("error") or "")
                    err_low = err_str.lower()
                    lbl = str(d.get("key_label") or "")
                    if "(..." in lbl and lbl.endswith(")"):
                        tail = lbl.rsplit("(...", 1)[-1][:-1].strip()
                    else:
                        tail = lbl.strip()
                    rec = {
                        "_fname": fname,
                        "_key_path": key_path,
                        "model": str(d.get("model") or ""),
                        "key_label": lbl,
                        "tail": tail if (tail and tail != "***") else "",
                        "action": str(d.get("action") or ""),
                        "rate_limit_kind": str(d.get("rate_limit_kind") or ""),
                        "error": err_str,
                        "err_low": err_low,
                        "is_regional_rpm_429": _is_regional_rpm_429(err_low),
                        "is_tr_proc_429": _is_transient_processing_429(err_low),
                        "is_payload_qps_429": _is_payload_qps_429(err_low),
                        "has_429_tok": any(
                            tok in err_low
                            for tok in ("429", "resource_exhausted", "quota exceeded", "too_many_requests")
                        ),
                        "status": str(d.get("status") or ""),
                        "in_progress": in_prog,
                        "classified": classified,
                    }
                    if in_prog:
                        raw_records.pop(key_path, None)
                        done_files.pop(key_path, None)
                        in_progress_records.append(rec)
                    else:
                        raw_records[key_path] = (mtime_ns, fsize, rec)
                        if classified is not None:
                            done_files[key_path] = (mtime_ns, classified)
                        else:
                            done_files.pop(key_path, None)

        dead_done = set(done_files.keys()) - existing_keys
        if dead_done:
            changed_any = True
            for dead in dead_done:
                done_files.pop(dead, None)
        dead_raw = set(raw_records.keys()) - existing_keys
        if dead_raw:
            changed_any = True
            for dead in dead_raw:
                raw_records.pop(dead, None)

        if (
            not changed_any
            and not in_progress_records
            and isinstance(_LOG_RPD_CACHE.get("sorted_records"), list)
            and len(_LOG_RPD_CACHE["sorted_records"]) == len(raw_records)
        ):
            return _LOG_RPD_CACHE["sorted_records"]

        records_out = [item[2] for item in raw_records.values()] + in_progress_records
        records_out.sort(key=lambda r: (r["_fname"], r["_key_path"]))
        _LOG_RPD_CACHE["version"] = int(_LOG_RPD_CACHE.get("version") or 0) + 1
        _LOG_RPD_CACHE["sorted_records"] = records_out
        _LOG_RPD_CACHE["reconciled_details"] = None
        _LOG_RPD_CACHE["heal_index_cache"] = {}
        return records_out


def _reconcile_rpd_details_from_logs(
    work_path: Path,
    cycle_date: str,
    *,
    _records: list[dict] | None = None,
) -> dict:
    """Quét log chu kỳ hiện tại (có cache tăng dần) trả về thống kê theo model và theo (key_label, model)."""
    records = _records if _records is not None else _get_cached_cycle_log_records(work_path, cycle_date)
    with _LOG_RPD_CACHE_LOCK:
        if (
            records is _LOG_RPD_CACHE.get("sorted_records")
            and _LOG_RPD_CACHE.get("reconciled_details") is not None
        ):
            return _LOG_RPD_CACHE["reconciled_details"]
    all_entries = [r["classified"] for r in records if r.get("classified") is not None]

    by_model_total: dict[str, int] = {}
    by_model_ok: dict[str, int] = {}
    by_model_transient: dict[str, int] = {}
    by_model_qps: dict[str, int] = {}
    by_model_regional_rpm: dict[str, int] = {}
    by_model_bg_429: dict[str, int] = {}
    by_label_model: dict[tuple[str, str], dict] = {}

    for ent in all_entries:
        m = ent["model"]
        kl = ent["key_label"]
        b = ent["bucket"]
        hops = max(1, int(ent.get("api_hops") or 1))
        done_hops = max(0, int(ent.get("completed_hops") or 0))
        if b == "ok":
            tot_inc = hops
            ok_inc = hops
            tr_inc = 0
        elif b in ("503", "timeout", "cancelled"):
            ok_inc = done_hops
            tr_inc = 1
            tot_inc = ok_inc + tr_inc
        elif b == "in_progress":
            tot_inc = hops
            ok_inc = 0
            tr_inc = 0
        else:
            ok_inc = done_hops
            tr_inc = 0
            tot_inc = done_hops

        if tot_inc > 0:
            by_model_total[m] = by_model_total.get(m, 0) + tot_inc
        if ok_inc > 0:
            by_model_ok[m] = by_model_ok.get(m, 0) + ok_inc
        if tr_inc > 0:
            by_model_transient[m] = by_model_transient.get(m, 0) + tr_inc
        if ent["is_qps_429"]:
            by_model_qps[m] = by_model_qps.get(m, 0) + 1
        if ent.get("is_regional_rpm_429"):
            by_model_regional_rpm[m] = by_model_regional_rpm.get(m, 0) + 1
        if ent.get("is_bg_429"):
            by_model_bg_429[m] = by_model_bg_429.get(m, 0) + 1

        if kl:
            pair = (kl, m)
            st_box = by_label_model.get(pair)
            if st_box is None:
                st_box = {
                    "total": 0,
                    "ok": 0,
                    "err_503": 0,
                    "err_timeout": 0,
                    "cancelled": 0,
                    "in_progress": False,
                    "qps_429": 0,
                    "regional_rpm_429": 0,
                    "zero_regional_429": 0,
                    "bg_429": 0,
                    "quota_429": 0,
                    "last_call_at": "",
                    "last_error": "",
                    "last_action": "",
                    "last_429_error": "",
                }
                by_label_model[pair] = st_box
            if ok_inc > 0:
                st_box["ok"] += ok_inc
            if b == "503":
                st_box["err_503"] += 1
            elif b == "timeout":
                st_box["err_timeout"] += 1
            elif b == "cancelled":
                st_box["cancelled"] += 1
            elif b == "in_progress":
                st_box["in_progress"] = True
            if tot_inc > 0:
                st_box["total"] += tot_inc

            if ent["is_qps_429"]:
                st_box["qps_429"] += 1
            if ent.get("is_regional_rpm_429"):
                st_box["regional_rpm_429"] += 1
            if ent.get("is_zero_quota_regional"):
                st_box["zero_regional_429"] += 1
            if ent.get("is_bg_429"):
                st_box["bg_429"] += 1
            if ent["is_quota_429"]:
                st_box["quota_429"] += 1
                if ent["error"]:
                    st_box["last_429_error"] = ent["error"]
            if ent["started_at"] >= st_box["last_call_at"]:
                st_box["last_call_at"] = ent["started_at"]
                if ent["error"]:
                    st_box["last_error"] = ent["error"]
                elif b == "ok":
                    st_box["last_error"] = ""
                if ent["action"]:
                    st_box["last_action"] = ent["action"]

    res_details = {
        "by_model_total": by_model_total,
        "by_model_ok": by_model_ok,
        "by_model_transient": by_model_transient,
        "by_model_qps": by_model_qps,
        "by_model_regional_rpm": by_model_regional_rpm,
        "by_model_bg_429": by_model_bg_429,
        "by_label_model": by_label_model,
    }
    with _LOG_RPD_CACHE_LOCK:
        if records is _LOG_RPD_CACHE.get("sorted_records"):
            _LOG_RPD_CACHE["reconciled_details"] = res_details
    return res_details


def _reconcile_recent_rpm_from_logs(
    work_path: Path,
    api_keys: list[str],
    cycle_date: str,
    window_s: float = _RPM_WINDOW_S + 5.0,
) -> dict[tuple[str, str], list[float]]:
    """Khôi phục mốc thời gian gọi API thật trong ~65s gần nhất từ log để chặn vượt RPM sau khi restart server."""
    result: dict[tuple[str, str], list[float]] = {}
    if not work_path.exists() or not api_keys:
        return result
    now = time.time()
    cutoff = now - max(1.0, float(window_s))
    start_prefix = _get_quota_cycle_start_local_prefix(cycle_date)
    for lp in work_path.glob("*/logs/*.json"):
        if lp.name < start_prefix:
            continue
        try:
            if lp.stat().st_mtime < cutoff - 30.0:
                continue
            d = json.loads(lp.read_text(encoding="utf-8"))
        except Exception:
            continue
        act = str(d.get("action") or "")
        st = str(d.get("status") or "")
        if st == "skipped" or act in ("cancelled_while_waiting", "requeue_after_wait", "fallback_model_outage"):
            continue
        model = str(d.get("model") or "")
        kl = str(d.get("key_label") or "")
        if not model or not kl:
            continue
        matched_k = _match_log_key_label(kl, api_keys)
        if not matched_k:
            continue
        hop_epochs = d.get("hop_epochs")
        valid_ts: list[float] = []
        if isinstance(hop_epochs, list):
            for ts_v in hop_epochs:
                try:
                    ts_f = float(ts_v)
                except (TypeError, ValueError):
                    continue
                if cutoff < ts_f <= now + 5.0:
                    valid_ts.append(ts_f)
        if not valid_ts:
            try:
                ep = float(d.get("started_epoch") or 0.0)
            except (TypeError, ValueError):
                ep = 0.0
            if cutoff < ep <= now + 5.0:
                valid_ts.append(ep)
        if valid_ts:
            result.setdefault((matched_k, model), []).extend(valid_ts)
    for pair in result:
        result[pair].sort()
    return result


def _reconcile_rpd_from_logs(work_path: Path, cycle_date: str) -> dict[str, int]:
    """Đối soát số lượt gọi API thực tế từ các file log trong chu kỳ ngày hiện tại (bao gồm cả lỗi 503, Timeout, JSON)."""
    details = _reconcile_rpd_details_from_logs(work_path, cycle_date)
    return details["by_model_total"]


def _is_payload_qps_429(err_lower: str) -> bool:
    """Kiểm tra lỗi 429 giới hạn QPS theo nội dung payload trùng lặp (tạm thời toàn cục, không phải cạn RPD)."""
    low = (err_lower or "").lower()
    return any(tok in low for tok in (
        "query-per-second",
        "near-identical",
        "identical or near-identical",
        "qps limit",
    ))


def _is_regional_rpm_429(err_lower: str) -> bool:
    """Kiểm tra lỗi 429 giới hạn request/phút theo vùng ('Request limit per minute for a region'),
    không phải hết hạn mức RPD ngày."""
    low = (err_lower or "").lower()
    if not low:
        return False
    if any(tok in low for tok in (
        "requests per day",
        "requestsperday",
        "per day",
        "per_day",
        "perday",
        "tokensperday",
        "daily",
    )) or re.search(r"\brpd\b", low):
        return False
    return any(tok in low for tok in (
        "request limit per minute for a region",
        "apirequestsperminuteperprojectperregion",
        "1/min/{project}/{region}",
    ))


def _is_zero_quota_limit_token(err_lower: str) -> bool:
    """Kiểm tra phản hồi 429 có mang cờ `'quota_limit_value': '0'` (hạn mức = 0) hay không."""
    low = (err_lower or "").lower()
    return any(tok in low for tok in (
        "'quota_limit_value': '0'",
        '"quota_limit_value": "0"',
        "quota_limit_value: 0",
        "'quota_limit_value': 0",
        '"quota_limit_value": 0',
    ))


def _classify_permanent_key_error(err_lower: str, status_code: int | None = None) -> str | None:
    """Phân loại lỗi vĩnh viễn ở cấp API key / project / tài khoản (401/403/Suspended).

    Trả về:
    - 'suspended_sa': Service account gắn với API key đã bị xóa/vô hiệu hóa (401 ACCOUNT_STATE_INVALID)
    - 'suspended_project': Google Cloud Project / Consumer bị tạm ngưng (403 CONSUMER_SUSPENDED)
    - 'invalid_key': Lỗi xác thực / không hợp lệ khác (401/403)
    - None nếu không phải lỗi key vĩnh viễn.
    """
    low = (err_lower or "").lower()
    if any(tok in low for tok in (
        "account_state_invalid",
        "deleted or disabled",
        "bound service account",
    )):
        return "suspended_sa"
    if any(tok in low for tok in (
        "consumer_suspended",
        "has been suspended",
        "project has been suspended",
        "account has been suspended",
        "service_disabled",
    )):
        return "suspended_project"
    if status_code in (401, 403) or any(tok in low for tok in (
        "unauthenticated",
        "permission_denied",
        "not valid",
        "api_key_invalid",
        "key expired",
        "api key expired",
    )):
        return "invalid_key"
    return None


def _is_transient_processing_429(err_lower: str) -> bool:
    """Kiểm tra lỗi 429 tạm thời do lỗi xử lý backend khi chạy nền
    ('RESOURCE_EXHAUSTED: There was a problem processing your request'), KHÔNG phải hết RPD/RPM của key."""
    low = (err_lower or "").lower()
    if not low:
        return False
    if any(tok in low for tok in (
        "requests per day", "requestsperday", "per day", "per_day", "perday",
        "tokensperday", "daily", "requests per minute", "requestsperminute",
        "per minute", "per_minute", "perminute", "tokensperminute",
        "quota_limit_value", "exceeded a quota", "quota exceeded",
    )) or re.search(r"\b(rpd|rpm)\b", low):
        return False
    return (
        "there was a problem processing your request" in low
        or "only be charged for tokens successfully generated" in low
    )


def _heal_qps_exhausted_items(
    work_path: Path,
    cycle_date: str,
    exhausted_items: list[dict],
    *,
    _records: list[dict] | None = None,
) -> tuple[list[dict], bool]:
    """Gỡ bỏ các mục (key, model) trong quota_exhausted.json cũ bị khóa oan do 429 QPS payload trùng lặp."""
    if not exhausted_items or not work_path.exists():
        return list(exhausted_items), False

    records = _records if _records is not None else _get_cached_cycle_log_records(work_path, cycle_date)
    last_reason: dict[tuple[str, str], str] = {}
    for d in records:
        act = d.get("action") or ""
        if act not in ("mark_exhausted_rpd", "invalid_key"):
            continue
        model = str(d.get("model") or "")
        if not model:
            continue
        lbl = str(d.get("key_label") or "")
        if "(..." in lbl and lbl.endswith(")"):
            tail = lbl.rsplit("(...", 1)[-1][:-1]
        else:
            tail = lbl
        if not tail or tail == "***":
            continue
        err_str = str(d.get("error") or "")
        if act == "invalid_key" or not _is_payload_qps_429(err_str):
            last_reason[(tail, model)] = "real"
        else:
            last_reason[(tail, model)] = "qps"

    if not last_reason:
        return list(exhausted_items), False

    healed: list[dict] = []
    removed = False
    for item in exhausted_items:
        k = str(item.get("key") or "")
        m = str(item.get("model") or "")
        tail = k[-4:] if k and len(k) > 6 else "***"
        if tail != "***" and last_reason.get((tail, m)) == "qps":
            removed = True
            continue
        healed.append(item)
    return healed, removed


def _heal_regional_rpm_exhausted_items(
    work_path: Path,
    cycle_date: str,
    exhausted_items: list[dict],
    exhausted_meta: dict[tuple[str, str], dict] | None = None,
    strikes_429: dict[tuple[str, str], int] | None = None,
    *,
    api_keys: list[str] | None = None,
    include_transient_processing: bool = False,
    _records: list[dict] | None = None,
) -> tuple[list[dict], dict[tuple[str, str], dict], dict[tuple[str, str], int], bool]:
    """Tự động mở khóa các mục (key, model) hoặc strikes_429 bị khóa oan do lỗi 429 RPM theo vùng
    ('Request limit per minute for a region') hoặc (khi bật) lỗi 429 xử lý nền tạm thời,
    giữ nguyên các lỗi 401/403 hoặc hết RPD/RPM thật."""
    meta_map: dict[tuple[str, str], dict] = {
        pair: dict(val) for pair, val in (exhausted_meta or {}).items()
    }
    strikes_map: dict[tuple[str, str], int] = dict(strikes_429 or {})
    if not exhausted_items and not strikes_map:
        return list(exhausted_items), meta_map, strikes_map, False

    last_exh_by_key: dict[tuple[str, str], str] = {}
    last_exh_by_tail: dict[tuple[str, str], str] = {}
    strike_state_by_key: dict[tuple[str, str], dict[str, bool]] = {}
    strike_state_by_tail: dict[tuple[str, str], dict[str, bool]] = {}

    if work_path.exists():
        records = _records if _records is not None else _get_cached_cycle_log_records(work_path, cycle_date)
        keys_tuple = tuple(api_keys or ())
        with _LOG_RPD_CACHE_LOCK:
            cache_ver = _LOG_RPD_CACHE.get("version")
            is_cur_records = records is _LOG_RPD_CACHE.get("sorted_records")
            heal_cache = _LOG_RPD_CACHE.setdefault("heal_index_cache", {})
            heal_key = (cache_ver, keys_tuple, bool(include_transient_processing))
            cached_idx = heal_cache.get(heal_key) if is_cur_records else None

        if cached_idx is not None:
            last_exh_by_key, last_exh_by_tail, strike_state_by_key, strike_state_by_tail = cached_idx
        else:
            matched_label_cache: dict[str, str | None] = {}
            keys_list = list(keys_tuple)
            for d in records:
                model = d.get("model") or ""
                if not model:
                    continue
                lbl = d.get("key_label") or ""
                if keys_list:
                    if lbl not in matched_label_cache:
                        matched_label_cache[lbl] = _match_log_key_label(lbl, keys_list)
                    matched_k = matched_label_cache[lbl]
                else:
                    matched_k = None
                valid_tail = d.get("tail") or ""
                if not matched_k and not valid_tail:
                    continue

                act = d.get("action") or ""
                err_str = d.get("error") or ""
                st = d.get("status") or ""
                in_prog = bool(d.get("in_progress", False))
                is_reg_429 = bool(d.get("is_regional_rpm_429", False))
                is_tr_proc_raw = bool(d.get("is_tr_proc_429", False))
                is_tr_proc = include_transient_processing and is_tr_proc_raw

                if act in ("mark_exhausted_rpd", "invalid_key") or act.startswith("mark_exhausted_"):
                    if act == "invalid_key":
                        kind = "invalid_key"
                    elif is_reg_429:
                        kind = (
                            "zero_quota_regional"
                            if str(d.get("rate_limit_kind") or "") == "zero_quota_regional"
                            else "regional_rpm"
                        )
                    elif is_tr_proc:
                        kind = "transient_processing"
                    else:
                        kind = "real"
                    if matched_k:
                        last_exh_by_key[(matched_k, model)] = kind
                    if valid_tail:
                        last_exh_by_tail[(valid_tail, model)] = kind

                if not in_prog and not err_str and st not in ("skipped", "cancelled", "waiting", "running"):
                    if matched_k:
                        strike_state_by_key[(matched_k, model)] = {"reg": False, "non_reg": False}
                    if valid_tail:
                        strike_state_by_tail[(valid_tail, model)] = {"reg": False, "non_reg": False}
                elif (
                    act == "cooldown_regional_rpm"
                    or (
                        include_transient_processing
                        and (act in ("next_key_bg_overload", "cooldown_bg_overload") or is_tr_proc)
                    )
                    or (
                        is_reg_429
                        and (
                            act in ("cooldown_rpm", "cooldown_429_strike", "cooldown_project_quota", "")
                            or act.startswith("mark_exhausted_")
                        )
                    )
                ):
                    if matched_k:
                        st_k = strike_state_by_key.setdefault((matched_k, model), {"reg": False, "non_reg": False})
                        st_k["reg"] = True
                    if valid_tail:
                        st_t = strike_state_by_tail.setdefault((valid_tail, model), {"reg": False, "non_reg": False})
                        st_t["reg"] = True
                elif (
                    act in (
                        "mark_exhausted_rpd",
                        "cooldown_rpm",
                        "cooldown_429_strike",
                        "cooldown_project_quota",
                        "cooldown_bg_overload",
                        "next_key_bg_overload",
                        "invalid_key",
                    )
                    or (
                        not d.get("is_payload_qps_429", False)
                        and not is_reg_429
                        and not is_tr_proc
                        and (bool(d.get("has_429_tok", False)) or is_tr_proc_raw)
                    )
                ):
                    if matched_k:
                        st_k = strike_state_by_key.setdefault((matched_k, model), {"reg": False, "non_reg": False})
                        st_k["non_reg"] = True
                    if valid_tail:
                        st_t = strike_state_by_tail.setdefault((valid_tail, model), {"reg": False, "non_reg": False})
                        st_t["non_reg"] = True

            with _LOG_RPD_CACHE_LOCK:
                if is_cur_records and _LOG_RPD_CACHE.get("version") == cache_ver:
                    _LOG_RPD_CACHE.setdefault("heal_index_cache", {})[heal_key] = (
                        last_exh_by_key,
                        last_exh_by_tail,
                        strike_state_by_key,
                        strike_state_by_tail,
                    )

    healed: list[dict] = []
    changed = False
    for item in exhausted_items:
        k = str(item.get("key") or "")
        m = str(item.get("model") or "")
        tail = k[-4:] if k and len(k) > 6 else "***"
        meta = meta_map.get((k, m)) or {}
        reason = str(meta.get("reason") or "")
        meta_err = str(meta.get("error") or "")
        log_exh = last_exh_by_key.get((k, m))
        if log_exh is None and tail != "***":
            log_exh = last_exh_by_tail.get((tail, m))

        if reason in ("invalid_key", "manual_key", "manual_pair", "429_zero_quota", "local_ok_rpd") or log_exh in (
            "invalid_key",
            "zero_quota_regional",
        ):
            should_unlock = False
        elif (
            (_is_regional_rpm_429(meta_err) and not _is_zero_quota_limit_token(meta_err))
            or (include_transient_processing and _is_transient_processing_429(meta_err))
        ):
            should_unlock = True
        elif (
            log_exh == "regional_rpm"
            or (include_transient_processing and log_exh == "transient_processing")
        ) and (
            not meta_err
            or reason in ("429_rpm_3x", "429_daily", "429_project_3x", "legacy", "")
            or reason.startswith("429_")
        ):
            should_unlock = True
        else:
            should_unlock = False

        if should_unlock:
            meta_map.pop((k, m), None)
            strikes_map.pop((k, m), None)
            changed = True
            continue
        healed.append(item)

    for pair in list(strikes_map):
        k, m = pair
        tail = k[-4:] if k and len(k) > 6 else "***"
        s_info = strike_state_by_key.get(pair)
        if s_info is None and tail != "***":
            s_info = strike_state_by_tail.get((tail, m))
        if s_info and s_info.get("reg") and not s_info.get("non_reg"):
            strikes_map.pop(pair, None)
            changed = True

    return healed, meta_map, strikes_map, changed


def _disabled_keys_path(work_path: Path) -> Path:
    return Path(work_path) / "disabled_keys.json"


def _load_disabled_keys_unlocked(work_path: Path) -> dict[str, dict]:
    """Đọc danh sách API key bị khóa vĩnh viễn (`disabled_keys.json`, giữ nguyên qua 15:00 VN). Gọi trong `_QUOTA_FILE_LOCK`."""
    p = _disabled_keys_path(work_path)
    out: dict[str, dict] = {}
    if not p.exists():
        return out
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        for item in data.get("disabled") or []:
            if not isinstance(item, dict):
                continue
            k = str(item.get("key") or "").strip()
            if not k:
                continue
            out[k] = {
                "key": k,
                "key_tail": str(item.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "kind": str(item.get("kind") or "invalid_key"),
                "status_code": item.get("status_code"),
                "error": str(item.get("error") or "")[:500],
                "detected_at": str(item.get("detected_at") or ""),
            }
    except Exception:
        pass
    return out


def _save_disabled_keys_unlocked(work_path: Path, disabled_map: dict[str, dict]) -> None:
    """Lưu danh sách API key bị khóa vĩnh viễn xuống đĩa (gọi trong `_QUOTA_FILE_LOCK`)."""
    import os

    p = _disabled_keys_path(work_path)
    try:
        if not disabled_map:
            if p.exists():
                p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        items = [
            {
                "key": k,
                "key_tail": str(meta.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "kind": str(meta.get("kind") or "invalid_key"),
                **({"status_code": meta["status_code"]} if meta.get("status_code") is not None else {}),
                "error": str(meta.get("error") or "")[:500],
                "detected_at": str(meta.get("detected_at") or ""),
            }
            for k, meta in disabled_map.items()
            if k
        ]
        payload = {"schema_version": 1, "disabled": items}
        tmp = p.with_name(f".{p.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if attempt == 3:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.01 * (attempt + 1))
    except Exception:
        pass


def _load_disabled_keys(work_path: Path) -> dict[str, dict]:
    with _QUOTA_FILE_LOCK:
        return _load_disabled_keys_unlocked(work_path)


def _record_disabled_key(
    work_path: Path,
    key: str,
    *,
    kind: str = "invalid_key",
    status_code: int | None = None,
    error: str = "",
    detected_at: str = "",
) -> dict:
    """Ghi nhận 1 API key bị Google khóa/vô hiệu hóa vào `disabled_keys.json` (tồn tại qua chu kỳ 15:00 VN)."""
    if not key:
        return {}
    entry = {
        "key": key,
        "key_tail": key[-4:] if len(key) > 6 else "***",
        "kind": kind or "invalid_key",
        "status_code": status_code,
        "error": (error or "")[:500],
        "detected_at": detected_at or datetime.now().isoformat(timespec="seconds"),
    }
    with _QUOTA_FILE_LOCK:
        cur = _load_disabled_keys_unlocked(work_path)
        prev = cur.get(key)
        if prev and prev.get("kind") in ("suspended_sa", "suspended_project") and entry["kind"] == "invalid_key":
            entry["kind"] = prev["kind"]
        cur[key] = entry
        _save_disabled_keys_unlocked(work_path, cur)
    return entry


def _remove_disabled_keys(work_path: Path, keys_to_remove: set[str] | None = None) -> int:
    """Xóa API key khỏi danh sách cách ly vĩnh viễn (`disabled_keys.json`)."""
    with _QUOTA_FILE_LOCK:
        cur = _load_disabled_keys_unlocked(work_path)
        if not cur:
            _clear_zero_quota_history_unlocked(work_path, keys_to_remove)
            return 0
        if keys_to_remove is None:
            removed = len(cur)
            _save_disabled_keys_unlocked(work_path, {})
            _clear_zero_quota_history_unlocked(work_path, None)
            return removed
        removed = 0
        for k in list(keys_to_remove):
            if cur.pop(k, None) is not None:
                removed += 1
        if removed:
            _save_disabled_keys_unlocked(work_path, cur)
        _clear_zero_quota_history_unlocked(work_path, keys_to_remove)
        return removed


def _zero_quota_history_path(work_path: Path) -> Path:
    return Path(work_path) / "zero_quota_history.json"


def _clear_zero_quota_history_unlocked(work_path: Path, keys_to_remove: set[str] | None = None) -> None:
    """Xóa lịch sử chu kỳ bị 429_zero_quota khi người dùng chủ động mở khóa disabled_keys."""
    p = _zero_quota_history_path(work_path)
    if not p.exists():
        return
    try:
        if keys_to_remove is None:
            p.unlink(missing_ok=True)
            return
        raw = json.loads(p.read_text(encoding="utf-8"))
        hist = raw.get("history") if isinstance(raw, dict) else {}
        if not isinstance(hist, dict):
            return
        changed = False
        for k in keys_to_remove:
            if hist.pop(k, None) is not None:
                changed = True
        if changed:
            tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"schema_version": 1, "history": hist}, ensure_ascii=False, indent=2), encoding="utf-8")
            import os
            os.replace(tmp, p)
    except Exception:
        pass


def _record_zero_quota_cycle(
    work_path: Path,
    key: str,
    cycle_date: str,
    *,
    threshold: int = 2,
    error: str = "",
) -> bool:
    """Ghi nhận 1 chu kỳ ngày mà key bị Google trả `429_zero_quota`.

    Nếu cùng 1 key bị `429_zero_quota` trên `>= threshold` chu kỳ ngày khác nhau,
    tự động đưa vào `disabled_keys.json` với `kind="persistent_zero_quota"` để ngừng
    bắn thăm dò lặp lại mỗi ngày lúc 15:00 VN. Trả True nếu vừa bị cách ly bền vững.
    """
    if not key or not cycle_date or threshold <= 0:
        return False
    import os

    p = _zero_quota_history_path(work_path)
    promoted = False
    with _QUOTA_FILE_LOCK:
        hist: dict[str, list[str]] = {}
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("history"), dict):
                    hist = {
                        str(k): [str(d) for d in v if d]
                        for k, v in raw["history"].items()
                        if isinstance(v, list)
                    }
            except Exception:
                hist = {}
        dates = hist.get(key) or []
        if cycle_date not in dates:
            dates.append(cycle_date)
            dates = sorted(set(dates))[-7:]
            hist[key] = dates
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(
                    json.dumps({"schema_version": 1, "history": hist}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, p)
            except Exception:
                pass
        if len(dates) >= threshold:
            cur_disabled = _load_disabled_keys_unlocked(work_path)
            if key not in cur_disabled:
                cur_disabled[key] = {
                    "key": key,
                    "key_tail": key[-4:] if len(key) > 6 else "***",
                    "kind": "persistent_zero_quota",
                    "status_code": 429,
                    "error": (error or f"Quota vùng = 0 kéo dài {len(dates)} chu kỳ ({', '.join(dates)})")[:500],
                    "detected_at": datetime.now().isoformat(timespec="seconds"),
                }
                _save_disabled_keys_unlocked(work_path, cur_disabled)
                promoted = True
    return promoted


def _manual_locked_keys_path(work_path: Path) -> Path:
    return Path(work_path) / "manual_locked_keys.json"


def _load_manual_locked_keys_unlocked(
    work_path: Path,
    *,
    cycle_date: str | None = None,
) -> tuple[dict[str, dict], dict[tuple[str, str], dict], bool]:
    """Đọc danh sách khóa thủ công (`manual_locked_keys.json`). Gọi trong `_QUOTA_FILE_LOCK`.

    Hỗ trợ cả:
    - `locked_keys`: khóa toàn bộ key (mặc định giữ vĩnh viễn qua reset 15:00 VN trừ khi `cycle_date` được đặt).
    - `locked_pairs`: khóa riêng cặp `(key, model)` (mặc định hết hạn theo `cycle_date`, hoặc vĩnh viễn nếu `cycle_date == ""`).
    """
    p = _manual_locked_keys_path(work_path)
    locked_keys: dict[str, dict] = {}
    locked_pairs: dict[tuple[str, str], dict] = {}
    pruned = False
    if not p.exists():
        return locked_keys, locked_pairs, False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        for item in data.get("locked_keys") or []:
            if not isinstance(item, dict):
                continue
            k = str(item.get("key") or "").strip()
            if not k:
                continue
            cdate = str(item.get("cycle_date") or "").strip()
            if cycle_date and cdate and cdate != cycle_date:
                pruned = True
                continue
            locked_keys[k] = {
                "key": k,
                "key_tail": str(item.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "note": str(item.get("note") or "")[:500],
                "locked_at": str(item.get("locked_at") or ""),
                "cycle_date": cdate,
            }
        for item in data.get("locked_pairs") or []:
            if not isinstance(item, dict):
                continue
            k = str(item.get("key") or "").strip()
            m = str(item.get("model") or "").strip()
            if not k or not m:
                continue
            cdate = str(item.get("cycle_date") or "").strip()
            if cycle_date and cdate and cdate != cycle_date:
                pruned = True
                continue
            locked_pairs[(k, m)] = {
                "key": k,
                "model": m,
                "key_tail": str(item.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "note": str(item.get("note") or "")[:500],
                "locked_at": str(item.get("locked_at") or ""),
                "cycle_date": cdate,
            }
    except Exception:
        pass
    return locked_keys, locked_pairs, pruned


def _save_manual_locked_keys_unlocked(
    work_path: Path,
    locked_keys: dict[str, dict],
    locked_pairs: dict[tuple[str, str], dict],
) -> None:
    """Lưu danh sách khóa thủ công xuống đĩa (gọi trong `_QUOTA_FILE_LOCK`)."""
    import os

    p = _manual_locked_keys_path(work_path)
    try:
        if not locked_keys and not locked_pairs:
            if p.exists():
                p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        keys_items = [
            {
                "key": k,
                "key_tail": str(meta.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "note": str(meta.get("note") or "")[:500],
                "locked_at": str(meta.get("locked_at") or ""),
                **({"cycle_date": str(meta["cycle_date"])} if meta.get("cycle_date") else {}),
            }
            for k, meta in locked_keys.items()
            if k
        ]
        pairs_items = [
            {
                "key": k,
                "model": m,
                "key_tail": str(meta.get("key_tail") or (k[-4:] if len(k) > 6 else "***")),
                "note": str(meta.get("note") or "")[:500],
                "locked_at": str(meta.get("locked_at") or ""),
                **({"cycle_date": str(meta["cycle_date"])} if meta.get("cycle_date") else {}),
            }
            for (k, m), meta in locked_pairs.items()
            if k and m
        ]
        payload = {
            "schema_version": 1,
            "locked_keys": keys_items,
            "locked_pairs": pairs_items,
        }
        tmp = p.with_name(f".{p.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if attempt == 3:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.01 * (attempt + 1))
    except Exception:
        pass


def _load_manual_locked_keys(
    work_path: Path,
    *,
    cycle_date: str | None = None,
) -> tuple[dict[str, dict], dict[tuple[str, str], dict]]:
    with _QUOTA_FILE_LOCK:
        lk, lp, pruned = _load_manual_locked_keys_unlocked(work_path, cycle_date=cycle_date)
        if pruned:
            _save_manual_locked_keys_unlocked(work_path, lk, lp)
        return lk, lp


def _remove_manual_locks_unlocked(
    locked_keys: dict[str, dict],
    locked_pairs: dict[tuple[str, str], dict],
    *,
    key: str | None = None,
    model: str | None = None,
) -> int:
    """Xóa khóa thủ công khỏi hai map theo (key, model); trả về số mục đã gỡ."""
    removed = 0
    if key is None and model is None:
        removed = len(locked_keys) + len(locked_pairs)
        locked_keys.clear()
        locked_pairs.clear()
        return removed
    if key is not None and model is None:
        if locked_keys.pop(key, None) is not None:
            removed += 1
        for pair in [p for p in locked_pairs if p[0] == key]:
            locked_pairs.pop(pair, None)
            removed += 1
        return removed
    if key is not None and model is not None:
        if locked_pairs.pop((key, model), None) is not None:
            removed += 1
        return removed
    # key is None and model is not None: chỉ gỡ các khóa cặp của model đó
    for pair in [p for p in locked_pairs if p[1] == model]:
        locked_pairs.pop(pair, None)
        removed += 1
    return removed


def lock_quota_on_disk(
    cfg: dict,
    api_keys: list[str] | None = None,
    *,
    key: str | None = None,
    model: str | None = None,
    permanent: bool | None = None,
    note: str = "",
) -> int:
    """Khóa thủ công 1 API key (toàn bộ model) hoặc 1 cặp (key, model) trên đĩa để không bao giờ gọi nữa.

    - Khi `model is None`: mặc định `permanent=True` (giữ qua reset 15:00 VN cho tới khi người dùng bấm Mở khóa).
    - Khi `model is not None`: mặc định `permanent=False` (khóa hết chu kỳ hiện tại tới 15:00 VN, trừ khi `permanent=True`).
    """
    import tomtat.llm as _llm_pkg

    if api_keys is None:
        from ..config import get_api_keys
        api_keys = get_api_keys()

    if not key:
        raise ValueError("Cần chỉ định API key cần khóa.")

    work_path = cfg.work_dir if hasattr(cfg, "work_dir") else Path((cfg.get("paths") or {}).get("work", "work"))
    work_p = Path(work_path)
    today = _llm_pkg._get_quota_cycle_date()
    eff_permanent = (True if model is None else False) if permanent is None else bool(permanent)
    cdate = "" if eff_permanent else today
    now_iso = datetime.now().isoformat(timespec="seconds")
    note_clean = (note or "").strip()[:500]
    tail = key[-4:] if len(key) > 6 else "***"

    with _QUOTA_FILE_LOCK:
        lk, lp, _ = _load_manual_locked_keys_unlocked(work_p, cycle_date=today)
        if model is None:
            default_note = (
                "Người dùng tự khóa thủ công cả key (giữ qua reset 15:00 VN tới khi tự mở)"
                if eff_permanent
                else "Người dùng tự khóa thủ công cả key trong chu kỳ hôm nay (tới 15:00 VN)"
            )
            lk[key] = {
                "key": key,
                "key_tail": tail,
                "note": note_clean or default_note,
                "locked_at": now_iso,
                "cycle_date": cdate,
            }
            for pair in [p for p in lp if p[0] == key]:
                lp.pop(pair, None)
            locked_count = max(1, len(_get_configured_models_chain(cfg)))
        else:
            default_note = (
                f"Người dùng tự khóa thủ công cho {model} (tới khi tự mở)"
                if eff_permanent
                else f"Người dùng tự khóa thủ công cho {model} trong chu kỳ hôm nay (tới 15:00 VN)"
            )
            lp[(key, model)] = {
                "key": key,
                "model": model,
                "key_tail": tail,
                "note": note_clean or default_note,
                "locked_at": now_iso,
                "cycle_date": cdate,
            }
            locked_count = 1
        _save_manual_locked_keys_unlocked(work_p, lk, lp)
    return locked_count


def _load_and_reconcile_quota_state(cfg: dict, api_keys: list[str] | None = None) -> dict:
    """Đọc quota_exhausted.json và đối soát với log chu kỳ hiện tại (dùng chung cho get_rpd_status & get_key_rpd_details)."""
    import os
    import tomtat.llm as _llm_pkg

    if api_keys is None:
        from ..config import get_api_keys
        api_keys = get_api_keys()

    models_chain = _get_configured_models_chain(cfg)
    work_path = cfg.work_dir if hasattr(cfg, "work_dir") else Path((cfg.get("paths") or {}).get("work", "work"))
    quota_file = Path(work_path) / "quota_exhausted.json"
    today = _llm_pkg._get_quota_cycle_date()

    rpd_counts: dict[str, int] = {}
    exhausted_items: list[dict] = []
    exhausted_meta: dict[tuple[str, str], dict] = {}
    strikes_429: dict[tuple[str, str], int] = {}
    zero_regional_streaks: dict[tuple[str, str], int] = {}
    pair_cooldown: dict[tuple[str, str], float] = {}
    pair_cooldown_reasons: dict[tuple[str, str], str] = {}
    key_cooldown: dict[str, float] = {}
    key_cooldown_reasons: dict[str, str] = {}
    model_outages: dict[str, dict] = {}
    key_rpd_saved: dict[tuple[str, str], dict] = {}
    disabled_keys_map: dict[str, dict] = {}
    manual_locked_keys_map: dict[str, dict] = {}
    manual_locked_pairs_map: dict[tuple[str, str], dict] = {}
    file_payload: dict | None = None
    now = time.time()

    with _QUOTA_FILE_LOCK:
        disabled_keys_map = _load_disabled_keys_unlocked(Path(work_path))
        manual_locked_keys_map, manual_locked_pairs_map, pruned_manual = _load_manual_locked_keys_unlocked(
            Path(work_path), cycle_date=today
        )
        if pruned_manual:
            _save_manual_locked_keys_unlocked(Path(work_path), manual_locked_keys_map, manual_locked_pairs_map)
        if quota_file.exists():
            try:
                data = json.loads(quota_file.read_text(encoding="utf-8"))
                if data.get("date") == today:
                    file_payload = data
                    raw_counts = data.get("rpd_counts") or {}
                    for m_name, cnt in raw_counts.items():
                        if m_name and isinstance(cnt, (int, float)):
                            rpd_counts[str(m_name)] = max(0, int(cnt))
                    exhausted_items = data.get("exhausted") or []
                    for item in data.get("exhausted_meta") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        if k and m:
                            exhausted_meta[(k, m)] = {
                                "reason": str(item.get("reason") or ""),
                                "error": str(item.get("error") or ""),
                                "at": str(item.get("at") or ""),
                                **({"disabled_kind": str(item.get("disabled_kind"))} if item.get("disabled_kind") else {}),
                            }
                    for item in data.get("strikes_429") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        cnt = item.get("count")
                        if k and m and isinstance(cnt, int) and cnt > 0:
                            strikes_429[(k, m)] = cnt
                    for item in data.get("zero_regional_streaks") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        cnt = item.get("count")
                        if k and m and isinstance(cnt, int) and cnt > 0:
                            zero_regional_streaks[(k, m)] = cnt
                    for item in data.get("pair_cooldown") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        ts = item.get("ts")
                        if k and m and isinstance(ts, (int, float)) and ts > now:
                            pair_cooldown[(k, m)] = float(ts)
                    for item in data.get("pair_cooldown_reasons") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        rsn = str(item.get("reason") or "")
                        if k and m and (k, m) in pair_cooldown and rsn:
                            pair_cooldown_reasons[(k, m)] = rsn
                    for k, ts in (data.get("key_cooldown") or {}).items():
                        if k and isinstance(ts, (int, float)) and ts > now:
                            key_cooldown[str(k)] = float(ts)
                    for k, rsn in (data.get("key_cooldown_reasons") or {}).items():
                        if k and str(k) in key_cooldown and rsn:
                            key_cooldown_reasons[str(k)] = str(rsn)
                    for item in data.get("model_outages") or []:
                        if not isinstance(item, dict):
                            continue
                        m_out = str(item.get("model") or "").strip()
                        ts_out = item.get("until")
                        if m_out and isinstance(ts_out, (int, float)) and float(ts_out) > now:
                            model_outages[m_out] = {
                                "model": m_out,
                                "until": float(ts_out),
                                "strikes": max(1, int(item.get("strikes") or 1)),
                                "set_at": float(item.get("set_at") or 0.0),
                            }
                    for item in data.get("key_rpd_counts") or []:
                        k = str(item.get("key") or "")
                        m = str(item.get("model") or "")
                        if k and m:
                            key_rpd_saved[(k, m)] = {
                                "total": max(0, int(item.get("total") or 0)),
                                "ok": max(0, int(item.get("ok") or 0)),
                                "transient": max(0, int(item.get("transient") or 0)),
                                "qps": max(0, int(item.get("qps") or 0)),
                                "regional_rpm": max(0, int(item.get("regional_rpm") or 0)),
                                "bg_429": max(0, int(item.get("bg_429") or 0)),
                            }
            except Exception:
                pass

    work_p = Path(work_path)
    cycle_records = _get_cached_cycle_log_records(work_p, today)
    log_details = _reconcile_rpd_details_from_logs(work_p, today, _records=cycle_records)
    log_counts = log_details["by_model_total"]
    updated_from_logs = False
    for m_name, l_cnt in log_counts.items():
        if l_cnt > rpd_counts.get(m_name, 0):
            rpd_counts[m_name] = l_cnt
            updated_from_logs = True

    schema_v = int(file_payload.get("schema_version") or 1) if isinstance(file_payload, dict) else 2
    healed_qps = False
    if isinstance(file_payload, dict) and schema_v < 2:
        exhausted_items, healed_qps = _heal_qps_exhausted_items(
            work_p, today, exhausted_items, _records=cycle_records
        )
        file_payload["exhausted"] = exhausted_items
        file_payload["schema_version"] = 2

    healed_regional = False
    if isinstance(file_payload, dict) and (exhausted_items or strikes_429):
        exhausted_items, exhausted_meta, strikes_429, healed_regional = _heal_regional_rpm_exhausted_items(
            work_p,
            today,
            exhausted_items,
            exhausted_meta,
            strikes_429,
            api_keys=api_keys,
            _records=cycle_records,
        )

    # Tự động đồng bộ các key bị khóa vĩnh viễn (401/403/ACCOUNT_STATE_INVALID) từ quota_exhausted.json sang disabled_keys.json
    newly_disabled = False
    for (ek, _em), emeta in list(exhausted_meta.items()):
        if emeta.get("reason") == "invalid_key" and ek and ek not in disabled_keys_map:
            err_txt = str(emeta.get("error") or "")
            d_kind = str(emeta.get("disabled_kind") or _classify_permanent_key_error(err_txt.lower()) or "invalid_key")
            disabled_keys_map[ek] = {
                "key": ek,
                "key_tail": ek[-4:] if len(ek) > 6 else "***",
                "kind": d_kind,
                "status_code": 401 if "401" in err_txt else (403 if "403" in err_txt else None),
                "error": err_txt[:500],
                "detected_at": str(emeta.get("at") or datetime.now().isoformat(timespec="seconds")),
            }
            newly_disabled = True
    if newly_disabled:
        with _QUOTA_FILE_LOCK:
            merged_dis = _load_disabled_keys_unlocked(work_p)
            merged_dis.update(disabled_keys_map)
            _save_disabled_keys_unlocked(work_p, merged_dis)
            disabled_keys_map = merged_dis

    # Hợp nhất mọi key đã bị cách ly vĩnh viễn vào exhausted_items/exhausted_meta trong chu kỳ hiện tại (kể cả sau 15:00 VN)
    if (disabled_keys_map or manual_locked_keys_map or manual_locked_pairs_map) and api_keys:
        exh_pair_set = {
            (str(it.get("key") or ""), str(it.get("model") or ""))
            for it in exhausted_items
            if it.get("key") and it.get("model")
        }
        api_key_set = set(api_keys)
        for dk, dinfo in disabled_keys_map.items():
            if dk not in api_key_set:
                continue
            for m in models_chain:
                if (dk, m) not in exh_pair_set:
                    exhausted_items.append({"key": dk, "model": m})
                    exh_pair_set.add((dk, m))
                if (dk, m) not in exhausted_meta or exhausted_meta[(dk, m)].get("reason") != "invalid_key":
                    exhausted_meta[(dk, m)] = {
                        "reason": "invalid_key",
                        "disabled_kind": str(dinfo.get("kind") or "invalid_key"),
                        "error": str(dinfo.get("error") or ""),
                        "at": str(dinfo.get("detected_at") or ""),
                    }
        for mk, minfo in manual_locked_keys_map.items():
            if mk not in api_key_set:
                continue
            m_perm = not bool(minfo.get("cycle_date"))
            for m in models_chain:
                if (mk, m) not in exh_pair_set:
                    exhausted_items.append({"key": mk, "model": m})
                    exh_pair_set.add((mk, m))
                cur_reason = (exhausted_meta.get((mk, m)) or {}).get("reason")
                if cur_reason != "invalid_key":
                    exhausted_meta[(mk, m)] = {
                        "reason": "manual_key",
                        "manual_scope": "key",
                        "manual_permanent": m_perm,
                        "error": str(minfo.get("note") or ""),
                        "at": str(minfo.get("locked_at") or ""),
                    }
        for (pk, pm), pinfo in manual_locked_pairs_map.items():
            if pk not in api_key_set or not pm:
                continue
            p_perm = not bool(pinfo.get("cycle_date"))
            if (pk, pm) not in exh_pair_set:
                exhausted_items.append({"key": pk, "model": pm})
                exh_pair_set.add((pk, pm))
            cur_reason = (exhausted_meta.get((pk, pm)) or {}).get("reason")
            if cur_reason not in ("invalid_key", "manual_key"):
                exhausted_meta[(pk, pm)] = {
                    "reason": "manual_pair",
                    "manual_scope": "pair",
                    "manual_permanent": p_perm,
                    "error": str(pinfo.get("note") or ""),
                    "at": str(pinfo.get("locked_at") or ""),
                }

    if isinstance(file_payload, dict) and healed_regional:
        file_payload["exhausted"] = exhausted_items
        if exhausted_meta:
            file_payload["exhausted_meta"] = [
                {
                    "key": k,
                    "model": m,
                    "reason": str(meta.get("reason") or ""),
                    "error": str(meta.get("error") or ""),
                    "at": str(meta.get("at") or ""),
                    **({"disabled_kind": str(meta["disabled_kind"])} if meta.get("disabled_kind") else {}),
                }
                for (k, m), meta in exhausted_meta.items()
            ]
        else:
            file_payload.pop("exhausted_meta", None)
        if strikes_429:
            file_payload["strikes_429"] = [
                {"key": k, "model": m, "count": cnt}
                for (k, m), cnt in strikes_429.items()
            ]
        else:
            file_payload.pop("strikes_429", None)

    if (
        updated_from_logs
        or healed_qps
        or healed_regional
        or (isinstance(file_payload, dict) and schema_v < 2)
    ):
        with _QUOTA_FILE_LOCK:
            try:
                base_data = file_payload if isinstance(file_payload, dict) else {"date": today, "exhausted": exhausted_items}
                base_data["date"] = today
                base_data["schema_version"] = 2
                base_data["exhausted"] = exhausted_items
                base_data["rpd_counts"] = dict(rpd_counts)
                quota_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = quota_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(base_data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, quota_file)
            except Exception:
                pass

    return {
        "api_keys": list(api_keys),
        "models_chain": models_chain,
        "today": today,
        "rpd_counts": rpd_counts,
        "exhausted_items": exhausted_items,
        "exhausted_meta": exhausted_meta,
        "strikes_429": strikes_429,
        "zero_regional_streaks": zero_regional_streaks,
        "disabled_keys": disabled_keys_map,
        "manual_locked_keys": manual_locked_keys_map,
        "manual_locked_pairs": manual_locked_pairs_map,
        "pair_cooldown": pair_cooldown,
        "pair_cooldown_reasons": pair_cooldown_reasons,
        "key_cooldown": key_cooldown,
        "key_cooldown_reasons": key_cooldown_reasons,
        "model_outages": model_outages,
        "key_rpd_saved": key_rpd_saved,
        "log_details": log_details,
    }


def get_rpd_status(cfg: dict, api_keys: list[str] | None = None) -> list[dict]:
    """Lấy thống kê RPD (Requests Per Day) của từng model trong chuỗi cấu hình.

    Mỗi phần tử có dạng:
    {
        "model": str,
        "used": int,
        "ok_used": int,
        "transient_used": int,
        "limit": int,
        "rpd_per_key": int,
        "key_count": int,
        "exhausted_keys": int,
        "available_keys": int,
        "display": "[Tên model]: [used]/[limit]",
    }
    """
    from ..config import get_llm_provider

    if get_llm_provider(cfg) == "openai_compat":
        return []
    state = _load_and_reconcile_quota_state(cfg, api_keys=api_keys)
    keys = state["api_keys"]
    key_count = max(1, len(keys))
    key_set = set(keys) if keys else set()
    rpd_counts = state["rpd_counts"]
    exhausted_items = state["exhausted_items"]
    disabled_keys_map = state.get("disabled_keys") or {}
    manual_locked_keys_map = state.get("manual_locked_keys") or {}
    log_ok = state["log_details"]["by_model_ok"]
    log_tr = state["log_details"]["by_model_transient"]
    log_reg_rpm = state["log_details"].get("by_model_regional_rpm") or {}
    log_bg_429 = state["log_details"].get("by_model_bg_429") or {}
    disabled_keys_count = sum(1 for k in keys if k in disabled_keys_map) if keys else 0
    manual_locked_keys_count = sum(1 for k in keys if k in manual_locked_keys_map) if keys else 0
    inactive_keys = {k for k in keys if k in disabled_keys_map or k in manual_locked_keys_map} if keys else set()
    active_key_count = max(0, len(keys) - len(inactive_keys)) if keys else 0

    exhausted_by_model: dict[str, set[str]] = {}
    for item in exhausted_items:
        k = item.get("key")
        m = item.get("model")
        if k and m and (not key_set or k in key_set):
            exhausted_by_model.setdefault(m, set()).add(k)

    result: list[dict] = []
    for m in state["models_chain"]:
        rpd_per_key = get_model_rpd_per_key(m, cfg)
        limit = rpd_per_key * key_count
        used = rpd_counts.get(m, 0)
        exhausted_keys = len(exhausted_by_model.get(m, set()))
        result.append({
            "model": m,
            "used": used,
            "ok_used": log_ok.get(m, 0),
            "transient_used": log_tr.get(m, 0),
            "regional_rpm_429_used": log_reg_rpm.get(m, 0),
            "bg_429_used": log_bg_429.get(m, 0),
            "limit": limit,
            "rpd_per_key": rpd_per_key,
            "key_count": key_count,
            "active_key_count": active_key_count,
            "disabled_keys_count": disabled_keys_count,
            "manual_locked_keys_count": manual_locked_keys_count,
            "exhausted_keys": exhausted_keys,
            "available_keys": max(0, key_count - exhausted_keys),
            "display": f"{m}: {used}/{limit}",
        })
    return result


_EXHAUSTED_REASON_VI = {
    "429_daily": "Google báo hết RPD ngày (429)",
    "429_probe": "Kiểm tra trực tiếp nhận 429 từ Google",
    "429_bg_3x": "Lỗi 429 xử lý nền 3 lần liên tiếp (hết RPD hoặc quá tải nền)",
    "429_rpm_3x": "Chạm giới hạn RPM/TPM 3 lần liên tiếp",
    "429_project_3x": "Chạm quota project (429) 3 lần liên tiếp",
    "429_zero_quota": "Project bị Google đặt hạn mức vùng = 0 (nghi Warned/Restricted)",
    "local_ok_rpd": "Đã đạt đủ RPD OK trong chu kỳ (dừng sớm tránh gửi thêm gây 429)",
    "invalid_key": "Key không hợp lệ / bị từ chối quyền (401/403)",
    "manual_key": "Người dùng tự khóa cả key (không gọi mọi model tới khi mở lại)",
    "manual_pair": "Người dùng tự khóa thủ công cho model này",
    "manual": "Đánh dấu hết RPD",
    "legacy": "Đánh dấu từ phiên trước (có thể do bộ đếm cũ hoặc 429)",
}

_DISABLED_KIND_VI = {
    "suspended_sa": "Service account bị vô hiệu hóa / xóa (401 ACCOUNT_STATE_INVALID)",
    "suspended_project": "Google Cloud Project bị tạm ngưng (403 CONSUMER_SUSPENDED)",
    "persistent_zero_quota": "Quota vùng = 0 kéo dài nhiều chu kỳ (Warned/Restricted)",
    "invalid_key": "Key không hợp lệ / bị từ chối quyền (401/403)",
}


def get_key_rpd_details(
    cfg: dict,
    api_keys: list[str] | None = None,
    live_client=None,
) -> dict:
    """Trả về ma trận chi tiết trạng thái còn/hết RPD của từng model theo từng API key để đối chiếu với Google AI Studio."""
    state = _load_and_reconcile_quota_state(cfg, api_keys=api_keys)
    keys = state["api_keys"]
    models_chain = state["models_chain"]
    today = state["today"]
    now = time.time()

    exhausted_pairs: set[tuple[str, str]] = {
        (str(item.get("key") or ""), str(item.get("model") or ""))
        for item in state["exhausted_items"]
        if item.get("key") and item.get("model")
    }
    exhausted_meta: dict[tuple[str, str], dict] = dict(state["exhausted_meta"])
    strikes_429: dict[tuple[str, str], int] = dict(state["strikes_429"])
    pair_cooldown: dict[tuple[str, str], float] = dict(state.get("pair_cooldown") or {})
    pair_cooldown_reasons: dict[tuple[str, str], str] = dict(state.get("pair_cooldown_reasons") or {})
    key_cooldown: dict[str, float] = dict(state["key_cooldown"])
    key_cooldown_reasons: dict[str, str] = dict(state.get("key_cooldown_reasons") or {})
    model_outages: dict[str, dict] = {
        m_o: dict(v_o) for m_o, v_o in (state.get("model_outages") or {}).items()
    }
    key_rpd_saved: dict[tuple[str, str], dict] = dict(state["key_rpd_saved"])
    disabled_keys_map: dict[str, dict] = dict(state.get("disabled_keys") or {})
    manual_locked_keys_map: dict[str, dict] = dict(state.get("manual_locked_keys") or {})
    manual_locked_pairs_map: dict[tuple[str, str], dict] = dict(state.get("manual_locked_pairs") or {})
    zero_regional_streaks: dict[tuple[str, str], int] = dict(state.get("zero_regional_streaks") or {})

    # Hợp nhất trạng thái RAM trực tiếp từ GeminiClient (nếu server đang giữ client sống)
    if live_client is not None and hasattr(live_client, "_key_lock"):
        try:
            with live_client._key_lock:
                if hasattr(live_client, "_check_and_reset_cycle"):
                    live_client._check_and_reset_cycle()
                live_disabled = getattr(live_client, "_disabled_keys", None)
                if isinstance(live_disabled, dict):
                    for dk, dinfo in live_disabled.items():
                        if isinstance(dinfo, dict):
                            disabled_keys_map[dk] = dict(dinfo)
                live_ml_keys = getattr(live_client, "_manual_locked_keys", None)
                if isinstance(live_ml_keys, dict):
                    manual_locked_keys_map = {
                        mk: dict(minfo)
                        for mk, minfo in live_ml_keys.items()
                        if isinstance(minfo, dict)
                    }
                live_ml_pairs = getattr(live_client, "_manual_locked_pairs", None)
                if isinstance(live_ml_pairs, dict):
                    manual_locked_pairs_map = {
                        pair: dict(pinfo)
                        for pair, pinfo in live_ml_pairs.items()
                        if isinstance(pinfo, dict)
                    }
                if getattr(live_client, "_current_cycle_date", today) == today:
                    exhausted_pairs = set(getattr(live_client, "_exhausted", exhausted_pairs))
                    for pair, meta in (getattr(live_client, "_exhausted_meta", None) or {}).items():
                        exhausted_meta[pair] = dict(meta)
                    strikes_429 = dict(getattr(live_client, "_idle_429_strikes", strikes_429))
                    live_zrs = getattr(live_client, "_key_zero_regional_streak", None)
                    if isinstance(live_zrs, dict):
                        for zpair, zcnt in live_zrs.items():
                            zero_regional_streaks[zpair] = max(int(zero_regional_streaks.get(zpair, 0)), int(zcnt or 0))
                    live_pair_cds = getattr(live_client, "_pair_cooldown", None)
                    live_legacy_keys = getattr(live_client, "_legacy_key_cooldown_keys", None)
                    if live_pair_cds is not None:
                        pair_cooldown = {
                            pair: float(ts)
                            for pair, ts in live_pair_cds.items()
                            if float(ts) > now
                        }
                        live_pair_rsns = getattr(live_client, "_pair_cooldown_reason", None) or {}
                        pair_cooldown_reasons = {
                            pair: str(live_pair_rsns[pair])
                            for pair in pair_cooldown
                            if pair in live_pair_rsns and live_pair_rsns[pair]
                        }
                    live_key_cds = getattr(live_client, "_key_cooldown", None) or {}
                    if live_pair_cds is not None and live_legacy_keys is not None:
                        key_cooldown = {
                            k: float(ts)
                            for k, ts in live_key_cds.items()
                            if k in live_legacy_keys and float(ts) > now
                        }
                    else:
                        key_cooldown = {
                            k: float(ts)
                            for k, ts in live_key_cds.items()
                            if float(ts) > now
                        }
                    live_cd_reasons = getattr(live_client, "_key_cooldown_reason", None) or {}
                    for k_cd in key_cooldown:
                        if k_cd in live_cd_reasons:
                            key_cooldown_reasons[k_cd] = str(live_cd_reasons[k_cd])
                    live_outages = getattr(live_client, "_model_outage_until", None)
                    if isinstance(live_outages, dict):
                        live_o_strikes = getattr(live_client, "_model_outage_strikes", None) or {}
                        live_to_strikes = getattr(live_client, "_model_timeout_outage_strikes", None) or {}
                        live_o_set_at = getattr(live_client, "_model_outage_set_at", None) or {}
                        model_outages = {
                            str(m_o): {
                                "model": str(m_o),
                                "until": float(ts_o),
                                "strikes": max(1, int(live_o_strikes.get(m_o) or live_to_strikes.get(m_o) or 1)),
                                "set_at": float(live_o_set_at.get(m_o, 0.0) or 0.0),
                            }
                            for m_o, ts_o in live_outages.items()
                            if isinstance(ts_o, (int, float)) and float(ts_o) > now
                        }
                    live_totals = getattr(live_client, "_key_rpd_counts", None) or {}
                    live_oks = getattr(live_client, "_key_ok_counts", None) or {}
                    live_trs = getattr(live_client, "_key_transient_counts", None) or {}
                    live_qps = getattr(live_client, "_key_qps_counts", None) or {}
                    live_reg = getattr(live_client, "_key_regional_rpm_counts", None) or {}
                    live_bg = getattr(live_client, "_key_bg_429_counts", None) or {}
                    for pair in (
                        set(live_totals)
                        | set(live_oks)
                        | set(live_trs)
                        | set(live_qps)
                        | set(live_reg)
                        | set(live_bg)
                    ):
                        prev = key_rpd_saved.get(pair) or {
                            "total": 0, "ok": 0, "transient": 0, "qps": 0, "regional_rpm": 0, "bg_429": 0
                        }
                        key_rpd_saved[pair] = {
                            "total": max(prev["total"], int(live_totals.get(pair, 0))),
                            "ok": max(prev["ok"], int(live_oks.get(pair, 0))),
                            "transient": max(prev["transient"], int(live_trs.get(pair, 0))),
                            "qps": max(prev.get("qps", 0), int(live_qps.get(pair, 0))),
                            "regional_rpm": max(prev.get("regional_rpm", 0), int(live_reg.get(pair, 0))),
                            "bg_429": max(prev.get("bg_429", 0), int(live_bg.get(pair, 0))),
                        }
        except Exception:
            pass

    # Ánh xạ log (key_label, model) -> (key, model)
    by_pair_log: dict[tuple[str, str], dict] = {}
    for (kl, m), lstat in state["log_details"]["by_label_model"].items():
        matched_k = _match_log_key_label(kl, keys)
        if not matched_k:
            continue
        pair = (matched_k, m)
        cur = by_pair_log.get(pair)
        if cur is None:
            by_pair_log[pair] = dict(lstat)
        else:
            cur["total"] += lstat["total"]
            cur["ok"] += lstat["ok"]
            cur["err_503"] += lstat["err_503"]
            cur["err_timeout"] += lstat["err_timeout"]
            cur["cancelled"] += lstat["cancelled"]
            cur["in_progress"] = cur["in_progress"] or lstat["in_progress"]
            cur["qps_429"] += lstat["qps_429"]
            cur["regional_rpm_429"] = cur.get("regional_rpm_429", 0) + int(lstat.get("regional_rpm_429") or 0)
            cur["zero_regional_429"] = cur.get("zero_regional_429", 0) + int(lstat.get("zero_regional_429") or 0)
            cur["bg_429"] = cur.get("bg_429", 0) + int(lstat.get("bg_429") or 0)
            cur["quota_429"] += lstat["quota_429"]
            if lstat["last_call_at"] >= cur["last_call_at"]:
                cur["last_call_at"] = lstat["last_call_at"]
                if lstat["last_error"]:
                    cur["last_error"] = lstat["last_error"]
                if lstat["last_action"]:
                    cur["last_action"] = lstat["last_action"]
            if lstat["last_429_error"]:
                cur["last_429_error"] = lstat["last_429_error"]

    model_agg: dict[str, dict] = {
        m: {
            "model": m,
            "rpd_per_key": get_model_rpd_per_key(m, cfg),
            "rpm_per_key": get_model_rpm_per_key(m, cfg),
            "limit": get_model_rpd_per_key(m, cfg) * max(1, len(keys)),
            "used": state["rpd_counts"].get(m, 0),
            "ok_used": 0,
            "transient_used": 0,
            "qps_429_used": 0,
            "regional_rpm_429_used": 0,
            "bg_429_used": 0,
            "total_sent_with_qps": state["rpd_counts"].get(m, 0),
            "available_keys": 0,
            "exhausted_keys": 0,
            "cooldown_keys": 0,
            "regional_cooldown_keys": 0,
            "strike_keys": 0,
            "in_outage": False,
            "outage_remaining_s": 0,
            "outage_strikes": 0,
            "outage_until_iso": "",
        }
        for m in models_chain
    }

    keys_rows: list[dict] = []
    for idx, k in enumerate(keys, start=1):
        k_pair_max_ts = max(
            (ts for (pk, _), ts in pair_cooldown.items() if pk == k),
            default=0.0,
        )
        row_cd_rem = max(0, int(round(max(k_pair_max_ts, key_cooldown.get(k, 0.0)) - now)))
        k_models: dict[str, dict] = {}
        k_total_used = 0
        k_total_ok = 0
        k_total_tr = 0
        k_total_qps = 0
        k_total_reg_rpm = 0
        k_total_bg_429 = 0
        k_exh_models = 0
        k_disabled_info = disabled_keys_map.get(k) or {}
        k_is_disabled = bool(k_disabled_info)
        k_manual_info = manual_locked_keys_map.get(k) or {}
        k_is_manual_locked = bool(k_manual_info)
        k_manual_perm = (not bool(k_manual_info.get("cycle_date"))) if k_is_manual_locked else False
        k_zero_quota_models = 0

        for m in models_chain:
            pair = (k, m)
            rpd_lim = model_agg[m]["rpd_per_key"]
            lstat = by_pair_log.get(pair) or {}
            saved = key_rpd_saved.get(pair) or {}

            ok_used = max(int(lstat.get("ok") or 0), int(saved.get("ok") or 0))
            err_503_used = int(lstat.get("err_503") or 0)
            err_to_used = int(lstat.get("err_timeout") or 0)
            cancelled_used = int(lstat.get("cancelled") or 0)
            tr_used = max(err_503_used + err_to_used + cancelled_used, int(saved.get("transient") or 0))
            total_used = max(int(lstat.get("total") or 0), int(saved.get("total") or 0), ok_used + tr_used)

            pair_manual_info = manual_locked_pairs_map.get(pair) or {}
            pair_is_manual = bool(pair_manual_info)
            is_exh = (pair in exhausted_pairs) or k_is_disabled or k_is_manual_locked or pair_is_manual
            strikes = int(strikes_429.get(pair) or 0)
            meta = exhausted_meta.get(pair) or {}
            reason_code = str(meta.get("reason") or "")
            reason_err = str(meta.get("error") or "")
            disabled_kind = str(
                meta.get("disabled_kind")
                or k_disabled_info.get("kind")
                or ("invalid_key" if reason_code == "invalid_key" else "")
            )
            if k_is_disabled:
                reason_code = "invalid_key"
                if not reason_err:
                    reason_err = str(k_disabled_info.get("error") or "")
            elif k_is_manual_locked:
                reason_code = "manual_key"
                if not reason_err:
                    reason_err = str(k_manual_info.get("note") or "")
            elif pair_is_manual:
                reason_code = "manual_pair"
                if not reason_err:
                    reason_err = str(pair_manual_info.get("note") or "")

            if is_exh and not reason_code:
                last_act = str(lstat.get("last_action") or "")
                last_429 = str(lstat.get("last_429_error") or "")
                if last_act == "invalid_key":
                    reason_code = "invalid_key"
                    reason_err = reason_err or str(lstat.get("last_error") or "")
                elif last_429:
                    low429 = last_429.lower()
                    if any(t in low429 for t in ("per day", "per_day", "perday", "daily", "rpd", "limit: 0")):
                        reason_code = "429_daily"
                    elif _is_transient_processing_429(low429):
                        reason_code = "429_bg_3x"
                    elif any(t in low429 for t in ("per minute", "per_minute", "perminute", "rpm", "tpm")):
                        reason_code = "429_rpm_3x"
                    else:
                        reason_code = "429_project_3x"
                    reason_err = reason_err or last_429
                else:
                    reason_code = "legacy"

            pair_cd_ts = pair_cooldown.get(pair, 0.0)
            if pair_cd_ts > now:
                cd_ts = pair_cd_ts
                explicit_cd_reason = pair_cooldown_reasons.get(pair) or ""
            elif key_cooldown.get(k, 0.0) > now:
                cd_ts = key_cooldown.get(k, 0.0)
                explicit_cd_reason = key_cooldown_reasons.get(k) or ""
            else:
                cd_ts = 0.0
                explicit_cd_reason = ""
            cd_rem = max(0, int(round(cd_ts - now)))

            cell_manual_locked = (not k_is_disabled) and (
                k_is_manual_locked or pair_is_manual or reason_code in ("manual_key", "manual_pair")
            )
            cell_manual_perm = (
                k_manual_perm
                if reason_code == "manual_key"
                else (not bool(pair_manual_info.get("cycle_date")) if pair_is_manual else bool(meta.get("manual_permanent", False)))
            )

            if is_exh:
                k_exh_models += 1
                model_agg[m]["exhausted_keys"] += 1
                if reason_code == "invalid_key":
                    st_code = "invalid_key"
                    if disabled_kind == "suspended_sa":
                        st_vi = "Bị khóa/vô hiệu hóa (401)"
                    elif disabled_kind == "suspended_project":
                        st_vi = "Project bị ngưng (403)"
                    elif disabled_kind == "persistent_zero_quota":
                        st_vi = "Quota = 0 kéo dài"
                    else:
                        st_vi = "Key lỗi (401/403)"
                elif reason_code == "manual_key":
                    st_code = "manual_locked"
                    st_vi = "Khóa tay (cả key)" if cell_manual_perm else "Khóa tay hôm nay"
                elif reason_code == "manual_pair":
                    st_code = "manual_locked"
                    st_vi = "Khóa tay (hẳn)" if cell_manual_perm else "Khóa tay hôm nay"
                else:
                    st_code = "exhausted"
                    if reason_code == "429_zero_quota":
                        st_vi = "Quota vùng = 0 (Warned)"
                    elif reason_code == "local_ok_rpd":
                        st_vi = "Đủ RPD OK"
                    else:
                        st_vi = "Hết RPD"
            elif cd_rem > 0:
                model_agg[m]["available_keys"] += 1
                model_agg[m]["cooldown_keys"] += 1
                if explicit_cd_reason:
                    is_reg_cd = explicit_cd_reason == "regional_rpm"
                else:
                    is_reg_cd = (
                        str(lstat.get("last_action") or "") == "cooldown_regional_rpm"
                        or _is_regional_rpm_429(str(lstat.get("last_error") or "").lower())
                    )
                if is_reg_cd:
                    model_agg[m]["regional_cooldown_keys"] += 1
                    st_code = "cooldown_regional_rpm"
                    st_vi = f"RPM vùng ({cd_rem}s)"
                elif explicit_cd_reason == "bg_overload":
                    st_code = "cooldown_bg_overload"
                    st_vi = f"429 nền ({cd_rem}s)"
                else:
                    st_code = "cooldown"
                    st_vi = f"Cooldown ({cd_rem}s)"
            elif strikes > 0:
                model_agg[m]["available_keys"] += 1
                model_agg[m]["strike_keys"] += 1
                st_code = "warning_429"
                st_vi = f"Cảnh báo 429 ({strikes}/3)"
            else:
                model_agg[m]["available_keys"] += 1
                st_code = "available"
                st_vi = "Còn RPD"

            qps_count = max(int(lstat.get("qps_429") or 0), int(saved.get("qps") or 0))
            reg_rpm_count = max(int(lstat.get("regional_rpm_429") or 0), int(saved.get("regional_rpm") or 0))
            zero_reg_log_count = int(lstat.get("zero_regional_429") or 0)
            bg_429_count = max(int(lstat.get("bg_429") or 0), int(saved.get("bg_429") or 0))
            zero_reg_streak = int(zero_regional_streaks.get(pair) or 0)
            last_err_low = str(lstat.get("last_429_error") or lstat.get("last_error") or reason_err or "").lower()
            zero_quota_suspected = bool(
                reason_code == "429_zero_quota"
                or (
                    not is_exh
                    and ok_used == 0
                    and (
                        zero_reg_streak >= 3
                        or zero_reg_log_count >= 3
                        or (reg_rpm_count >= 5 and _is_zero_quota_limit_token(last_err_low))
                    )
                )
            )
            if zero_quota_suspected:
                k_zero_quota_models += 1
            k_total_used += total_used
            k_total_ok += ok_used
            k_total_tr += tr_used
            k_total_qps += qps_count
            k_total_reg_rpm += reg_rpm_count
            k_total_bg_429 += bg_429_count
            model_agg[m]["ok_used"] += ok_used
            model_agg[m]["transient_used"] += tr_used
            model_agg[m]["qps_429_used"] += qps_count
            model_agg[m]["regional_rpm_429_used"] += reg_rpm_count
            model_agg[m]["bg_429_used"] += bg_429_count

            cell_reason_vi = (
                _DISABLED_KIND_VI.get(disabled_kind, _EXHAUSTED_REASON_VI.get(reason_code, ""))
                if (is_exh and reason_code == "invalid_key")
                else (_EXHAUSTED_REASON_VI.get(reason_code, "") if is_exh else "")
            )

            k_models[m] = {
                "model": m,
                "status": st_code,
                "status_vi": st_vi,
                "exhausted": is_exh,
                "disabled": k_is_disabled,
                "disabled_kind": disabled_kind if is_exh and reason_code == "invalid_key" else "",
                "manual_locked": cell_manual_locked,
                "manual_lock_scope": (
                    "key" if reason_code == "manual_key" else ("pair" if reason_code == "manual_pair" else "")
                ),
                "manual_lock_permanent": cell_manual_perm if cell_manual_locked else False,
                "rpd_limit": rpd_lim,
                "used": total_used,
                "ok_used": ok_used,
                "transient_used": tr_used,
                "err_503_used": err_503_used,
                "err_timeout_used": err_to_used,
                "cancelled_used": cancelled_used,
                "remaining_est": max(0, rpd_lim - total_used),
                "remaining_ok_est": max(0, rpd_lim - ok_used),
                "strikes_429": strikes,
                "qps_429_count": qps_count,
                "regional_rpm_429_count": reg_rpm_count,
                "zero_regional_streak": zero_reg_streak,
                "zero_quota_suspected": zero_quota_suspected,
                "bg_429_count": bg_429_count,
                "total_sent_with_qps": total_used + qps_count,
                "quota_429_count": int(lstat.get("quota_429") or 0),
                "cooldown_remaining_s": cd_rem,
                "reason_code": reason_code,
                "reason_vi": cell_reason_vi,
                "last_error": reason_err or str(lstat.get("last_error") or ""),
                "last_call_at": str(
                    meta.get("at")
                    or lstat.get("last_call_at")
                    or k_disabled_info.get("detected_at")
                    or k_manual_info.get("locked_at")
                    or pair_manual_info.get("locked_at")
                    or ""
                ),
                "in_progress": bool(lstat.get("in_progress", False)),
            }

        row_disabled_kind = str(k_disabled_info.get("kind") or "")
        row_zero_suspected = bool(
            not k_is_disabled
            and k_total_ok == 0
            and (k_zero_quota_models >= 2 or (k_zero_quota_models >= 1 and k_total_reg_rpm >= 5))
        )
        keys_rows.append({
            "index": idx,
            "key_id": _safe_key_id(k),
            "key_tail": k[-4:] if len(k) > 6 else "***",
            "key_label": _format_key_label(idx, k),
            "disabled": k_is_disabled,
            "disabled_kind": row_disabled_kind,
            "disabled_kind_vi": _DISABLED_KIND_VI.get(row_disabled_kind, "") if k_is_disabled else "",
            "disabled_at": str(k_disabled_info.get("detected_at") or ""),
            "disabled_error": str(k_disabled_info.get("error") or ""),
            "manual_locked": k_is_manual_locked,
            "manual_lock_permanent": k_manual_perm,
            "manual_locked_at": str(k_manual_info.get("locked_at") or ""),
            "manual_lock_note": str(k_manual_info.get("note") or ""),
            "zero_quota_suspected": row_zero_suspected,
            "cooldown_remaining_s": row_cd_rem,
            "total_used": k_total_used,
            "total_ok_used": k_total_ok,
            "total_transient_used": k_total_tr,
            "total_qps_429": k_total_qps,
            "total_regional_rpm_429": k_total_reg_rpm,
            "total_bg_429": k_total_bg_429,
            "total_sent_with_qps": k_total_used + k_total_qps,
            "exhausted_models": k_exh_models,
            "models": k_models,
        })

    # Đồng bộ ok_used/transient_used/qps_429_used/regional_rpm_429_used/bg_429_used ở tầng model với log_details khi chưa khớp hoàn toàn
    log_ok_m = state["log_details"]["by_model_ok"]
    log_tr_m = state["log_details"]["by_model_transient"]
    log_qps_m = state["log_details"].get("by_model_qps") or {}
    log_reg_m = state["log_details"].get("by_model_regional_rpm") or {}
    log_bg_m = state["log_details"].get("by_model_bg_429") or {}
    model_outages_summary: list[dict] = []
    for m in models_chain:
        agg = model_agg[m]
        agg["ok_used"] = max(agg["ok_used"], int(log_ok_m.get(m, 0)))
        agg["transient_used"] = max(agg["transient_used"], int(log_tr_m.get(m, 0)))
        agg["used"] = max(agg["used"], agg["ok_used"] + agg["transient_used"])
        agg["qps_429_used"] = max(agg["qps_429_used"], int(log_qps_m.get(m, 0)))
        agg["regional_rpm_429_used"] = max(agg["regional_rpm_429_used"], int(log_reg_m.get(m, 0)))
        agg["bg_429_used"] = max(agg["bg_429_used"], int(log_bg_m.get(m, 0)))
        agg["total_sent_with_qps"] = agg["used"] + agg["qps_429_used"]
        mo = model_outages.get(m)
        if mo and float(mo.get("until") or 0.0) > now:
            until_ts = float(mo["until"])
            rem_s = max(1, int(round(until_ts - now)))
            strikes_o = max(1, int(mo.get("strikes") or 1))
            until_iso = datetime.fromtimestamp(until_ts).isoformat(timespec="seconds")
            agg["in_outage"] = True
            agg["outage_remaining_s"] = rem_s
            agg["outage_strikes"] = strikes_o
            agg["outage_until_iso"] = until_iso
            model_outages_summary.append({
                "model": m,
                "remaining_s": rem_s,
                "strikes": strikes_o,
                "until_iso": until_iso,
            })

    disabled_keys_summary = [
        {
            "index": r["index"],
            "key_id": r["key_id"],
            "key_label": r["key_label"],
            "key_tail": r["key_tail"],
            "kind": r["disabled_kind"],
            "kind_vi": r["disabled_kind_vi"],
            "detected_at": r["disabled_at"],
            "error": r["disabled_error"],
        }
        for r in keys_rows
        if r["disabled"]
    ]
    manual_locked_keys_summary = [
        {
            "index": r["index"],
            "key_id": r["key_id"],
            "key_label": r["key_label"],
            "key_tail": r["key_tail"],
            "permanent": r["manual_lock_permanent"],
            "locked_at": r["manual_locked_at"],
            "note": r["manual_lock_note"],
        }
        for r in keys_rows
        if r["manual_locked"]
    ]
    manual_locked_pairs_summary = [
        {
            "index": r["index"],
            "key_id": r["key_id"],
            "key_label": r["key_label"],
            "model": m,
            "permanent": bool(c.get("manual_lock_permanent")),
            "note": str(c.get("last_error") or ""),
            "locked_at": str(c.get("last_call_at") or ""),
        }
        for r in keys_rows
        for m, c in (r.get("models") or {}).items()
        if not r["manual_locked"] and c.get("manual_locked") and c.get("manual_lock_scope") == "pair"
    ]
    inactive_key_ids = {r["key_id"] for r in keys_rows if r["disabled"] or r["manual_locked"]}
    zero_quota_keys_summary = [
        {
            "index": r["index"],
            "key_id": r["key_id"],
            "key_label": r["key_label"],
            "key_tail": r["key_tail"],
            "total_regional_rpm_429": r["total_regional_rpm_429"],
        }
        for r in keys_rows
        if r["zero_quota_suspected"]
    ]

    g_cfg = cfg.get("gemini") or {}
    safety_mode = str(g_cfg.get("key_selection_strategy") or "round_robin").strip().lower()
    if safety_mode not in ("sticky", "round_robin"):
        safety_mode = "sticky"
    try:
        max_rec_keys = max(1, int(g_cfg.get("max_recommended_keys", 3)))
    except (TypeError, ValueError):
        max_rec_keys = 3
    active_key_count = max(0, len(keys) - len(inactive_key_ids))
    total_ok_all = sum(int(model_agg[m].get("ok_used") or 0) for m in models_chain)
    total_tr_all = sum(int(model_agg[m].get("transient_used") or 0) for m in models_chain)
    total_qps_all = sum(int(model_agg[m].get("qps_429_used") or 0) for m in models_chain)
    total_reg_all = sum(int(model_agg[m].get("regional_rpm_429_used") or 0) for m in models_chain)
    total_bg_all = sum(int(model_agg[m].get("bg_429_used") or 0) for m in models_chain)
    total_attempts_all = total_ok_all + total_tr_all + total_qps_all + total_reg_all + total_bg_all
    cycle_error_rate_pct = (
        round(((total_attempts_all - total_ok_all) / total_attempts_all) * 100.0, 1)
        if total_attempts_all > 0
        else 0.0
    )
    anti_sweep_info = (
        live_client.get_anti_sweep_status()
        if (live_client is not None and hasattr(live_client, "get_anti_sweep_status"))
        else {"tripped": False, "reason": "", "tripped_at": "", "affected_keys_count": 0}
    )

    return {
        "cycle_date": today,
        "reset_time_vi": "15:00 giờ VN (00:00 Pacific Time)",
        "next_reset_local": _get_next_quota_reset_local_str(today),
        "key_count": len(keys),
        "active_key_count": active_key_count,
        "safety_mode": safety_mode,
        "hop_key_on_transient": bool(g_cfg.get("hop_key_on_transient", safety_mode != "sticky")),
        "max_recommended_keys": max_rec_keys,
        "too_many_keys_warning": active_key_count > max_rec_keys,
        "cycle_ok_total": total_ok_all,
        "cycle_attempts_total": total_attempts_all,
        "cycle_error_rate_pct": cycle_error_rate_pct,
        "anti_sweep": anti_sweep_info,
        "disabled_keys_count": len(disabled_keys_summary),
        "disabled_keys": disabled_keys_summary,
        "manual_locked_keys_count": len(manual_locked_keys_summary),
        "manual_locked_keys": manual_locked_keys_summary,
        "manual_locked_pairs_count": len(manual_locked_pairs_summary),
        "manual_locked_pairs": manual_locked_pairs_summary,
        "zero_quota_suspected_count": len(zero_quota_keys_summary),
        "zero_quota_keys": zero_quota_keys_summary,
        "model_outages": model_outages_summary,
        "models": [model_agg[m] for m in models_chain],
        "keys": keys_rows,
    }


def unlock_quota_on_disk(
    cfg: dict,
    api_keys: list[str] | None = None,
    *,
    key: str | None = None,
    model: str | None = None,
    include_disabled: bool = False,
    include_manual: bool = False,
) -> int:
    """Mở khóa trạng thái hết RPD / strikes_429 / cooldown trong quota_exhausted.json trên đĩa.

    Lưu ý: Khi mở khóa hàng loạt (`key is None and not include_disabled`), các key bị vô hiệu hóa /
    suspended (`disabled_keys.json`, `reason == "invalid_key"`) và các key/model do người dùng tự khóa
    thủ công (`manual_locked_keys.json`, `reason in ("manual_key", "manual_pair")`) được giữ nguyên
    cách ly để tránh bắn lại vào Google ngoài ý muốn. Chỉ khi chỉ định đích danh `key` hoặc truyền
    `include_disabled=True` / `include_manual=True` mới mở khóa các mục tương ứng.
    """
    import os
    import tomtat.llm as _llm_pkg

    if api_keys is None:
        from ..config import get_api_keys
        api_keys = get_api_keys()

    work_path = cfg.work_dir if hasattr(cfg, "work_dir") else Path((cfg.get("paths") or {}).get("work", "work"))
    work_p = Path(work_path)
    quota_file = work_p / "quota_exhausted.json"
    today = _llm_pkg._get_quota_cycle_date()
    unlocked = 0
    allow_unlock_disabled = bool(include_disabled or key is not None)
    allow_unlock_manual = bool(include_manual or key is not None)

    with _QUOTA_FILE_LOCK:
        disabled_map = _load_disabled_keys_unlocked(work_p)
        if allow_unlock_disabled and disabled_map:
            if key is not None and model is None:
                if disabled_map.pop(key, None) is not None:
                    unlocked += 1
                    _save_disabled_keys_unlocked(work_p, disabled_map)
            elif key is None and include_disabled:
                unlocked += len(disabled_map)
                disabled_map.clear()
                _save_disabled_keys_unlocked(work_p, disabled_map)
            elif key is not None and model is not None:
                if disabled_map.pop(key, None) is not None:
                    unlocked += 1
                    _save_disabled_keys_unlocked(work_p, disabled_map)

        ml_keys_map, ml_pairs_map, pruned_ml = _load_manual_locked_keys_unlocked(work_p, cycle_date=today)
        if allow_unlock_manual and (ml_keys_map or ml_pairs_map):
            ml_removed = _remove_manual_locks_unlocked(ml_keys_map, ml_pairs_map, key=key, model=model)
            if ml_removed > 0 or pruned_ml:
                _save_manual_locked_keys_unlocked(work_p, ml_keys_map, ml_pairs_map)
            unlocked += ml_removed
        elif pruned_ml:
            _save_manual_locked_keys_unlocked(work_p, ml_keys_map, ml_pairs_map)

        if not quota_file.exists():
            return unlocked
        try:
            data = json.loads(quota_file.read_text(encoding="utf-8"))
        except Exception:
            return unlocked
        if data.get("date") != today:
            return unlocked

        def _matches(k_val: str | None, m_val: str | None) -> bool:
            k_ok = (key is None) or (k_val == key)
            m_ok = (model is None) or (m_val == model)
            return k_ok and m_ok

        meta_by_pair: dict[tuple[str, str], dict] = {}
        for item in data.get("exhausted_meta") or []:
            mk = str(item.get("key") or "")
            mm = str(item.get("model") or "")
            if mk and mm:
                meta_by_pair[(mk, mm)] = item

        def _is_preserved_disabled(k_val: str | None, m_val: str | None) -> bool:
            if not k_val:
                return False
            m_info = meta_by_pair.get((k_val, str(m_val or ""))) or {}
            rsn = m_info.get("reason")
            if k_val in ml_keys_map or (k_val, str(m_val or "")) in ml_pairs_map:
                return True
            if not allow_unlock_manual and rsn in ("manual_key", "manual_pair"):
                return True
            if allow_unlock_disabled:
                return False
            if k_val in disabled_map:
                return True
            return rsn == "invalid_key"

        new_exh = []
        for item in data.get("exhausted") or []:
            ik = item.get("key")
            im = item.get("model")
            if _matches(ik, im) and not _is_preserved_disabled(ik, im):
                unlocked += 1
            else:
                new_exh.append(item)
        data["exhausted"] = new_exh

        if "exhausted_meta" in data:
            data["exhausted_meta"] = [
                item for item in (data.get("exhausted_meta") or [])
                if not _matches(item.get("key"), item.get("model")) or _is_preserved_disabled(item.get("key"), item.get("model"))
            ]

        new_strikes = []
        for item in data.get("strikes_429") or []:
            if _matches(item.get("key"), item.get("model")):
                unlocked += 1 if not new_exh else 0
            else:
                new_strikes.append(item)
        if new_strikes:
            data["strikes_429"] = new_strikes
        else:
            data.pop("strikes_429", None)

        if "zero_regional_streaks" in data:
            new_zrs = [
                item for item in (data.get("zero_regional_streaks") or [])
                if not _matches(item.get("key"), item.get("model"))
            ]
            if new_zrs:
                data["zero_regional_streaks"] = new_zrs
            else:
                data.pop("zero_regional_streaks", None)

        if "pair_cooldown" in data:
            new_pcds = []
            for item in data.get("pair_cooldown") or []:
                if _matches(item.get("key"), item.get("model")):
                    unlocked = max(unlocked, 1)
                else:
                    new_pcds.append(item)
            if new_pcds:
                data["pair_cooldown"] = new_pcds
            else:
                data.pop("pair_cooldown", None)
        if "pair_cooldown_reasons" in data:
            new_prs = [
                item for item in (data.get("pair_cooldown_reasons") or [])
                if not _matches(item.get("key"), item.get("model"))
            ]
            if new_prs:
                data["pair_cooldown_reasons"] = new_prs
            else:
                data.pop("pair_cooldown_reasons", None)

        if "key_cooldown" in data:
            if key is None and model is None:
                data.pop("key_cooldown", None)
                data.pop("key_cooldown_reasons", None)
            elif key is not None:
                cds = dict(data.get("key_cooldown") or {})
                if cds.pop(key, None) is not None:
                    unlocked = max(unlocked, 1)
                if cds:
                    data["key_cooldown"] = cds
                else:
                    data.pop("key_cooldown", None)
                if "key_cooldown_reasons" in data:
                    cd_rsns = dict(data.get("key_cooldown_reasons") or {})
                    cd_rsns.pop(key, None)
                    if cd_rsns:
                        data["key_cooldown_reasons"] = cd_rsns
                    else:
                        data.pop("key_cooldown_reasons", None)

        if "next_allowed_ts" in data:
            nats = [
                item for item in (data.get("next_allowed_ts") or [])
                if not _matches(item.get("key"), item.get("model"))
            ]
            if nats:
                data["next_allowed_ts"] = nats
            else:
                data.pop("next_allowed_ts", None)

        if "model_outages" in data and key is None:
            old_outages = [it for it in (data.get("model_outages") or []) if isinstance(it, dict)]
            if model is None:
                if old_outages:
                    unlocked = max(unlocked, len(old_outages))
                data.pop("model_outages", None)
            else:
                kept_outages = [it for it in old_outages if str(it.get("model") or "") != model]
                if len(kept_outages) < len(old_outages):
                    unlocked = max(unlocked, 1)
                if kept_outages:
                    data["model_outages"] = kept_outages
                else:
                    data.pop("model_outages", None)

        tmp = quota_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, quota_file)

    return unlocked


class LLMError(Exception):
    """Lỗi gọi model (đã hết số lần thử hoặc lỗi không thể thử lại)."""


class LLMAntiSweepError(LLMError):
    """Cầu dao khẩn cấp kích hoạt khi phát hiện nhiều key liên tiếp bị khóa/hạ quota về 0."""


class LLMAllModelsOutageError(LLMError):
    """Toàn bộ model khả dụng trong chuỗi hiện đều đang tạm nghỉ hạ nhiệt sau lỗi 503."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: float = 0.0,
        outage_models: list[str] | None = None,
    ):
        super().__init__(message)
        self.retry_after_s = max(0.0, float(retry_after_s or 0.0))
        self.outage_models = list(outage_models or [])


class LLMCancelledError(Exception):
    """Tiến trình gọi AI bị hủy theo yêu cầu dừng của người dùng."""


_CANCEL_TLS = threading.local()


def get_active_cancel_event() -> threading.Event | None:
    """Trả về Event hủy đang gắn với luồng hiện tại (nếu có)."""
    return getattr(_CANCEL_TLS, "event", None)


def check_not_cancelled(cancel_event: threading.Event | None = None) -> None:
    """Ném LLMCancelledError ngay nếu người dùng đã yêu cầu dừng."""
    ev = cancel_event if cancel_event is not None else get_active_cancel_event()
    if ev is not None and ev.is_set():
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")


@contextlib.contextmanager
def bind_cancel_event(cancel_event: threading.Event | None):
    """Gắn cancel_event vào ngữ cảnh luồng hiện tại trong khối `with`."""
    prev = getattr(_CANCEL_TLS, "event", None)
    _CANCEL_TLS.event = cancel_event
    try:
        yield
    finally:
        _CANCEL_TLS.event = prev


_MODEL_OVERRIDE_TLS = threading.local()


def normalize_model_override(model: str | None) -> str | None:
    """Chuẩn hóa tên model khóa cứng: chuỗi rỗng hoặc 'auto' -> None (chế độ tự động)."""
    if not isinstance(model, str):
        return None
    s = model.strip()
    if not s or s.lower() == "auto":
        return None
    return s


def get_active_model_override() -> str | None:
    """Trả về tên model khóa cứng đang gắn với luồng hiện tại (nếu có)."""
    return normalize_model_override(getattr(_MODEL_OVERRIDE_TLS, "model", None))


@contextlib.contextmanager
def bind_model_override(model: str | None):
    """Gắn model khóa cứng vào ngữ cảnh luồng hiện tại trong khối `with` (an toàn đa luồng)."""
    prev = getattr(_MODEL_OVERRIDE_TLS, "model", None)
    _MODEL_OVERRIDE_TLS.model = normalize_model_override(model)
    try:
        yield
    finally:
        _MODEL_OVERRIDE_TLS.model = prev


def sleep_with_cancel(seconds: float, cancel_event: threading.Event | None = None) -> None:
    """Ngủ có thể ngắt ngay lập tức khi cancel_event được kích hoạt."""
    ev = cancel_event if cancel_event is not None else get_active_cancel_event()
    if seconds <= 0:
        check_not_cancelled(ev)
        return
    if ev is None:
        time.sleep(seconds)
        return
    if ev.wait(timeout=seconds):
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")


@dataclass
class LLMResult:
    data: dict
    text: str
    usage: dict = field(default_factory=dict)
    duration_s: float = 0.0
    model: str = ""
    missing_reasoning: bool = False
    missing_reasoning_warning: str = ""


def _status_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "status"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(exc, "response", None)
    v = getattr(resp, "status_code", None)
    return v if isinstance(v, int) else None


def _is_timeout_error(
    exc: BaseException | None,
    err_lower: str = "",
    status_code: int | None = None,
) -> bool:
    """Nhận diện mọi biến thể lỗi quá thời gian chờ (APITimeoutError, httpx TimeoutException, 408/504, ContinuationTimeoutError)."""
    if status_code in (408, 504):
        return True
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, TimeoutError):
            return True
        name = type(cur).__name__.lower()
        if "timeout" in name:
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    low = (err_lower or (str(exc) if exc is not None else "")).lower()
    return any(tok in low for tok in (
        "timed out",
        "request timed out",
        "readtimeout",
        "connecttimeout",
        "writetimeout",
        "pooltimeout",
        "apitimeouterror",
        "continuationtimeout",
        "deadline_exceeded",
        "deadline exceeded",
        "deadline expired",
        "gateway timeout",
    ))


def _is_server_deadline_exceeded(
    exc: BaseException | None,
    err_lower: str = "",
    status_code: int | None = None,
) -> bool:
    """Nhận diện lỗi hết thời gian chờ phía máy chủ Google (HTTP 504 / deadline_exceeded / gateway timeout)."""
    if status_code == 504:
        return True
    low = (err_lower or (str(exc) if exc is not None else "")).lower()
    return any(tok in low for tok in (
        "error code: 504",
        "deadline_exceeded",
        "deadline exceeded",
        "deadline expired",
        "gateway timeout",
    ))


def _is_connection_error(exc: BaseException | None, err_lower: str = "") -> bool:
    """Nhận diện lỗi rớt/kẹt kết nối HTTP (không phải timeout) để làm mới client pool."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ConnectionError):
            return True
        name = type(cur).__name__.lower()
        if any(k in name for k in ("connection", "connecterror", "readerror", "remoteprotocol", "noresponse")):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    low = (err_lower or (str(exc) if exc is not None else "")).lower()
    return any(tok in low for tok in ("connection error", "remoteprotocol", "server disconnected", "broken pipe"))


def _is_503_overload_error(
    exc: BaseException | None,
    err_lower: str = "",
    status_code: int | None = None,
) -> bool:
    """Nhận diện lỗi 503 quá tải máy chủ Google (high demand / service_unavailable / overloaded — vẫn tốn RPD)."""
    if status_code == 503:
        return True
    if status_code in (400, 401, 402, 403, 404, 429):
        return False
    low = (err_lower or (str(exc) if exc is not None else "")).lower()
    if not low:
        return False
    if any(tok in low for tok in ("429", "too_many_requests", "resource_exhausted", "quota exceeded")):
        return False
    return any(tok in low for tok in (
        "error code: 503",
        "503 ",
        " 503",
        "service_unavailable",
        "service unavailable",
        "high demand",
        "overloaded",
        "temporarily unavailable",
        "currently experiencing high demand",
    ))


def is_transient(exc: BaseException) -> bool:
    st = _status_of(exc)
    if st is not None:
        return st in TRANSIENT_STATUS
    if _is_timeout_error(exc) or _is_connection_error(exc):
        return True
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        c_st = _status_of(cur)
        if c_st is not None:
            return c_st in TRANSIENT_STATUS
        name = type(cur).__name__.lower()
        if any(k in name for k in ("timeout", "connection", "connect", "network", "remoteprotocol",
                                   "readerror", "noresponse", "ratelimit", "unavailable")):
            return True
        if isinstance(cur, (TimeoutError, ConnectionError)):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _redact(text: str, secret: str | list[str] | None) -> str:
    if not text or not secret:
        return text
    secrets = [secret] if isinstance(secret, str) else secret
    for s in secrets:
        if s and isinstance(s, str):
            text = text.replace(s, "***")
    return text


def write_log(
    log_dir: Path | None,
    record: dict,
    secret: str | list[str] | None = None,
    *,
    log_path: Path | None = None,
) -> Path | None:
    if not log_dir and not log_path:
        return None
    import os

    if log_path is None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        net_try = record.get("net_try", 0)
        suffix = f"_t{net_try}" if net_try else ""
        name = f"{ts}_{record.get('step', 'call')}_{record.get('attempt', 0)}{suffix}.json"
        log_path = log_dir / name
    else:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)

    body = _redact(json.dumps(record, ensure_ascii=False, indent=1, default=str), secret)
    tmp = log_path.with_name(f".{log_path.name}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, log_path)
    except Exception:
        try:
            log_path.write_text(body, encoding="utf-8")
        except Exception:
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    return log_path


def _parse_json(text: str) -> dict:
    import re
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    return json.loads(t)


def _effective_semaphore_limit(
    cfg: dict | None,
    scaling: dict,
    *,
    requested_workers: int | None = None,
) -> int:
    """Tính số slot semaphore gọi API đồng thời, đảm bảo đủ chỗ khi chạy song song label + extract."""
    base_limit = max(1, int(scaling.get("max_concurrent_calls") or 1))
    eff_workers = max(int(scaling.get("recommended_workers") or 1), int(requested_workers or 0))
    if cfg and cfg.get("parallel_label_extract", True):
        return max(base_limit, eff_workers * 2)
    return base_limit


class BaseClient:
    model = "base"
    _semaphore: threading.Semaphore | None = None
    _sem_limit: int = 0
    _sem_lock: threading.Lock = threading.Lock()

    def __init__(self, cfg: dict):
        self.cfg = cfg
        from ..config import get_pool_scaling
        scaling = get_pool_scaling(cfg)
        limit = _effective_semaphore_limit(cfg, scaling)
        with BaseClient._sem_lock:
            if BaseClient._semaphore is None or BaseClient._sem_limit != limit:
                BaseClient._semaphore = threading.Semaphore(limit)
                BaseClient._sem_limit = limit

    @classmethod
    def ensure_concurrency_limit(cls, min_limit: int) -> None:
        """Đảm bảo semaphore toàn cục cho phép ít nhất `min_limit` luồng gọi API song song."""
        with cls._sem_lock:
            if cls._semaphore is None or min_limit > cls._sem_limit:
                cls._semaphore = threading.Semaphore(min_limit)
                cls._sem_limit = min_limit

    def generate_json(self, step: str, system: str, prompt: str, schema: dict, *,
                      log_dir: Path | None = None, attempt: int = 0,
                      context: dict | None = None) -> LLMResult:
        raise NotImplementedError

    async def generate_json_async(
        self,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        *,
        log_dir: Path | None = None,
        attempt: int = 0,
        context: dict | None = None,
    ) -> LLMResult:
        """Gọi model bất đồng bộ (asyncio) không chặn event loop."""
        import asyncio

        return await asyncio.to_thread(
            self.generate_json,
            step=step,
            system=system,
            prompt=prompt,
            schema=schema,
            log_dir=log_dir,
            attempt=attempt,
            context=context,
        )

    async def generate_json_batch_async(self, calls: list[dict], max_concurrency: int = 4) -> list[LLMResult]:
        """Gọi model bất đồng bộ hàng loạt bằng asyncio.gather + asyncio.Semaphore."""
        import asyncio

        if not calls:
            return []
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def _run_one(c: dict) -> LLMResult:
            async with sem:
                return await self.generate_json_async(
                    step=c["step"],
                    system=c["system"],
                    prompt=c["prompt"],
                    schema=c["schema"],
                    log_dir=c.get("log_dir"),
                    attempt=c.get("attempt", 0),
                    context=c.get("context"),
                )

        return list(await asyncio.gather(*(_run_one(c) for c in calls)))

    def generate_json_batch(self, calls: list[dict], max_workers: int = 4) -> list[LLMResult]:
        """Gọi model đồng thời cho nhiều yêu cầu bằng ThreadPoolExecutor."""
        from concurrent.futures import ThreadPoolExecutor
        if not calls:
            return []
        workers = min(max_workers, max(1, len(calls)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    self.generate_json,
                    step=c["step"],
                    system=c["system"],
                    prompt=c["prompt"],
                    schema=c["schema"],
                    log_dir=c.get("log_dir"),
                    attempt=c.get("attempt", 0),
                    context=c.get("context"),
                )
                for c in calls
            ]
            return [f.result() for f in futures]
