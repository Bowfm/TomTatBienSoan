"""Quét, phân loại và đối soát log chu kỳ RPD/RPM từ `work/*/logs/*.json`."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime
from pathlib import Path

from . import base as _base
from .base import _RPM_WINDOW_S, _is_connection_error, _is_timeout_error

_KEY_LABEL_RE = re.compile(r"#(\d+)\s*\(\.\.\.([^)\s]+)\)")
_LOG_RPD_CACHE_LOCK = threading.Lock()
_LOG_RPD_CACHE: dict[tuple[str, str], dict] = {}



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


def _safe_key_id(key: str) -> str:
    """Mã định danh an toàn (hash ngắn) cho API key dùng trong API/UI, tuyệt đối không lộ key thật."""
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:12]


def _format_key_label(index: int, key: str) -> str:
    """Nhãn hiển thị an toàn của API key: Key #<idx> (...xxxx)."""
    tail = key[-4:] if key and len(key) > 6 else "***"
    return f"Key #{index} (...{tail})"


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


def _get_cached_cycle_log_records(work_path: Path, cycle_date: str) -> list[dict]:
    """Quét nhanh thư mục work/*/logs/*.json của chu kỳ hiện tại với os.scandir và bộ nhớ đệm tăng dần.

    - Dùng chung cho cả `_reconcile_rpd_details_from_logs`, `_heal_regional_rpm_exhausted_items`
      và `_heal_qps_exhausted_items` để tránh đọc/parse lại hàng nghìn file log JSON trên mỗi request.
    """
    import os

    work_dir_str = str(work_path.resolve()) if work_path.exists() else str(work_path)
    start_prefix = __import__('tomtat.llm.quota', fromlist=['_get_quota_cycle_start_local_prefix'])._get_quota_cycle_start_local_prefix(cycle_date)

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
    now = _base.time.time()
    cutoff = now - max(1.0, float(window_s))
    start_prefix = __import__('tomtat.llm.quota', fromlist=['_get_quota_cycle_start_local_prefix'])._get_quota_cycle_start_local_prefix(cycle_date)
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
