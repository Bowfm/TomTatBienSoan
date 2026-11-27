"""GeminiClient — gọi Gemini API thật với pool nhiều API Key."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from . import base as _base
from .base import (
    BaseClient,
    LLMAllModelsOutageError,
    LLMAntiSweepError,
    LLMCancelledError,
    LLMError,
    LLMResult,
    _COOLDOWN_S,
    _QUOTA_FILE_LOCK,
    _RPM_WINDOW_S,
    _classify_permanent_key_error,
    _disabled_keys_path,
    _error_consumes_rpd,
    _format_key_label,
    _heal_qps_exhausted_items,
    _heal_regional_rpm_exhausted_items,
    _is_503_overload_error,
    _is_connection_error,
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_server_deadline_exceeded,
    _is_timeout_error,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
    _load_disabled_keys,
    _load_manual_locked_keys,
    _load_manual_locked_keys_unlocked,
    _manual_locked_keys_path,
    _match_log_key_label,
    _parse_json,
    _parse_timeout_value,
    _reconcile_recent_rpm_from_logs,
    _reconcile_rpd_details_from_logs,
    _reconcile_rpd_from_logs,
    _record_disabled_key,
    _record_zero_quota_cycle,
    _redact,
    _remove_disabled_keys,
    _remove_manual_locks_unlocked,
    _save_manual_locked_keys_unlocked,
    _status_of,
    _effective_semaphore_limit,
    bind_cancel_event,
    check_not_cancelled,
    get_active_cancel_event,
    get_active_model_override,
    get_model_min_interval_s,
    get_model_rpd_per_key,
    get_model_rpm_per_key,
    get_model_timeout_s,
    is_transient,
    normalize_model_override,
    sleep_with_cancel,
    write_log,
)

_UNSET = object()
_REAL_TIME_SLEEP = time.sleep
_RPM_WINDOW_SAFETY_S = 2.5   # Đệm an toàn trên cửa sổ 60s chống lệch đồng hồ & trễ kết nối TLS/HTTP
_MAX_CONTINUATION_HOPS = 8


def _is_lite_model(model_name: str | None) -> bool:
    """Trả True nếu model thuộc nhóm *-lite (vd gemini-3.5-flash-lite, gemini-3.1-flash-lite)."""
    return "lite" in str(model_name or "").lower()


def _supports_automatic_continuation(create_fn: object) -> bool:
    """Chỉ truyền automatic_continuation=False cho SDK thật (có tham số tường minh), tránh làm lỗi mock đơn giản."""
    if not callable(create_fn):
        return False
    try:
        sig = inspect.signature(create_fn)
    except (TypeError, ValueError):
        return False
    return "automatic_continuation" in sig.parameters


def _supports_streaming_create(create_fn: object) -> bool:
    """Trả True cho SDK thật (`automatic_continuation` trong chữ ký) hoặc mock có tham số `stream` tường minh."""
    if not callable(create_fn):
        return False
    try:
        sig = inspect.signature(create_fn)
    except (TypeError, ValueError):
        return False
    return "stream" in sig.parameters or "automatic_continuation" in sig.parameters


def _supports_streaming_get(get_fn: object) -> bool:
    """Trả True nếu `interactions.get` hỗ trợ tham số `stream` (nối lại luồng nền SSE qua `last_event_id`)."""
    if not callable(get_fn):
        return False
    try:
        sig = inspect.signature(get_fn)
    except (TypeError, ValueError):
        return False
    return "stream" in sig.parameters


def _extract_thought_delta_text(delta: object) -> str:
    """Trích nội dung text tóm tắt suy luận từ `step.delta` (`thought_summary` / `thought`) để theo dõi tiến độ."""
    if delta is None:
        return ""
    content = getattr(delta, "content", None)
    if content is not None:
        c_txt = getattr(content, "text", None)
        if isinstance(c_txt, str) and c_txt:
            return c_txt
    for attr in ("thought", "text"):
        val = getattr(delta, attr, None)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_interaction_usage(resp: object) -> dict:
    """Trích thống kê token `usage` chuẩn hóa từ đối tượng Interaction."""
    usage: dict = {}
    u = getattr(resp, "usage", None)
    if u is not None:
        for k in (
            "total_input_tokens",
            "total_output_tokens",
            "total_thought_tokens",
            "total_cached_tokens",
            "total_tokens",
        ):
            usage[k] = getattr(u, k, None)
    return usage


def _raise_failed_background_interaction(resp: object) -> None:
    """Phân tích `resp.errors` của interaction thất bại và ném `_BackgroundInteractionError` kèm `status_code`."""
    errs = getattr(resp, "errors", None) or []
    err_msgs: list[str] = []
    mapped_code: int | None = None
    for err_obj in errs:
        c = str(
            (err_obj.get("code") if isinstance(err_obj, dict) else getattr(err_obj, "code", None))
            or ""
        )
        m = str(
            (err_obj.get("message") if isinstance(err_obj, dict) else getattr(err_obj, "message", None))
            or ""
        )
        if mapped_code is None:
            mapped_code = _map_interaction_error_code(c, m)
        part = f"{c}: {m}" if (c and m) else (m or c)
        if part:
            err_msgs.append(part)
    detail = "; ".join(err_msgs) or "Background interaction failed on server."
    if mapped_code is None:
        mapped_code = 500
    raise _BackgroundInteractionError(
        f"Error code: {mapped_code} - {{'error': {{'message': {detail!r}, 'code': {str(mapped_code)!r}}}}}",
        status_code=mapped_code,
    )


def _build_stream_timeout(idle_timeout_s: float | None):
    """Tạo `httpx2.Timeout` / `httpx.Timeout` với `read=idle_timeout_s` (đặt lại đồng hồ sau mỗi chunk SSE)."""
    if idle_timeout_s is None:
        return None
    idle = max(1.0, float(idle_timeout_s))
    for mod_name in ("httpx2", "httpx"):
        try:
            mod = __import__(mod_name)
            timeout_cls = getattr(mod, "Timeout", None)
            if timeout_cls is not None:
                return timeout_cls(connect=30.0, read=idle, write=30.0, pool=30.0)
        except Exception:
            continue
    return idle


class _StreamInteractionError(Exception):
    """Lỗi trả về trong luồng SSE (`event_type='error'`) kèm mã trạng thái HTTP tương ứng."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _is_interaction_stream(obj: object) -> bool:
    """Phân biệt đối tượng SSE stream (iterable sự kiện) với đối tượng Interaction đồng bộ."""
    if obj is None or isinstance(obj, (str, bytes, dict, list, tuple)):
        return False
    # Đối tượng Interaction / SimpleNamespace thông thường có sẵn output_text hoặc status/steps
    if hasattr(obj, "output_text") or hasattr(obj, "status") or hasattr(obj, "steps"):
        return False
    return hasattr(obj, "__iter__") and callable(getattr(obj, "__iter__", None))


def _consume_stream_response(resp_or_stream: object, cancel_ev=None, *, progress_cb=None) -> object:
    """Nếu là SSE stream thì đọc từng sự kiện, kiểm tra hủy và ghép kết quả; nếu là Interaction thường thì trả nguyên."""
    if not _is_interaction_stream(resp_or_stream):
        return resp_or_stream

    text_parts: list[str] = []
    text_chars = 0
    thought_chars = 0
    cur_phase = "running"
    last_interaction = None

    def _notify(phase_name: str, *, force: bool = False) -> None:
        if callable(progress_cb):
            try:
                progress_cb(
                    {
                        "stream": True,
                        "stream_phase": phase_name,
                        "stream_text_chars": text_chars,
                        "stream_thought_chars": thought_chars,
                        "stream_reconnects": 0,
                    },
                    force=force,
                )
            except Exception:
                pass

    try:
        for ev in resp_or_stream:
            check_not_cancelled(cancel_ev)
            ev_type = str(getattr(ev, "event_type", "") or "").lower()
            if ev_type == "error":
                err_obj = getattr(ev, "error", None)
                err_code = str(getattr(err_obj, "code", "") or "")
                err_msg = str(getattr(err_obj, "message", "") or str(err_obj or "Stream error"))
                sc = _map_interaction_error_code(err_code, err_msg)
                raise _StreamInteractionError(f"Stream error ({err_code or sc}): {err_msg}", status_code=sc)
            if ev_type == "step.start":
                step_obj = getattr(ev, "step", None)
                s_type = str(getattr(step_obj, "type", "") or "").lower()
                if s_type == "thought" and cur_phase != "thinking":
                    cur_phase = "thinking"
                    _notify("thinking", force=True)
                elif s_type == "model_output" and cur_phase != "writing":
                    cur_phase = "writing"
                    _notify("writing", force=True)
            elif ev_type == "step.delta":
                delta = getattr(ev, "delta", None)
                if delta is not None:
                    d_type = str(getattr(delta, "type", "") or "").lower()
                    if d_type == "text" or (not d_type and hasattr(delta, "text")):
                        chunk = getattr(delta, "text", None)
                        if isinstance(chunk, str) and chunk:
                            text_parts.append(chunk)
                            text_chars += len(chunk)
                            phase_changed = cur_phase != "writing"
                            cur_phase = "writing"
                            _notify("writing", force=phase_changed)
                    elif d_type in ("thought", "thought_summary", "thought_signature"):
                        t_txt = _extract_thought_delta_text(delta)
                        if t_txt:
                            thought_chars += len(t_txt)
                        if cur_phase != "writing":
                            phase_changed = cur_phase != "thinking"
                            cur_phase = "thinking"
                            _notify("thinking", force=phase_changed)
            elif ev_type in ("interaction.completed", "interaction.status_update", "interaction.created"):
                inter = getattr(ev, "interaction", None)
                if inter is not None:
                    last_interaction = inter
    finally:
        close_fn = getattr(resp_or_stream, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    merged_text = "".join(text_parts)
    if not merged_text and last_interaction is not None:
        merged_text = _extract_interaction_text(last_interaction)
    status = getattr(last_interaction, "status", None) if last_interaction is not None else None
    if not status and merged_text:
        status = "completed"
    return SimpleNamespace(
        id=getattr(last_interaction, "id", None) if last_interaction is not None else None,
        output_text=merged_text,
        usage=getattr(last_interaction, "usage", None) if last_interaction is not None else None,
        status=status,
        continuation_token=getattr(last_interaction, "continuation_token", None) if last_interaction is not None else None,
        continuation_ids=_extract_continuation_ids(last_interaction) if last_interaction is not None else [],
        steps=getattr(last_interaction, "steps", None) if last_interaction is not None else None,
    )


def _extract_continuation_ids(obj: object) -> list[str]:
    """Lấy danh sách continuation_ids từ response hoặc ContinuationInterruptedError (nếu có)."""
    raw = getattr(obj, "continuation_ids", None)
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if x]
    return []


def _merge_interaction_hops(hops: list[object]) -> object:
    """Gộp nhiều continuation hop đã gọi theo nhịp RPM thành một đối tượng Interaction hoàn chỉnh."""
    if len(hops) <= 1:
        return hops[0] if hops else None
    if isinstance(getattr(hops[-1], "steps", None), list):
        try:
            from google.genai._gaos.google_genai._interactions_continuation import merge_unary_hops
            return merge_unary_hops(hops)
        except Exception:
            pass
    final = hops[-1]
    texts = [_extract_interaction_text(h) for h in hops]
    merged_text = "".join(t for t in texts if t)
    merged_ids: list[str] = []
    for h in hops:
        c_ids = _extract_continuation_ids(h)
        if c_ids:
            for cid in c_ids:
                if cid not in merged_ids:
                    merged_ids.append(cid)
        else:
            hid = getattr(h, "id", None)
            if isinstance(hid, str) and hid and hid not in merged_ids:
                merged_ids.append(hid)
    if hasattr(final, "__dict__"):
        try:
            if merged_text:
                setattr(final, "output_text", merged_text)
            if merged_ids:
                setattr(final, "continuation_ids", merged_ids)
        except Exception:
            pass
    return final


class _BackgroundUnsupported(Exception):
    """Báo hiệu model/client không hỗ trợ background=True để fallback sang gọi đồng bộ."""


class _BackgroundInteractionError(Exception):
    """Lỗi trả về từ interaction chạy nền (mang kèm status_code tương ứng để phân loại retry)."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class _PreCallSkipped(Exception):
    """Báo hiệu cặp (key, model) vừa chuyển sang outage/slow/exhausted/cooldown mới ngay trước lúc gọi API."""

    def __init__(self, *, entered_outage: bool = False, entered_slow: bool = False):
        super().__init__("pre_call_skipped")
        self.entered_outage = entered_outage
        self.entered_slow = entered_slow


def _extract_interaction_text(resp: object) -> str:
    """Lấy text đầu ra từ Interaction (ưu tiên output_text, dự phòng ghép từ steps model_output)."""
    text = getattr(resp, "output_text", None) or ""
    if text:
        return text
    steps = getattr(resp, "steps", None) or []
    parts: list[str] = []
    for st in steps:
        if getattr(st, "type", None) != "model_output":
            continue
        for item in getattr(st, "content", None) or []:
            if getattr(item, "type", None) == "text":
                t = getattr(item, "text", None)
                if isinstance(t, str) and t:
                    parts.append(t)
    return "".join(parts)


def _map_interaction_error_code(err_code: str, err_msg: str) -> int | None:
    """Ánh xạ mã lỗi/thông điệp từ Interaction.errors sang HTTP status code tương ứng."""
    low = f"{err_code} {err_msg}".lower()
    for code in (429, 504, 503, 502, 500, 408, 404, 403, 402, 401, 400):
        if str(code) in low:
            return code
    if any(t in low for t in ("resource_exhausted", "too_many_requests", "quota", "rate_limit")):
        return 429
    if any(t in low for t in ("deadline_exceeded", "deadline exceeded", "deadline expired", "gateway timeout")):
        return 504
    if any(t in low for t in ("unavailable", "high demand", "overloaded")):
        return 503
    if any(t in low for t in ("consumer_suspended", "has been suspended", "service_disabled")):
        return 403
    if any(t in low for t in (
        "unauthenticated",
        "permission_denied",
        "not valid",
        "account_state_invalid",
        "deleted or disabled",
        "bound service account",
        "api_key_invalid",
        "key expired",
    )):
        return 401
    if any(t in low for t in ("invalid_argument", "bad_request")):
        return 400
    return 500


def _get_quota_cycle_date() -> str:
    """Delegate tới tomtat.llm._get_quota_cycle_date để monkeypatch hoạt động đúng."""
    import tomtat.llm as _llm_pkg
    return _llm_pkg._get_quota_cycle_date()


class _MirrorCooldownDict(dict):
    """Dict tương thích ngược cho `_key_cooldown`: giữ API `.get()`/`.clear()`/`.pop()` cũ nhưng đồng bộ sạch với `_pair_cooldown`."""

    def __init__(self, owner: "GeminiClient"):
        super().__init__()
        self._owner = owner

    def __setitem__(self, key: str, value: float) -> None:
        self._owner._legacy_key_cooldown_keys.add(key)
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        self._owner._legacy_key_cooldown_keys.discard(key)
        self._owner._key_cooldown_reason.pop(key, None)
        for pair in [p for p in self._owner._pair_cooldown if p[0] == key]:
            self._owner._pair_cooldown.pop(pair, None)
            self._owner._pair_cooldown_reason.pop(pair, None)
        super().__delitem__(key)

    def pop(self, key: str, *args):
        self._owner._legacy_key_cooldown_keys.discard(key)
        self._owner._key_cooldown_reason.pop(key, None)
        for pair in [p for p in self._owner._pair_cooldown if p[0] == key]:
            self._owner._pair_cooldown.pop(pair, None)
            self._owner._pair_cooldown_reason.pop(pair, None)
        return super().pop(key, *args)

    def clear(self) -> None:
        self._owner._legacy_key_cooldown_keys.clear()
        self._owner._key_cooldown_reason.clear()
        self._owner._pair_cooldown.clear()
        self._owner._pair_cooldown_reason.clear()
        super().clear()


class GeminiClient(BaseClient):
    """Client thật hỗ trợ xoay vòng nhiều API Key (Round-Robin & tự đổi key khi chạm giới hạn)."""

    def __init__(self, cfg: dict, api_key: str | list[str]):
        super().__init__(cfg)
        from google import genai  # nhập muộn để chế độ mock không cần SDK
        from google.genai._gaos.utils.retries import RetryConfig

        if isinstance(api_key, str):
            raw_keys = [api_key]
        else:
            raw_keys = list(api_key)
        self._api_keys = [k.strip() for k in raw_keys if k and k.strip()]
        if not self._api_keys:
            raise ValueError("Cần ít nhất một API Key hợp lệ.")

        self._key_index = 0
        self._key_lock = threading.RLock()
        self._client_init_lock = threading.Lock()
        self._clients: dict[str, genai.Client] = {}  # lazy init: tạo khi cần
        self._genai = genai
        self._retry_config_cls = RetryConfig
        self._exhausted: set[tuple[str, str]] = set()  # (api_key, model) đã cạn hạn mức trong ngày
        self._exhausted_meta: dict[tuple[str, str], dict] = {}  # (api_key, model) -> {reason, error, at}
        self._rpd_counts: dict[str, int] = {}          # model -> số request đã sử dụng trong ngày (kể cả 503/Timeout/JSON lỗi)
        self._key_rpd_counts: dict[tuple[str, str], int] = {}  # (key, model) -> tổng request đã gọi trong ngày
        self._key_ok_counts: dict[tuple[str, str], int] = {}   # (key, model) -> số lượt gọi thành công/có phản hồi
        self._key_transient_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt lỗi 503/timeout/hủy
        self._key_qps_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 QPS payload
        self._key_regional_rpm_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 RPM theo vùng
        self._key_bg_429_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 xử lý nền
        self._pair_cooldown: dict[tuple[str, str], float] = {}  # (key, model) -> timestamp hết cooldown (sau 429)
        self._pair_cooldown_reason: dict[tuple[str, str], str] = {}  # (key, model) -> nguyên nhân cooldown
        self._legacy_key_cooldown_keys: set[str] = set()  # các key có cooldown toàn key (legacy hoặc gán trực tiếp _key_cooldown)
        self._key_cooldown: dict[str, float] = _MirrorCooldownDict(self)  # mirror tương thích ngược theo key
        self._key_cooldown_reason: dict[str, str] = {}  # nguyên nhân cooldown toàn key (legacy)
        self._rpm_tracker: dict[str, list[float]] = {}  # key -> danh sách timestamp request gần đây (chung cho key)
        self._model_rpm_tracker: dict[tuple[str, str], list[float]] = {}  # (key, model) -> timestamps request gần đây
        self._next_allowed_ts: dict[tuple[str, str], float] = {}          # (key, model) -> thời điểm sớm nhất được gọi tiếp
        self._idle_429_strikes: dict[tuple[str, str], int] = {}  # đếm số lần lỗi 429 theo từng cặp (key, model)
        self._key_zero_regional_streak: dict[tuple[str, str], int] = {}  # chuỗi lỗi 429 RPM vùng với quota_limit_value=0
        self._disabled_keys: dict[str, dict] = {}  # key -> metadata khóa/vô hiệu hóa vĩnh viễn (disabled_keys.json)
        self._manual_locked_keys: dict[str, dict] = {}  # key -> metadata người dùng tự khóa cả key (manual_locked_keys.json)
        self._manual_locked_pairs: dict[tuple[str, str], dict] = {}  # (key, model) -> metadata người dùng tự khóa cặp
        self._model_cursor: dict[str, int] = {}  # model -> chỉ số key tiếp theo sẽ gọi (gọi tuần tự #1 -> #N rồi quay vòng)
        self._payload_next_ts: dict[str, float] = {}  # payload_sig -> thời điểm sớm nhất được gửi lại payload giống nhau
        self._payload_penalty_ts: dict[str, float] = {}  # payload_sig -> mốc phạt QPS thực tế (dùng để đánh thức/giãn lại luồng đang ngủ)
        self._payload_model_next_ts: dict[tuple[str, str], float] = {}  # (payload_sig, model) -> pacing/QPS backoff theo model
        self._payload_model_penalty_ts: dict[tuple[str, str], float] = {}  # (payload_sig, model) -> mốc phạt QPS thực tế theo model
        self._model_qps_next_ts: dict[str, float] = {}  # model -> thời điểm sớm nhất hết hạ nhiệt 429 QPS của model
        self._global_qps_next_ts: float = 0.0  # thời điểm sớm nhất cổng chung hết hạ nhiệt sau lỗi 429 QPS
        self._dispatch_slots: list[float] = []  # mốc thời gian gửi API gần nhất/đã đặt chỗ trên toàn bộ luồng
        self._model_503_streak: dict[str, int] = {}  # số lần lỗi 503/tạm thời liên tiếp trên toàn pool theo từng model
        self._model_timeout_streak: dict[str, int] = {}  # số lần lỗi timeout/504 liên tiếp trên toàn pool theo từng model
        self._model_outage_until: dict[str, float] = {}  # model -> timestamp hết thời gian tạm hạ nhiệt sau bão 503 / treo timeout
        self._model_outage_set_at: dict[str, float] = {}  # model -> timestamp đặt outage gần nhất (chặn sibling cũ xóa oan)
        self._model_outage_strikes: dict[str, int] = {}  # model -> số chu kỳ bão 503 liên tiếp chưa có 200 OK (leo thang cooldown)
        self._model_timeout_outage_strikes: dict[str, int] = {}  # model -> số chu kỳ timeout outage liên tiếp (leo thang 180s->360s->600s)
        self._model_recovering: set[str] = set()  # model vừa rời outage, chỉ cho 1 probe thăm dò tại một thời điểm (chống dẫm đạp)
        self._model_outage_probe_owner: dict[str, object] = {}  # model -> probe_token đang nắm quyền 1-probe half-open sau outage
        self._model_outage_events: dict[str, threading.Event] = {}  # model -> Event đánh thức luồng đang ngủ chờ RPM khi vừa mở outage
        self._outage_unlock_seq: int = 0  # tăng mỗi khi người dùng chủ động mở hạ nhiệt 503 trong modal RPD
        self._step_slow_model_until: dict[tuple[str, str], float] = {}  # (model, step) -> timestamp hết hạ nhiệt khi model quá chậm ở bước nhẹ
        self._step_slow_model_set_at: dict[tuple[str, str], float] = {}  # (model, step) -> timestamp đặt hạ nhiệt chậm (chặn sibling cũ xóa oan)
        self._step_slow_strikes: dict[str, int] = {}  # model -> số chu kỳ chậm liên tiếp ở bước nhẹ (leo thang 300s->600s->900s)
        self._step_slow_recovering: set[str] = set()  # model vừa hết slow cooldown, chỉ cho 1 probe bước nhẹ thăm dò
        self._step_slow_probe_owner: dict[str, object] = {}  # model -> probe_token đang nắm quyền 1-probe half-open bước nhẹ
        self._active_model_calls: dict[str, int] = {}  # model -> số cuộc gọi API đang in-flight
        self._active_step_calls: dict[tuple[str, str], list[float]] = {}  # (model, step) -> danh sách mốc t0 đang in-flight
        self._anti_sweep_events: list[tuple[float, str, str]] = []  # [(ts, key, reason)] theo dõi sự cố quét cụm
        self._anti_sweep_tripped: bool = False
        self._anti_sweep_reason: str = ""
        self._anti_sweep_tripped_at: str = ""

        self._api_key = self._api_keys[0]
        self._tls_timeout = threading.local()
        self._tls_use_background = threading.local()
        self._tls_used_background = threading.local()
        self._tls_used_stream = threading.local()
        self._tls_timeout_retries = threading.local()
        self._tls_call_key = threading.local()
        self._tls_api_hops = threading.local()
        self._tls_hop_epochs = threading.local()
        self._tls_payload_model = threading.local()
        self._tls_api_start_ts = threading.local()
        self._tls_progress_cb = threading.local()
        self._tls_cancel_cleanup = threading.local()
        self._cfg_gemini_snapshot: dict | None = None
        self._apply_gemini_config(cfg.get("gemini") or {})

        # File lưu danh sách (key, model) đã cạn quota và bộ đếm RPD trong ngày (theo chu kỳ 00:00 Pacific Time = 15:00 VN)
        work_path = cfg.work_dir if hasattr(cfg, "work_dir") else Path(cfg.get("paths", {}).get("work", "work"))
        self._exhausted_file = Path(work_path) / "quota_exhausted.json"
        self._disabled_keys_file = _disabled_keys_path(Path(work_path))
        self._manual_locked_keys_file = _manual_locked_keys_path(Path(work_path))
        self._disabled_keys_file_sig: tuple[bool, int, int] = (False, 0, 0)
        self._manual_locks_file_sig: tuple[bool, int, int] = (False, 0, 0)
        self._current_cycle_date = _get_quota_cycle_date()
        self._load_exhausted()

    @staticmethod
    def _file_sig(path: Path) -> tuple[bool, int, int]:
        try:
            st = path.stat()
            return (True, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size))
        except OSError:
            return (False, 0, 0)

    @staticmethod
    def _snapshot_gemini_cfg(g: dict) -> dict:
        raw_mbs = g.get("model_by_step")
        raw_fbs = g.get("fallback_models_by_step")
        raw_tl = g.get("thinking_level")
        raw_tl_m = g.get("thinking_level_by_model")
        return {
            "model": g.get("model"),
            "fallback_models": list(g.get("fallback_models") or []),
            "model_by_step": dict(raw_mbs) if isinstance(raw_mbs, dict) else {},
            "fallback_models_by_step": (
                {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in raw_fbs.items()}
                if isinstance(raw_fbs, dict) else {}
            ),
            "timeout_s": g.get("timeout_s"),
            "timeout_s_by_model": dict(g.get("timeout_s_by_model") or {}) if isinstance(g.get("timeout_s_by_model"), dict) else g.get("timeout_s_by_model"),
            "timeout_s_by_step": (
                dict(g.get("timeout_s_by_step") or {})
                if isinstance(g.get("timeout_s_by_step"), dict)
                else g.get("timeout_s_by_step")
            ),
            "max_retries": g.get("max_retries"),
            "backoff_base_s": g.get("backoff_base_s"),
            "backoff_max_s": g.get("backoff_max_s"),
            "max_rounds_per_model": g.get("max_rounds_per_model"),
            "max_timeouts_per_model": g.get("max_timeouts_per_model"),
            "prioritize_primary_model_rpd": bool(g.get("prioritize_primary_model_rpd", False)),
            "reserve_lite_until_non_lite_exhausted": bool(g.get("reserve_lite_until_non_lite_exhausted", False)),
            "payload_differentiation": bool(g.get("payload_differentiation", False)),
            "inline_system_instruction": bool(g.get("inline_system_instruction", True)),
            "stop_at_local_ok_rpd": bool(g.get("stop_at_local_ok_rpd", False)),
            "max_errors_per_call": g.get("max_errors_per_call"),
            "background_execution": g.get("background_execution"),
            "use_streaming": bool(g.get("use_streaming", False)),
            "stream_idle_timeout_s": g.get("stream_idle_timeout_s"),
            "background_min_timeout_s": g.get("background_min_timeout_s"),
            "background_poll_interval_s": g.get("background_poll_interval_s"),
            "background_models": list(g.get("background_models") or []),
            "background_min_wait_s": g.get("background_min_wait_s"),
            "background_queue_timeout_s": g.get("background_queue_timeout_s"),
            "adaptive_thinking_on_timeout": bool(g.get("adaptive_thinking_on_timeout", False)),
            "model_timeout_outage_threshold": g.get("model_timeout_outage_threshold"),
            "model_timeout_outage_cooldown_s": g.get("model_timeout_outage_cooldown_s"),
            "max_transient_per_model": g.get("max_transient_per_model"),
            "max_503_retries_per_model": g.get("max_503_retries_per_model"),
            "model_outage_threshold": g.get("model_outage_threshold"),
            "model_outage_cooldown_s": g.get("model_outage_cooldown_s"),
            "model_outage_max_cooldown_s": g.get("model_outage_max_cooldown_s"),
            "all_outage_inline_wait_s": g.get("all_outage_inline_wait_s"),
            "allow_lite_on_all_non_lite_outage": bool(g.get("allow_lite_on_all_non_lite_outage", False)),
            "slow_step_threshold_s": (
                dict(g.get("slow_step_threshold_s") or {})
                if isinstance(g.get("slow_step_threshold_s"), dict)
                else g.get("slow_step_threshold_s")
            ),
            "slow_step_cooldown_s": g.get("slow_step_cooldown_s"),
            "global_min_dispatch_interval_s": g.get("global_min_dispatch_interval_s"),
            "dispatch_jitter_s": list(g.get("dispatch_jitter_s") or []) if isinstance(g.get("dispatch_jitter_s"), (list, tuple)) else g.get("dispatch_jitter_s"),
            "key_selection_strategy": g.get("key_selection_strategy"),
            "hop_key_on_transient": g.get("hop_key_on_transient"),
            "rpd_soft_cap_margin": dict(g.get("rpd_soft_cap_margin") or {}) if isinstance(g.get("rpd_soft_cap_margin"), dict) else g.get("rpd_soft_cap_margin"),
            "anti_sweep_zero_quota_threshold": g.get("anti_sweep_zero_quota_threshold"),
            "anti_sweep_window_s": g.get("anti_sweep_window_s"),
            "persistent_zero_quota_cycles": g.get("persistent_zero_quota_cycles"),
            "qps_global_cooldown_s": g.get("qps_global_cooldown_s"),
            "max_qps_recovery_rounds": g.get("max_qps_recovery_rounds"),
            "thinking_level": dict(raw_tl) if isinstance(raw_tl, dict) else raw_tl,
            "thinking_level_by_model": (
                {k: dict(v) if isinstance(v, dict) else v for k, v in raw_tl_m.items()}
                if isinstance(raw_tl_m, dict) else raw_tl_m
            ),
        }

    @staticmethod
    def _normalize_step_model_maps(g: dict, base_chain: list[str]) -> tuple[dict[str, str], dict[str, list[str]]]:
        raw_m = g.get("model_by_step")
        model_by_step: dict[str, str] = {}
        if isinstance(raw_m, dict):
            for s_name, m_name in raw_m.items():
                if s_name and isinstance(m_name, str) and m_name.strip():
                    model_by_step[str(s_name).strip()] = m_name.strip()

        raw_fb = g.get("fallback_models_by_step")
        fb_by_step: dict[str, list[str]] = {}
        if isinstance(raw_fb, dict):
            for s_name, fb_list in raw_fb.items():
                if not s_name or not isinstance(fb_list, (list, tuple)):
                    continue
                fb_by_step[str(s_name).strip()] = [
                    str(x).strip() for x in fb_list if isinstance(x, str) and x.strip()
                ]

        chains_by_step: dict[str, list[str]] = {}
        for step_name in set(model_by_step) | set(fb_by_step):
            step_primary = model_by_step.get(step_name) or (base_chain[0] if base_chain else "")
            if step_name in fb_by_step:
                step_fbs = fb_by_step[step_name]
            elif step_primary in base_chain:
                idx = base_chain.index(step_primary)
                step_fbs = base_chain[idx + 1:]
            else:
                step_fbs = base_chain
            chain: list[str] = []
            if step_primary:
                chain.append(step_primary)
            for m in step_fbs:
                if m and m not in chain:
                    chain.append(m)
            if chain:
                chains_by_step[step_name] = chain
        return model_by_step, chains_by_step

    def models_chain_for_step(self, step: str | None = None) -> list[str]:
        """Trả về chuỗi model ưu tiên áp dụng cho một bước cụ thể (hoặc chuỗi mặc định)."""
        if step and step in self.models_chain_by_step:
            return list(self.models_chain_by_step[step])
        return list(self.models_chain)

    def _all_configured_models(self) -> list[str]:
        out = list(self.models_chain)
        for chain in self.models_chain_by_step.values():
            for m in chain:
                if m not in out:
                    out.append(m)
        return out

    def _apply_gemini_config(self, g: dict) -> None:
        self.model = g["model"]
        fallbacks = g.get("fallback_models") or []
        self.models_chain = [self.model] + [m for m in fallbacks if m and m != self.model]
        self.model_by_step, self.models_chain_by_step = self._normalize_step_model_maps(g, self.models_chain)
        if "timeout_s" in g:
            raw_t = g.get("timeout_s")
            if isinstance(raw_t, dict):
                self.timeout: float | None = None
            else:
                _, parsed_t = _parse_timeout_value(raw_t)
                self.timeout = max(1.0, parsed_t) if parsed_t is not None else None
        else:
            self.timeout = None
        raw_t_step = g.get("timeout_s_by_step")
        parsed_t_step: dict[str, float] = {}
        if isinstance(raw_t_step, dict):
            for s_k, s_v in raw_t_step.items():
                try:
                    fv = float(s_v)
                    if s_k and fv > 0.0:
                        parsed_t_step[str(s_k).strip()] = fv
                except (TypeError, ValueError):
                    continue
        self.timeout_s_by_step = parsed_t_step
        self.max_retries = int(g.get("max_retries", 2))
        self.backoff_base = float(g.get("backoff_base_s", 2))
        self.backoff_max = float(g.get("backoff_max_s", 15))
        try:
            self.max_rounds_per_model = max(0, int(g.get("max_rounds_per_model", 3)))
        except (TypeError, ValueError):
            self.max_rounds_per_model = 3
        try:
            self.max_timeouts_per_model = max(0, int(g.get("max_timeouts_per_model", 2)))
        except (TypeError, ValueError):
            self.max_timeouts_per_model = 2
        self.prioritize_primary_model_rpd = bool(g.get("prioritize_primary_model_rpd", False))
        self.reserve_lite_until_non_lite_exhausted = bool(g.get("reserve_lite_until_non_lite_exhausted", False))
        self.payload_differentiation = bool(g.get("payload_differentiation", False))
        self.inline_system_instruction = bool(g.get("inline_system_instruction", True))
        self.stop_at_local_ok_rpd = bool(g.get("stop_at_local_ok_rpd", False))
        raw_max_err = g.get("max_errors_per_call", 0)
        if isinstance(raw_max_err, str) and raw_max_err.strip().lower() == "auto":
            self._max_errors_per_call_auto = True
            self.max_errors_per_call = self._compute_auto_max_errors_per_call()
        else:
            self._max_errors_per_call_auto = False
            try:
                self.max_errors_per_call = max(0, int(raw_max_err or 0))
            except (TypeError, ValueError):
                self.max_errors_per_call = 0
        raw_bg = g.get("background_execution", "auto")
        if raw_bg is True:
            self.background_execution = "always"
        elif raw_bg is False:
            self.background_execution = "never"
        else:
            bg_str = str(raw_bg or "auto").strip().lower()
            self.background_execution = bg_str if bg_str in ("auto", "always", "never") else "auto"
        self.use_streaming = bool(g.get("use_streaming", False))
        if "stream_idle_timeout_s" in g:
            ok_st, parsed_st = _parse_timeout_value(g.get("stream_idle_timeout_s"))
            self.stream_idle_timeout_s = parsed_st if ok_st else 300.0
        else:
            self.stream_idle_timeout_s = 300.0
        try:
            self.background_min_timeout_s = max(60.0, float(g.get("background_min_timeout_s", 540.0)))
        except (TypeError, ValueError):
            self.background_min_timeout_s = 540.0
        try:
            self.background_poll_interval_s = max(0.01, float(g.get("background_poll_interval_s", 3.0)))
        except (TypeError, ValueError):
            self.background_poll_interval_s = 3.0
        raw_bg_models = g.get("background_models") or []
        self.background_models = (
            {str(m).strip() for m in raw_bg_models if isinstance(m, str) and m.strip()}
            if isinstance(raw_bg_models, (list, tuple, set))
            else set()
        )
        try:
            self.background_min_wait_s = max(0.0, float(g.get("background_min_wait_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.background_min_wait_s = 0.0
        try:
            self.background_queue_timeout_s = max(0.0, float(g.get("background_queue_timeout_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.background_queue_timeout_s = 0.0
        self.adaptive_thinking_on_timeout = bool(g.get("adaptive_thinking_on_timeout", False))
        try:
            self.model_timeout_outage_threshold = max(0, int(g.get("model_timeout_outage_threshold", 2)))
        except (TypeError, ValueError):
            self.model_timeout_outage_threshold = 2
        try:
            self.model_timeout_outage_cooldown_s = max(0.0, float(g.get("model_timeout_outage_cooldown_s", 180.0)))
        except (TypeError, ValueError):
            self.model_timeout_outage_cooldown_s = 180.0
        try:
            self.max_transient_per_model = max(0, int(g.get("max_transient_per_model", 8)))
        except (TypeError, ValueError):
            self.max_transient_per_model = 8
        try:
            self.max_503_retries_per_model = max(1, int(g.get("max_503_retries_per_model", 1)))
        except (TypeError, ValueError):
            self.max_503_retries_per_model = 1
        try:
            self.model_outage_threshold = max(0, int(g.get("model_outage_threshold", 1)))
        except (TypeError, ValueError):
            self.model_outage_threshold = 1
        try:
            self.model_outage_cooldown_s = max(0.0, float(g.get("model_outage_cooldown_s", 180.0)))
        except (TypeError, ValueError):
            self.model_outage_cooldown_s = 180.0
        try:
            self.model_outage_max_cooldown_s = max(0.0, float(g.get("model_outage_max_cooldown_s", 900.0)))
        except (TypeError, ValueError):
            self.model_outage_max_cooldown_s = 900.0
        try:
            self.all_outage_inline_wait_s = max(0.0, float(g.get("all_outage_inline_wait_s", 45.0)))
        except (TypeError, ValueError):
            self.all_outage_inline_wait_s = 45.0
        self.allow_lite_on_all_non_lite_outage = bool(g.get("allow_lite_on_all_non_lite_outage", False))
        raw_slow_thr = g.get("slow_step_threshold_s")
        parsed_slow_thr: dict[str, float] = {}
        if isinstance(raw_slow_thr, dict):
            for s_k, s_v in raw_slow_thr.items():
                try:
                    fv = float(s_v)
                    if s_k and fv > 0.0:
                        parsed_slow_thr[str(s_k).strip()] = fv
                except (TypeError, ValueError):
                    continue
        self.slow_step_threshold_s = parsed_slow_thr
        try:
            self.slow_step_cooldown_s = max(0.0, float(g.get("slow_step_cooldown_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.slow_step_cooldown_s = 0.0
        try:
            self.global_min_dispatch_interval_s = max(0.0, float(g.get("global_min_dispatch_interval_s", 2.5)))
        except (TypeError, ValueError):
            self.global_min_dispatch_interval_s = 2.5
        raw_jitter = g.get("dispatch_jitter_s")
        if isinstance(raw_jitter, (list, tuple)) and len(raw_jitter) >= 2:
            try:
                j_lo = max(0.0, float(raw_jitter[0]))
                j_hi = max(j_lo, float(raw_jitter[1]))
                self.dispatch_jitter_s = (j_lo, j_hi)
            except (TypeError, ValueError):
                self.dispatch_jitter_s = (0.0, 0.0)
        else:
            self.dispatch_jitter_s = (0.0, 0.0)
        raw_strat = str(g.get("key_selection_strategy") or "round_robin").strip().lower()
        self.key_selection_strategy = raw_strat if raw_strat in ("sticky", "round_robin") else "round_robin"
        if "hop_key_on_transient" in g and g.get("hop_key_on_transient") is not None:
            self.hop_key_on_transient = bool(g.get("hop_key_on_transient"))
        else:
            self.hop_key_on_transient = self.key_selection_strategy != "sticky"
        raw_margin = g.get("rpd_soft_cap_margin")
        parsed_margin: dict[str, int] = {}
        if isinstance(raw_margin, dict):
            for mk, mv in raw_margin.items():
                try:
                    parsed_margin[str(mk).strip()] = max(0, int(mv))
                except (TypeError, ValueError):
                    continue
        self.rpd_soft_cap_margin = parsed_margin
        try:
            self.anti_sweep_zero_quota_threshold = max(0, int(g.get("anti_sweep_zero_quota_threshold", 0) or 0))
        except (TypeError, ValueError):
            self.anti_sweep_zero_quota_threshold = 0
        try:
            self.anti_sweep_window_s = max(60.0, float(g.get("anti_sweep_window_s", 900.0) or 900.0))
        except (TypeError, ValueError):
            self.anti_sweep_window_s = 900.0
        try:
            self.persistent_zero_quota_cycles = max(0, int(g.get("persistent_zero_quota_cycles", 0) or 0))
        except (TypeError, ValueError):
            self.persistent_zero_quota_cycles = 0
        try:
            self.qps_global_cooldown_s = max(0.0, float(g.get("qps_global_cooldown_s", 20.0)))
        except (TypeError, ValueError):
            self.qps_global_cooldown_s = 20.0
        try:
            self.max_qps_recovery_rounds = max(0, int(g.get("max_qps_recovery_rounds", 3)))
        except (TypeError, ValueError):
            self.max_qps_recovery_rounds = 3
        self._cfg_gemini_snapshot = self._snapshot_gemini_cfg(g)

    def _compute_auto_max_errors_per_call(self) -> int:
        if getattr(self, "prioritize_primary_model_rpd", False):
            return max(20, len(self._api_keys) + 15)
        return 20

    def _effective_max_errors_per_call(self) -> int:
        if getattr(self, "_max_errors_per_call_auto", False):
            val = self._compute_auto_max_errors_per_call()
            self.max_errors_per_call = val
            return val
        return self.max_errors_per_call

    def sync_config(self, new_cfg: dict | None = None) -> None:
        """Đồng bộ nóng cấu hình gemini (timeout, fallback_models, max_timeouts_per_model...) nếu config.yaml được nạp lại."""
        with self._key_lock:
            if new_cfg is not None:
                self.cfg = new_cfg
            g = self.cfg.get("gemini") or {}
            if not g.get("model"):
                return
            snap = self._snapshot_gemini_cfg(g)
            if snap != self._cfg_gemini_snapshot:
                self._apply_gemini_config(g)
                if self.prioritize_primary_model_rpd and self.model and not _is_lite_model(self.model):
                    # Xóa trạng thái outage/slow cũ của model chính khi bật ưu tiên chất lượng qua hot-reload
                    self._model_outage_until.pop(self.model, None)
                    self._model_outage_set_at.pop(self.model, None)
                    self._model_outage_strikes.pop(self.model, None)
                    self._model_timeout_outage_strikes.pop(self.model, None)
                    self._model_recovering.discard(self.model)
                    for s_k in list(self.slow_step_threshold_s):
                        self._step_slow_model_until.pop((self.model, s_k), None)
                        self._step_slow_model_set_at.pop((self.model, s_k), None)
                    self._step_slow_strikes.pop(self.model, None)
                    self._step_slow_recovering.discard(self.model)

    def sync_keys(self, new_keys: list[str] | None = None) -> int:
        """Đồng bộ nóng danh sách API keys từ api_keys.txt / biến môi trường mà không làm mất lịch sử RPM/RPD đang chạy."""
        from .. import config as _cfg_mod
        from ..config import get_pool_scaling

        if new_keys is None:
            new_keys = _cfg_mod.get_api_keys()
        cleaned = [k.strip() for k in (new_keys or []) if k and k.strip()]
        if not cleaned:
            return len(self._api_keys)

        with self._key_lock:
            self._sync_external_locks_unlocked()
            if cleaned != self._api_keys:
                self._api_keys = cleaned
                self._api_key = cleaned[0]
                self._apply_disabled_keys_unlocked()
                self._apply_manual_locks_unlocked()
                self._effective_max_errors_per_call()
                scaling = get_pool_scaling(self.cfg, api_keys=cleaned)
                BaseClient.ensure_concurrency_limit(_effective_semaphore_limit(self.cfg, scaling))
        return len(self._api_keys)

    def _save_quota_state_unlocked(self) -> None:
        """Lưu trạng thái cạn quota và số lượt RPD trong ngày xuống đĩa (gọi bên trong _key_lock)."""
        with _QUOTA_FILE_LOCK:
            try:
                now = time.time()
                today = self._current_cycle_date
                items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                exhausted_meta = [
                    {
                        "key": k,
                        "model": m,
                        "reason": str(meta.get("reason") or ""),
                        **({"disabled_kind": str(meta["disabled_kind"])} if meta.get("disabled_kind") else {}),
                        "error": str(meta.get("error") or ""),
                        "at": str(meta.get("at") or ""),
                    }
                    for (k, m), meta in self._exhausted_meta.items()
                    if (k, m) in self._exhausted
                ]
                key_rpd_counts = []
                all_rpd_pairs = (
                    set(self._key_rpd_counts)
                    | set(self._key_ok_counts)
                    | set(self._key_transient_counts)
                    | set(self._key_qps_counts)
                    | set(self._key_regional_rpm_counts)
                    | set(self._key_bg_429_counts)
                )
                for (k, m) in all_rpd_pairs:
                    tot = int(self._key_rpd_counts.get((k, m), 0))
                    ok_c = int(self._key_ok_counts.get((k, m), 0))
                    tr_c = int(self._key_transient_counts.get((k, m), 0))
                    qps_c = int(self._key_qps_counts.get((k, m), 0))
                    reg_c = int(self._key_regional_rpm_counts.get((k, m), 0))
                    bg_c = int(self._key_bg_429_counts.get((k, m), 0))
                    tot = max(tot, ok_c + tr_c)
                    if tot > 0 or qps_c > 0 or reg_c > 0 or bg_c > 0:
                        row_cnt = {
                            "key": k,
                            "model": m,
                            "total": tot,
                            "ok": ok_c,
                            "transient": tr_c,
                        }
                        if qps_c > 0:
                            row_cnt["qps"] = qps_c
                        if reg_c > 0:
                            row_cnt["regional_rpm"] = reg_c
                        if bg_c > 0:
                            row_cnt["bg_429"] = bg_c
                        key_rpd_counts.append(row_cnt)
                rpm_cutoff = now - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5)
                recent_rpm_ts = []
                for (k, m), ts_list in list(self._model_rpm_tracker.items()):
                    # Giữ nguyên độ chính xác float trong RAM để _update_call_timestamp / _release_reserved_slot khớp đúng slot
                    kept = sorted(float(t) for t in ts_list if float(t) > rpm_cutoff)
                    if kept:
                        self._model_rpm_tracker[(k, m)] = kept
                        recent_rpm_ts.append({"key": k, "model": m, "ts": [round(t, 3) for t in kept]})
                    else:
                        self._model_rpm_tracker.pop((k, m), None)
                for k_rpm in list(self._rpm_tracker):
                    kept_k = sorted(float(t) for t in self._rpm_tracker[k_rpm] if float(t) > rpm_cutoff)
                    if kept_k:
                        self._rpm_tracker[k_rpm] = kept_k
                    else:
                        self._rpm_tracker.pop(k_rpm, None)
                next_allowed = [
                    {"key": k, "model": m, "ts": round(ts, 3)}
                    for (k, m), ts in self._next_allowed_ts.items()
                    if ts > now
                ]
                pair_cooldowns = [
                    {"key": k, "model": m, "ts": round(ts, 3)}
                    for (k, m), ts in self._pair_cooldown.items()
                    if ts > now
                ]
                pair_cooldown_reasons = [
                    {"key": k, "model": m, "reason": self._pair_cooldown_reason[(k, m)]}
                    for (k, m), ts in self._pair_cooldown.items()
                    if ts > now and self._pair_cooldown_reason.get((k, m))
                ]
                cooldowns = {
                    k: round(ts, 3)
                    for k, ts in self._key_cooldown.items()
                    if ts > now and k in self._legacy_key_cooldown_keys
                }
                cooldown_reasons = {
                    k: self._key_cooldown_reason[k]
                    for k in cooldowns
                    if self._key_cooldown_reason.get(k)
                }
                strikes_429 = [
                    {"key": k, "model": m, "count": cnt}
                    for (k, m), cnt in self._idle_429_strikes.items()
                    if cnt > 0 and (k, m) not in self._exhausted
                ]
                zero_regional_streaks = [
                    {"key": k, "model": m, "count": cnt}
                    for (k, m), cnt in self._key_zero_regional_streak.items()
                    if cnt > 0 and k in self._api_keys
                ]
                model_outages = []
                if self.backoff_max > 0.5:
                    for m_o, ts_o in list(self._model_outage_until.items()):
                        if isinstance(ts_o, (int, float)) and float(ts_o) > now + 2.0:
                            model_outages.append({
                                "model": m_o,
                                "until": round(float(ts_o), 3),
                                "strikes": max(
                                    1,
                                    int(
                                        self._model_outage_strikes.get(m_o)
                                        or self._model_timeout_outage_strikes.get(m_o)
                                        or 1
                                    ),
                                ),
                                "set_at": round(float(self._model_outage_set_at.get(m_o, now)), 3),
                            })
                payload = {
                    "date": today,
                    "schema_version": 2,
                    "exhausted": items,
                    "rpd_counts": dict(self._rpd_counts),
                    "cursors": dict(self._model_cursor),
                    **({"exhausted_meta": exhausted_meta} if exhausted_meta else {}),
                    **({"key_rpd_counts": key_rpd_counts} if key_rpd_counts else {}),
                    **({"recent_rpm_ts": recent_rpm_ts} if recent_rpm_ts else {}),
                    **({"next_allowed_ts": next_allowed} if next_allowed else {}),
                    **({"pair_cooldown": pair_cooldowns} if pair_cooldowns else {}),
                    **({"pair_cooldown_reasons": pair_cooldown_reasons} if pair_cooldown_reasons else {}),
                    **({"key_cooldown": cooldowns} if cooldowns else {}),
                    **({"key_cooldown_reasons": cooldown_reasons} if cooldown_reasons else {}),
                    **({"strikes_429": strikes_429} if strikes_429 else {}),
                    **({"zero_regional_streaks": zero_regional_streaks} if zero_regional_streaks else {}),
                    **({"model_outages": model_outages} if model_outages else {}),
                }
                self._exhausted_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._exhausted_file.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                for attempt in range(4):
                    try:
                        os.replace(tmp, self._exhausted_file)
                        break
                    except PermissionError:
                        if attempt == 3:
                            tmp.unlink(missing_ok=True)
                            raise
                        time.sleep(0.01 * (attempt + 1))
            except Exception:
                pass

    def _check_and_reset_cycle(self) -> None:
        """Tự động xóa danh sách cạn hạn mức và bộ đếm RPD khi bước sang chu kỳ ngày mới (15:00 VN)."""
        today = _get_quota_cycle_date()
        if today != self._current_cycle_date:
            self._current_cycle_date = today
            self._exhausted.clear()
            self._exhausted_meta.clear()
            self._rpd_counts.clear()
            self._key_rpd_counts.clear()
            self._key_ok_counts.clear()
            self._key_transient_counts.clear()
            self._key_qps_counts.clear()
            self._key_regional_rpm_counts.clear()
            self._key_bg_429_counts.clear()
            self._pair_cooldown.clear()
            self._pair_cooldown_reason.clear()
            self._legacy_key_cooldown_keys.clear()
            self._key_cooldown_reason.clear()
            self._key_cooldown.clear()
            self._rpm_tracker.clear()
            self._model_rpm_tracker.clear()
            self._next_allowed_ts.clear()
            self._idle_429_strikes.clear()
            self._key_zero_regional_streak.clear()
            self._model_cursor.clear()
            self._payload_next_ts.clear()
            self._payload_penalty_ts.clear()
            self._payload_model_next_ts.clear()
            self._payload_model_penalty_ts.clear()
            self._model_qps_next_ts.clear()
            self._global_qps_next_ts = 0.0
            self._dispatch_slots.clear()
            self._model_503_streak.clear()
            self._model_timeout_streak.clear()
            self._model_outage_until.clear()
            self._model_outage_set_at.clear()
            self._model_outage_strikes.clear()
            self._model_timeout_outage_strikes.clear()
            self._model_recovering.clear()
            self._model_outage_probe_owner.clear()
            for ev_o in self._model_outage_events.values():
                ev_o.set()
            self._model_outage_events.clear()
            self._step_slow_model_until.clear()
            self._step_slow_model_set_at.clear()
            self._step_slow_strikes.clear()
            self._step_slow_recovering.clear()
            self._step_slow_probe_owner.clear()
            with _QUOTA_FILE_LOCK:
                try:
                    if self._exhausted_file.exists():
                        self._exhausted_file.unlink(missing_ok=True)
                except Exception:
                    pass
            # Key đã bị Google khóa/suspended (disabled_keys.json) PHẢI tiếp tục bị cách ly qua các chu kỳ 15:00 VN
            loaded_dis = _load_disabled_keys(self._exhausted_file.parent)
            if loaded_dis:
                self._disabled_keys.update(loaded_dis)
            self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)
            self._apply_disabled_keys_unlocked()
            # Key/cặp người dùng tự khóa thủ công (manual_locked_keys.json): loại cặp hết chu kỳ, giữ bản vĩnh viễn qua 15:00 VN
            ml_keys, ml_pairs = _load_manual_locked_keys(self._exhausted_file.parent, cycle_date=today)
            self._manual_locked_keys = ml_keys
            self._manual_locked_pairs = ml_pairs
            self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
            self._apply_manual_locks_unlocked()
            if self._exhausted:
                self._save_quota_state_unlocked()
        else:
            self._sync_external_locks_unlocked()

    def _load_exhausted(self) -> None:
        today = _get_quota_cycle_date()
        now = time.time()
        loaded_schema_v = 2
        self._disabled_keys = _load_disabled_keys(self._exhausted_file.parent)
        self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)
        self._manual_locked_keys, self._manual_locked_pairs = _load_manual_locked_keys(
            self._exhausted_file.parent, cycle_date=today
        )
        self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
        with _QUOTA_FILE_LOCK:
            if self._exhausted_file.exists():
                try:
                    data = json.loads(self._exhausted_file.read_text(encoding="utf-8"))
                    if data.get("date") == today:
                        loaded_schema_v = int(data.get("schema_version") or 1)
                        for item in data.get("exhausted", []):
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                self._exhausted.add((k, m))
                        for item in data.get("exhausted_meta") or []:
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                self._exhausted_meta[(k, m)] = {
                                    "reason": str(item.get("reason") or ""),
                                    **({"disabled_kind": str(item["disabled_kind"])} if item.get("disabled_kind") else {}),
                                    "error": str(item.get("error") or ""),
                                    "at": str(item.get("at") or ""),
                                }
                        for m_name, cnt in (data.get("rpd_counts") or {}).items():
                            if m_name and isinstance(cnt, (int, float)):
                                self._rpd_counts[str(m_name)] = max(0, int(cnt))
                        for item in data.get("key_rpd_counts") or []:
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                tot = max(0, int(item.get("total") or 0))
                                ok_c = max(0, int(item.get("ok") or 0))
                                tr_c = max(0, int(item.get("transient") or 0))
                                qps_c = max(0, int(item.get("qps") or 0))
                                reg_c = max(0, int(item.get("regional_rpm") or 0))
                                bg_c = max(0, int(item.get("bg_429") or 0))
                                self._key_rpd_counts[(k, m)] = max(tot, ok_c + tr_c)
                                if ok_c:
                                    self._key_ok_counts[(k, m)] = ok_c
                                if tr_c:
                                    self._key_transient_counts[(k, m)] = tr_c
                                if qps_c:
                                    self._key_qps_counts[(k, m)] = qps_c
                                if reg_c:
                                    self._key_regional_rpm_counts[(k, m)] = reg_c
                                if bg_c:
                                    self._key_bg_429_counts[(k, m)] = bg_c
                        rpm_cutoff = now - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5)
                        for item in data.get("recent_rpm_ts") or []:
                            k = item.get("key")
                            m = item.get("model")
                            ts_vals = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts_vals, list):
                                kept = sorted(
                                    float(t)
                                    for t in ts_vals
                                    if isinstance(t, (int, float)) and float(t) > rpm_cutoff
                                )
                                if kept:
                                    self._model_rpm_tracker.setdefault((k, m), []).extend(kept)
                                    self._model_rpm_tracker[(k, m)].sort()
                                    self._rpm_tracker.setdefault(k, []).extend(kept)
                                    self._rpm_tracker[k].sort()
                                    min_iv = get_model_min_interval_s(m, self.cfg)
                                    if min_iv > 0 and kept[-1] + min_iv > now:
                                        self._next_allowed_ts[(k, m)] = max(
                                            self._next_allowed_ts.get((k, m), 0.0),
                                            kept[-1] + min_iv,
                                        )
                        for m_name, cur in (data.get("cursors") or {}).items():
                            if m_name and isinstance(cur, int) and cur >= 0:
                                self._model_cursor[str(m_name)] = cur
                        for item in data.get("next_allowed_ts", []):
                            k = item.get("key")
                            m = item.get("model")
                            ts = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts, (int, float)) and ts > now:
                                self._next_allowed_ts[(k, m)] = float(ts)
                        for item in data.get("pair_cooldown") or []:
                            k = item.get("key")
                            m = item.get("model")
                            ts = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts, (int, float)) and ts > now:
                                self._pair_cooldown[(k, m)] = float(ts)
                                dict.__setitem__(
                                    self._key_cooldown,
                                    k,
                                    max(dict.get(self._key_cooldown, k, 0.0), float(ts)),
                                )
                        for item in data.get("pair_cooldown_reasons") or []:
                            k = item.get("key")
                            m = item.get("model")
                            rsn = item.get("reason")
                            if k in self._api_keys and m and (k, m) in self._pair_cooldown and rsn:
                                self._pair_cooldown_reason[(k, m)] = str(rsn)
                        for k, ts in (data.get("key_cooldown") or {}).items():
                            if k in self._api_keys and isinstance(ts, (int, float)) and ts > now:
                                self._legacy_key_cooldown_keys.add(k)
                                dict.__setitem__(
                                    self._key_cooldown,
                                    k,
                                    max(dict.get(self._key_cooldown, k, 0.0), float(ts)),
                                )
                        for k, rsn in (data.get("key_cooldown_reasons") or {}).items():
                            if k in self._legacy_key_cooldown_keys and rsn:
                                self._key_cooldown_reason[k] = str(rsn)
                        for item in data.get("strikes_429", []):
                            k = item.get("key")
                            m = item.get("model")
                            cnt = item.get("count")
                            if k in self._api_keys and m and isinstance(cnt, int) and cnt > 0:
                                self._idle_429_strikes[(k, m)] = cnt
                        for item in data.get("zero_regional_streaks") or []:
                            k = item.get("key")
                            m = item.get("model")
                            cnt = item.get("count")
                            if k in self._api_keys and m and isinstance(cnt, int) and cnt > 0:
                                self._key_zero_regional_streak[(k, m)] = cnt
                        if self.backoff_max > 0.5:
                            for item in data.get("model_outages") or []:
                                if not isinstance(item, dict):
                                    continue
                                m_o = str(item.get("model") or "").strip()
                                ts_o = item.get("until")
                                if m_o and isinstance(ts_o, (int, float)) and float(ts_o) > now:
                                    if not self._is_prioritized_primary_model(m_o, None):
                                        self._model_outage_until[m_o] = float(ts_o)
                                        self._model_outage_strikes[m_o] = max(1, int(item.get("strikes") or 1))
                                        self._model_outage_set_at[m_o] = float(item.get("set_at") or now)
                                        self._model_recovering.add(m_o)
                    else:
                        self._exhausted_file.unlink(missing_ok=True)
                except Exception:
                    pass
        changed = False
        # Đồng bộ mọi key bị khóa vĩnh viễn (401/403/ACCOUNT_STATE_INVALID) từ quota_exhausted.json sang disabled_keys.json
        for (ek, _em), emeta in list(self._exhausted_meta.items()):
            if emeta.get("reason") == "invalid_key" and ek and ek not in self._disabled_keys:
                err_txt = str(emeta.get("error") or "")
                d_kind = str(emeta.get("disabled_kind") or _classify_permanent_key_error(err_txt.lower()) or "invalid_key")
                entry = _record_disabled_key(
                    self._exhausted_file.parent,
                    ek,
                    kind=d_kind,
                    status_code=401 if "401" in err_txt else (403 if "403" in err_txt else None),
                    error=err_txt,
                    detected_at=str(emeta.get("at") or ""),
                )
                if entry:
                    self._disabled_keys[ek] = entry
        if self._disabled_keys:
            before_n = len(self._exhausted)
            self._apply_disabled_keys_unlocked()
            if len(self._exhausted) != before_n and self._exhausted_file.exists():
                changed = True
        # Tự phục hồi các cặp (key, model) bị khóa oan do lỗi 429 QPS payload trùng lặp ở phiên bản cũ
        if loaded_schema_v < 2 and self._exhausted:
            try:
                cur_items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                healed_items, healed = _heal_qps_exhausted_items(
                    self._exhausted_file.parent, today, cur_items
                )
                if healed:
                    self._exhausted = {(x["key"], x["model"]) for x in healed_items}
                    changed = True
            except Exception:
                pass
        if loaded_schema_v < 2 and self._exhausted_file.exists():
            changed = True
        # Tự phục hồi mọi mục bị khóa oan do lỗi 429 RPM theo vùng ('Request limit per minute for a region'),
        # bất kể schema_version 1 hay 2 (vẫn giữ nguyên 401/403, 429_bg_3x và hết RPD/RPM thật).
        if self._exhausted or self._idle_429_strikes:
            try:
                cur_items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                healed_items, healed_meta, healed_strikes, healed_reg = _heal_regional_rpm_exhausted_items(
                    self._exhausted_file.parent,
                    today,
                    cur_items,
                    dict(self._exhausted_meta),
                    dict(self._idle_429_strikes),
                    api_keys=self._api_keys,
                )
                if healed_reg:
                    self._exhausted = {(x["key"], x["model"]) for x in healed_items}
                    self._exhausted_meta = healed_meta
                    self._idle_429_strikes = healed_strikes
                    changed = True
            except Exception:
                pass
        # Đối soát với log thực tế trong ngày (theo cả model lẫn từng cặp key/model)
        try:
            log_details = _reconcile_rpd_details_from_logs(
                self._exhausted_file.parent, today
            )
            for m_name, l_cnt in (log_details.get("by_model_total") or {}).items():
                if l_cnt > self._rpd_counts.get(m_name, 0):
                    self._rpd_counts[m_name] = l_cnt
                    changed = True
            for (kl, m_name), lstat in (log_details.get("by_label_model") or {}).items():
                matched_k = _match_log_key_label(kl, self._api_keys)
                if not matched_k:
                    continue
                pair = (matched_k, m_name)
                l_tot = int(lstat.get("total") or 0)
                l_ok = int(lstat.get("ok") or 0)
                l_tr = int(lstat.get("err_503") or 0) + int(lstat.get("err_timeout") or 0) + int(lstat.get("cancelled") or 0)
                if l_tot > self._key_rpd_counts.get(pair, 0):
                    self._key_rpd_counts[pair] = l_tot
                    changed = True
                if l_ok > self._key_ok_counts.get(pair, 0):
                    self._key_ok_counts[pair] = l_ok
                if l_tr > self._key_transient_counts.get(pair, 0):
                    self._key_transient_counts[pair] = l_tr
                l_qps = int(lstat.get("qps_429") or 0)
                if l_qps > self._key_qps_counts.get(pair, 0):
                    self._key_qps_counts[pair] = l_qps
                l_reg = int(lstat.get("regional_rpm_429") or 0)
                if l_reg > self._key_regional_rpm_counts.get(pair, 0):
                    self._key_regional_rpm_counts[pair] = l_reg
                l_zero_reg = int(lstat.get("zero_regional_429") or 0)
                if l_zero_reg > 0 and l_ok == 0 and pair not in self._exhausted:
                    prev_zs = self._key_zero_regional_streak.get(pair, 0)
                    if l_zero_reg > prev_zs:
                        self._key_zero_regional_streak[pair] = l_zero_reg
                        changed = True
                    cur_zs = self._key_zero_regional_streak.get(pair, 0)
                    if self.backoff_max > 0.5 and cur_zs >= 4:
                        esc_cd = 7200.0 if cur_zs >= 6 else (3600.0 if cur_zs == 5 else 900.0)
                        last_iso = str(lstat.get("last_call_at") or "")
                        last_ep = 0.0
                        if last_iso:
                            try:
                                last_ep = datetime.fromisoformat(last_iso).timestamp()
                            except Exception:
                                last_ep = 0.0
                        target_cd = (last_ep + esc_cd) if last_ep > 0 else (now + min(esc_cd, 900.0))
                        if target_cd > now and target_cd > self._pair_cooldown.get(pair, 0.0):
                            self._pair_cooldown[pair] = target_cd
                            self._pair_cooldown_reason[pair] = "regional_rpm"
                            dict.__setitem__(
                                self._key_cooldown,
                                matched_k,
                                max(dict.get(self._key_cooldown, matched_k, 0.0), target_cd),
                            )
                l_bg = int(lstat.get("bg_429") or 0)
                if l_bg > self._key_bg_429_counts.get(pair, 0):
                    self._key_bg_429_counts[pair] = l_bg
            rpm_window_scan = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5
            recent_from_logs = _reconcile_recent_rpm_from_logs(
                self._exhausted_file.parent,
                self._api_keys,
                today,
                window_s=rpm_window_scan,
            )
            for (k_log, m_log), ts_list in recent_from_logs.items():
                pair_rpm = (k_log, m_log)
                cur_m_hist = self._model_rpm_tracker.setdefault(pair_rpm, [])
                cur_k_hist = self._rpm_tracker.setdefault(k_log, [])
                added_ts = False
                for ts_val in ts_list:
                    if not any(abs(existing - ts_val) < 0.2 for existing in cur_m_hist):
                        cur_m_hist.append(ts_val)
                        cur_k_hist.append(ts_val)
                        added_ts = True
                if added_ts:
                    cur_m_hist.sort()
                    cur_k_hist.sort()
                    min_iv = get_model_min_interval_s(m_log, self.cfg)
                    if min_iv > 0 and cur_m_hist[-1] + min_iv > now:
                        self._next_allowed_ts[pair_rpm] = max(
                            self._next_allowed_ts.get(pair_rpm, 0.0),
                            cur_m_hist[-1] + min_iv,
                        )
        except Exception:
            pass
        # Loại bỏ đánh dấu manual_key / manual_pair cũ nếu manual_locked_keys.json đã mở khóa khi offline,
        # đồng thời áp dụng lại toàn bộ khóa thủ công đang hiệu lực từ manual_locked_keys.json.
        for pair in list(self._exhausted):
            rsn = (self._exhausted_meta.get(pair) or {}).get("reason")
            if (
                rsn == "manual_key"
                and pair[0] not in self._manual_locked_keys
                and pair not in self._manual_locked_pairs
            ) or (
                rsn == "manual_pair"
                and pair not in self._manual_locked_pairs
                and pair[0] not in self._manual_locked_keys
            ):
                self._exhausted.discard(pair)
                self._exhausted_meta.pop(pair, None)
                changed = True
        if self._manual_locked_keys or self._manual_locked_pairs:
            before_ml = len(self._exhausted)
            self._apply_manual_locks_unlocked()
            if len(self._exhausted) != before_ml and self._exhausted_file.exists():
                changed = True
        if changed:
            self._save_quota_state_unlocked()

    def _apply_disabled_keys_unlocked(self) -> None:
        """Đảm bảo mọi API key đang cách ly vĩnh viễn đều bị khóa trên toàn bộ model (kể cả sau reset 15:00 VN)."""
        if not self._disabled_keys or not self._api_keys:
            return
        models = self._all_configured_models()
        key_set = set(self._api_keys)
        for dk, info in self._disabled_keys.items():
            if dk not in key_set:
                continue
            d_kind = str((info or {}).get("kind") or "invalid_key")
            d_err = str((info or {}).get("error") or "")[:500]
            d_at = str((info or {}).get("detected_at") or datetime.now().isoformat(timespec="seconds"))
            for m in models:
                self._exhausted.add((dk, m))
                self._exhausted_meta[(dk, m)] = {
                    "reason": "invalid_key",
                    "disabled_kind": d_kind,
                    "error": d_err,
                    "at": d_at,
                }
                self._idle_429_strikes.pop((dk, m), None)
                self._key_zero_regional_streak.pop((dk, m), None)

    def _apply_manual_locks_unlocked(self) -> None:
        """Đảm bảo mọi API key hoặc cặp `(key, model)` người dùng tự khóa đều được đưa vào `_exhausted`."""
        if not self._api_keys or (not self._manual_locked_keys and not self._manual_locked_pairs):
            return
        models = self._all_configured_models()
        key_set = set(self._api_keys)
        now_iso = datetime.now().isoformat(timespec="seconds")
        for mk, info in self._manual_locked_keys.items():
            if mk not in key_set:
                continue
            note_txt = str((info or {}).get("note") or "")[:500]
            at_txt = str((info or {}).get("locked_at") or now_iso)
            is_perm = not bool((info or {}).get("cycle_date"))
            targets = list(dict.fromkeys([*models, *[m for (k2, m) in self._manual_locked_pairs if k2 == mk]]))
            for m in targets:
                pair = (mk, m)
                cur_reason = (self._exhausted_meta.get(pair) or {}).get("reason")
                self._exhausted.add(pair)
                if cur_reason != "invalid_key":
                    self._exhausted_meta[pair] = {
                        "reason": "manual_key",
                        "error": note_txt,
                        "at": at_txt,
                        "manual_permanent": is_perm,
                    }
                self._idle_429_strikes.pop(pair, None)
                self._key_zero_regional_streak.pop(pair, None)
        for (mk, mm), info in self._manual_locked_pairs.items():
            if mk not in key_set or not mm or mk in self._manual_locked_keys:
                continue
            pair = (mk, mm)
            cur_reason = (self._exhausted_meta.get(pair) or {}).get("reason")
            self._exhausted.add(pair)
            if cur_reason != "invalid_key":
                note_txt = str((info or {}).get("note") or "")[:500]
                at_txt = str((info or {}).get("locked_at") or now_iso)
                is_perm = not bool((info or {}).get("cycle_date"))
                self._exhausted_meta[pair] = {
                    "reason": "manual_pair",
                    "error": note_txt,
                    "at": at_txt,
                    "manual_permanent": is_perm,
                }
            self._idle_429_strikes.pop(pair, None)
            self._key_zero_regional_streak.pop(pair, None)

    def _sync_external_locks_unlocked(self) -> None:
        """Đồng bộ nhanh khóa thủ công / khóa vĩnh viễn nếu file trên đĩa thay đổi bởi tiến trình ngoài (vd CLI)."""
        work_p = self._exhausted_file.parent
        cur_ml_sig = self._file_sig(self._manual_locked_keys_file)
        if cur_ml_sig != self._manual_locks_file_sig:
            with _QUOTA_FILE_LOCK:
                m_keys, m_pairs, pruned_ml = _load_manual_locked_keys_unlocked(
                    work_p, cycle_date=self._current_cycle_date
                )
                if pruned_ml:
                    _save_manual_locked_keys_unlocked(work_p, m_keys, m_pairs)
                cur_ml_sig = self._file_sig(self._manual_locked_keys_file)
            self._manual_locks_file_sig = cur_ml_sig
            self._manual_locked_keys = m_keys
            self._manual_locked_pairs = m_pairs
            for pair in list(self._exhausted):
                rsn = (self._exhausted_meta.get(pair) or {}).get("reason")
                if rsn == "manual_key" and pair[0] not in m_keys and pair not in m_pairs:
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
                elif rsn == "manual_pair" and pair not in m_pairs and pair[0] not in m_keys:
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
            self._apply_manual_locks_unlocked()

        cur_dis_sig = self._file_sig(self._disabled_keys_file)
        if cur_dis_sig != self._disabled_keys_file_sig:
            prev_exists = self._disabled_keys_file_sig[0]
            self._disabled_keys_file_sig = cur_dis_sig
            if cur_dis_sig[0]:
                loaded_dis = _load_disabled_keys(work_p)
                self._disabled_keys.update(loaded_dis)
                self._apply_disabled_keys_unlocked()
            elif prev_exists:
                # disabled_keys.json vừa bị xóa ngoài bộ nhớ
                self._disabled_keys.clear()

    def get_anti_sweep_status(self) -> dict:
        """Trả về trạng thái cầu dao chống quét cụm (Anti-Sweep Circuit Breaker)."""
        with self._key_lock:
            now = time.time()
            cutoff = now - self.anti_sweep_window_s
            recent = [e for e in self._anti_sweep_events if e[0] >= cutoff]
            self._anti_sweep_events = recent
            affected_keys = {e[1] for e in recent}
            return {
                "tripped": bool(self._anti_sweep_tripped),
                "reason": self._anti_sweep_reason,
                "tripped_at": self._anti_sweep_tripped_at,
                "affected_keys_count": len(affected_keys),
                "threshold": int(self.anti_sweep_zero_quota_threshold or 0),
                "window_s": float(self.anti_sweep_window_s),
            }

    def reset_anti_sweep(self) -> None:
        """Mở lại cầu dao Anti-Sweep sau khi người dùng đã kiểm tra và dọn dẹp danh sách API key."""
        with self._key_lock:
            self._anti_sweep_events.clear()
            self._anti_sweep_tripped = False
            self._anti_sweep_reason = ""
            self._anti_sweep_tripped_at = ""

    def _record_anti_sweep_event_unlocked(self, key: str, reason: str) -> bool:
        """Ghi nhận 1 key mới bị 429_zero_quota hoặc 401/403 suspended; bật cầu dao nếu vượt ngưỡng."""
        threshold = int(getattr(self, "anti_sweep_zero_quota_threshold", 0) or 0)
        if threshold <= 0 or not key:
            return False
        now = time.time()
        cutoff = now - float(getattr(self, "anti_sweep_window_s", 900.0) or 900.0)
        self._anti_sweep_events = [e for e in self._anti_sweep_events if e[0] >= cutoff]
        self._anti_sweep_events.append((now, key, reason))
        distinct_keys = {e[1] for e in self._anti_sweep_events}
        if len(distinct_keys) >= threshold and not self._anti_sweep_tripped:
            self._anti_sweep_tripped = True
            self._anti_sweep_tripped_at = datetime.now().isoformat(timespec="seconds")
            self._anti_sweep_reason = (
                f"Cầu dao Anti-Sweep đã NGẮT KHẨN CẤP: phát hiện {len(distinct_keys)} API key liên tiếp "
                f"bị Google khóa/hạ quota về 0 ({reason}) trong {int(self.anti_sweep_window_s // 60)} phút. "
                f"Đã dừng toàn bộ hàng đợi để bảo vệ các key còn lại — hãy kiểm tra Google AI Studio và dọn lại api_keys.txt."
            )
            return True
        return bool(self._anti_sweep_tripped)

    def _quarantine_zero_quota_key_unlocked(self, key: str, model: str, error: str) -> None:
        """Khóa ngay API key bị Google đặt quota vùng = 0 trên mọi model trong chu kỳ hiện tại."""
        self._check_and_reset_cycle()
        now_iso = datetime.now().isoformat(timespec="seconds")
        err_trunc = (error or "")[:500]
        models = list(dict.fromkeys([*self._all_configured_models(), model]))
        for m_all in models:
            pair = (key, m_all)
            self._exhausted.add(pair)
            self._exhausted_meta[pair] = {
                "reason": "429_zero_quota",
                "error": err_trunc,
                "at": now_iso,
            }
            self._idle_429_strikes.pop(pair, None)
            self._key_zero_regional_streak.pop(pair, None)
            self._clear_cooldown_unlocked(key, model=m_all)
            self._advance_sticky_cursor_past_unlocked(key, m_all)
        persist_cycles = int(getattr(self, "persistent_zero_quota_cycles", 0) or 0)
        if persist_cycles > 0:
            promoted = _record_zero_quota_cycle(
                self._exhausted_file.parent,
                key,
                self._current_cycle_date,
                threshold=persist_cycles,
                error=err_trunc,
            )
            if promoted:
                self._disabled_keys[key] = {
                    "key": key,
                    "key_tail": key[-4:] if len(key) > 6 else "***",
                    "kind": "persistent_zero_quota",
                    "status_code": 429,
                    "error": err_trunc,
                    "detected_at": now_iso,
                }
                self._apply_disabled_keys_unlocked()
        self._record_anti_sweep_event_unlocked(key, "429_zero_quota")

    def _quarantine_disabled_key(
        self,
        key: str,
        kind: str,
        status_code: int | None,
        error: str,
    ) -> None:
        """Khóa toàn bộ model và lưu API key bị vô hiệu hóa / suspended vào `disabled_keys.json` để tồn tại qua các chu kỳ sau."""
        entry = _record_disabled_key(
            self._exhausted_file.parent,
            key,
            kind=kind or "invalid_key",
            status_code=status_code,
            error=error,
        )
        with self._key_lock:
            self._check_and_reset_cycle()
            if entry:
                self._disabled_keys[key] = entry
            elif key not in self._disabled_keys:
                self._disabled_keys[key] = {
                    "key": key,
                    "key_tail": key[-4:] if len(key) > 6 else "***",
                    "kind": kind or "invalid_key",
                    "status_code": status_code,
                    "error": (error or "")[:500],
                    "detected_at": datetime.now().isoformat(timespec="seconds"),
                }
            self._apply_disabled_keys_unlocked()
            for m_all in self._all_configured_models():
                self._advance_sticky_cursor_past_unlocked(key, m_all)
            self._record_anti_sweep_event_unlocked(key, kind or "invalid_key")
            self._save_quota_state_unlocked()

    def _record_zero_regional_and_cooldown_unlocked(
        self,
        key: str,
        model: str,
        err_lower: str,
    ) -> float:
        """Đặt thời gian hạ nhiệt cho lỗi RPM theo vùng; leo thang lũy thừa nếu dự án bị quota_limit_value=0 kéo dài."""
        cd_s = max(_COOLDOWN_S, 65.0) if _COOLDOWN_S > 0 else _COOLDOWN_S
        if not (_COOLDOWN_S > 0 and self.backoff_max > 0.5 and _is_zero_quota_limit_token(err_lower)):
            self._set_cooldown(key, cd_s, model=model, reason="regional_rpm")
            return cd_s

        streak = self._key_zero_regional_streak.get((key, model), 0) + 1
        self._key_zero_regional_streak[(key, model)] = streak
        # Bảo toàn invariant BUG-040 trong 3 lần đầu (65s); chỉ leo thang mạnh từ lần thứ 4 liên tiếp vẫn limit=0
        if streak >= 6:
            cd_s = max(cd_s, 7200.0)
        elif streak == 5:
            cd_s = max(cd_s, 3600.0)
        elif streak == 4:
            cd_s = max(cd_s, 900.0)
        self._set_cooldown(key, cd_s, model=model, reason="regional_rpm")

        if streak >= 4:
            affected_models = sum(
                1 for (zk, _zm), cnt in self._key_zero_regional_streak.items()
                if zk == key and cnt >= 4
            )
            if affected_models >= 3:
                spread_cd = max(cd_s, 3600.0)
                for m_other in self._all_configured_models():
                    if m_other != model and (key, m_other) not in self._exhausted:
                        self._set_cooldown(key, spread_cd, model=m_other, reason="regional_rpm")
        return cd_s

    def _mark_exhausted(
        self,
        key: str,
        model: str,
        *,
        reason: str = "manual",
        error: str = "",
        disabled_kind: str = "",
    ) -> None:
        with self._key_lock:
            self._check_and_reset_cycle()
            self._exhausted.add((key, model))
            cur_rsn = (self._exhausted_meta.get((key, model)) or {}).get("reason")
            # Không ghi đè nhãn khóa thủ công nếu người dùng đã tự khóa key/cặp trong lúc request đang bay
            if cur_rsn in ("manual_key", "manual_pair") and reason != "invalid_key":
                self._save_quota_state_unlocked()
                return
            meta = {
                "reason": reason,
                "error": error[:500] if error else "",
                "at": datetime.now().isoformat(timespec="seconds"),
            }
            if disabled_kind:
                meta["disabled_kind"] = disabled_kind
            self._exhausted_meta[(key, model)] = meta
            self._advance_sticky_cursor_past_unlocked(key, model)
            self._save_quota_state_unlocked()

    def lock_quota(
        self,
        key: str,
        model: str | None = None,
        *,
        permanent: bool | None = None,
        note: str = "",
    ) -> int:
        """Khóa thủ công toàn bộ API key (`model is None`) hoặc 1 cặp `(key, model)` để hệ thống không gọi nữa.

        - Toàn bộ key (`model is None`): mặc định `permanent=True` (bền vững qua reset 15:00 VN cho tới khi người dùng tự mở).
        - Theo model (`model is not None`): mặc định `permanent=False` (khóa hết chu kỳ hiện tại tới 15:00 VN, trừ khi `permanent=True`).
        """
        if not key or not key.strip():
            raise ValueError("API key cần khóa không hợp lệ.")
        key = key.strip()
        model_clean = model.strip() if isinstance(model, str) and model.strip() else None
        eff_permanent = (True if model_clean is None else False) if permanent is None else bool(permanent)
        tail = key[-4:] if len(key) > 6 else "***"
        note_clean = (note or "").strip()[:500]

        with self._key_lock:
            self._check_and_reset_cycle()
            today = self._current_cycle_date
            cdate = "" if eff_permanent else today
            now_iso = datetime.now().isoformat(timespec="seconds")

            with _QUOTA_FILE_LOCK:
                lk, lp, _ = _load_manual_locked_keys_unlocked(
                    self._exhausted_file.parent, cycle_date=today
                )
                if model_clean is None:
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
                    for p in [pair for pair in lp if pair[0] == key]:
                        lp.pop(p, None)
                    targets = list(
                        dict.fromkeys([*self._all_configured_models(), *[m for (k2, m) in lp if k2 == key]])
                    )
                else:
                    default_note = (
                        f"Người dùng tự khóa thủ công cho {model_clean} (tới khi tự mở)"
                        if eff_permanent
                        else f"Người dùng tự khóa thủ công cho {model_clean} trong chu kỳ hôm nay (tới 15:00 VN)"
                    )
                    lp[(key, model_clean)] = {
                        "key": key,
                        "model": model_clean,
                        "key_tail": tail,
                        "note": note_clean or default_note,
                        "locked_at": now_iso,
                        "cycle_date": cdate,
                    }
                    targets = [model_clean]
                _save_manual_locked_keys_unlocked(self._exhausted_file.parent, lk, lp)
                self._manual_locked_keys = lk
                self._manual_locked_pairs = lp
                self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)

            self._apply_manual_locks_unlocked()
            self._clear_cooldown_unlocked(key, model=model_clean)
            for m_t in targets:
                self._advance_sticky_cursor_past_unlocked(key, m_t)
            self._save_quota_state_unlocked()
            return max(1, len(targets))

    def unlock_quota(
        self,
        key: str | None = None,
        model: str | None = None,
        *,
        include_disabled: bool = False,
        include_manual: bool = False,
    ) -> int:
        """Mở khóa trạng thái hết RPD / strikes_429 / cooldown / khóa thủ công cho (key, model) chỉ định.

        Khi mở khóa hàng loạt (`key is None`), mặc định vẫn GIỮ NGUYÊN:
        - Các key bị Google khóa/suspended (`disabled_keys.json` / `invalid_key`), trừ khi `include_disabled=True`.
        - Các key / model do người dùng tự khóa thủ công (`manual_locked_keys.json` / `manual_key` / `manual_pair`),
          trừ khi `include_manual=True`.
        """
        allow_unlock_disabled = bool(include_disabled or key is not None)
        allow_unlock_manual = bool(include_manual or key is not None)
        with self._key_lock:
            self._check_and_reset_cycle()
            unlocked = 0

            def _matches(k_val: str, m_val: str) -> bool:
                return (key is None or k_val == key) and (model is None or m_val == model)

            if allow_unlock_manual and (self._manual_locked_keys or self._manual_locked_pairs):
                with _QUOTA_FILE_LOCK:
                    lk, lp, pruned_ml = _load_manual_locked_keys_unlocked(
                        self._exhausted_file.parent, cycle_date=self._current_cycle_date
                    )
                    ml_removed = _remove_manual_locks_unlocked(lk, lp, key=key, model=model)
                    if ml_removed > 0 or pruned_ml:
                        _save_manual_locked_keys_unlocked(self._exhausted_file.parent, lk, lp)
                    self._manual_locked_keys = lk
                    self._manual_locked_pairs = lp
                    self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
                unlocked += ml_removed
            elif allow_unlock_manual:
                # Dù _manual_locked_* rỗng trong RAM, vẫn kiểm tra nếu trên đĩa vừa bị ghi
                self._sync_external_locks_unlocked()

            def _is_preserved_disabled(k_val: str, m_val: str) -> bool:
                rsn = (self._exhausted_meta.get((k_val, m_val)) or {}).get("reason")
                if k_val in self._manual_locked_keys or (k_val, m_val) in self._manual_locked_pairs:
                    return True
                if not allow_unlock_manual and rsn in ("manual_key", "manual_pair"):
                    return True
                if allow_unlock_disabled:
                    return False
                if k_val in self._disabled_keys:
                    return True
                return rsn == "invalid_key"

            if allow_unlock_disabled and self._disabled_keys:
                if key is not None:
                    if self._disabled_keys.pop(key, None) is not None:
                        unlocked += 1
                    _remove_disabled_keys(self._exhausted_file.parent, {key})
                else:
                    unlocked += len(self._disabled_keys)
                    self._disabled_keys.clear()
                    _remove_disabled_keys(self._exhausted_file.parent, None)
                self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)

            for pair in list(self._exhausted):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
                    unlocked += 1
            for pair in list(self._exhausted_meta):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._exhausted_meta.pop(pair, None)
            for pair in list(self._idle_429_strikes):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._idle_429_strikes.pop(pair, None)
                    unlocked = max(unlocked, 1)
            for pair in list(self._key_zero_regional_streak):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._key_zero_regional_streak.pop(pair, None)
                    unlocked = max(unlocked, 1)
            for pair in list(self._next_allowed_ts):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._next_allowed_ts.pop(pair, None)
            if key is None and model is None:
                if self._key_cooldown or self._pair_cooldown or self._model_outage_until:
                    unlocked = max(
                        unlocked,
                        len(self._key_cooldown),
                        len(self._pair_cooldown),
                        len(self._model_outage_until),
                    )
                self._pair_cooldown.clear()
                self._pair_cooldown_reason.clear()
                self._legacy_key_cooldown_keys.clear()
                self._key_cooldown_reason.clear()
                self._key_cooldown.clear()
                self._model_503_streak.clear()
                self._model_timeout_streak.clear()
                self._model_outage_until.clear()
                self._model_outage_set_at.clear()
                self._model_outage_strikes.clear()
                self._model_timeout_outage_strikes.clear()
                self._model_recovering.clear()
                self._model_outage_probe_owner.clear()
                self._outage_unlock_seq += 1
                for ev_o in self._model_outage_events.values():
                    ev_o.set()
                self._model_outage_events.clear()
                self._step_slow_model_until.clear()
                self._step_slow_model_set_at.clear()
                self._step_slow_strikes.clear()
                self._step_slow_recovering.clear()
                self._step_slow_probe_owner.clear()
            elif key is not None and model is None:
                if self._clear_cooldown_unlocked(key, model=None) > 0:
                    unlocked = max(unlocked, 1)
            elif key is not None and model is not None:
                if self._clear_cooldown_unlocked(key, model=model) > 0:
                    unlocked = max(unlocked, 1)
            else:
                for pair in [p for p in self._pair_cooldown if p[1] == model]:
                    if self._clear_cooldown_unlocked(pair[0], model=pair[1]) > 0:
                        unlocked = max(unlocked, 1)
                cleared_outage = False
                if model in self._model_outage_until:
                    cleared_outage = True
                self._model_503_streak.pop(model, None)
                self._model_timeout_streak.pop(model, None)
                self._model_outage_until.pop(model, None)
                self._model_outage_set_at.pop(model, None)
                self._model_outage_strikes.pop(model, None)
                self._model_timeout_outage_strikes.pop(model, None)
                self._model_recovering.discard(model)
                self._model_outage_probe_owner.pop(model, None)
                self._outage_unlock_seq += 1
                self._notify_model_outage_unlocked(model)
                if cleared_outage:
                    unlocked = max(unlocked, 1)
            self._apply_manual_locks_unlocked()
            self._save_quota_state_unlocked()
            return unlocked

    def probe_key_model(self, key: str, model: str) -> dict:
        """Gửi 1 request kiểm tra thực tế tới Google API cho cặp (key, model) để đối chiếu còn/hết RPD.

        - Tuyệt đối không gửi request nếu key/cặp đã bị người dùng khóa thủ công.
        - Không dùng cơ chế xoay key hay bỏ qua key đã đánh dấu _exhausted.
        - Nếu API phản hồi thành công -> mở khóa (key, model) và ghi nhận 1 RPD.
        - Nếu Google trả 429 -> phân biệt rõ QPS / RPM-TPM / Daily RPD và trả nguyên văn lỗi để đối chiếu.
        """
        with self._key_lock:
            self._check_and_reset_cycle()
            try:
                idx = self._api_keys.index(key) + 1
            except ValueError:
                idx = 1
            key_lbl = _format_key_label(idx, key)
            cell_rsn = (self._exhausted_meta.get((key, model)) or {}).get("reason")
            if (
                key in self._manual_locked_keys
                or (key, model) in self._manual_locked_pairs
                or cell_rsn in ("manual_key", "manual_pair")
            ):
                is_whole_key = key in self._manual_locked_keys or cell_rsn == "manual_key"
                return {
                    "ok": True,
                    "outcome": "manual_locked",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Đang khóa thủ công (không gửi request)",
                    "message": (
                        f"{key_lbl} đang được bạn TỰ KHÓA THỦ CÔNG"
                        + (" (cả key)" if is_whole_key else f" trên {model}")
                        + ". Hệ thống từ chối gửi request test tới Google để bảo vệ API key. Hãy bấm Mở khóa nếu bạn muốn dùng lại."
                    ),
                    "error": "",
                }
            sdk_client = self._get_or_create_client(key)

        wait_s, reserved_ts = self._reserve_specific_key_wait(key, model)
        if wait_s > 0:
            time.sleep(wait_s + 0.05)
        self._update_call_timestamp(key, model, reserved_ts, time.time())

        probe_kwargs: dict = {
            "model": model,
            "input": "Reply with OK.",
            "generation_config": {"max_output_tokens": 256},
            "store": False,
            "timeout": 25.0,
        }
        if _supports_automatic_continuation(getattr(sdk_client.interactions, "create", None)):
            probe_kwargs["automatic_continuation"] = False

        try:
            probe_resp = sdk_client.interactions.create(**probe_kwargs)
            hops = max(1, len(_extract_continuation_ids(probe_resp)))
            if hops > 1:
                self._record_extra_hops(key, model, hops - 1)
            self._increment_rpd(model, key, category="ok", count=hops)
            with self._key_lock:
                self._exhausted.discard((key, model))
                self._exhausted_meta.pop((key, model), None)
                self._idle_429_strikes.pop((key, model), None)
                self._key_zero_regional_streak.pop((key, model), None)
                if key in self._disabled_keys:
                    self._disabled_keys.pop(key, None)
                    _remove_disabled_keys(self._exhausted_file.parent, {key})
                    for m_all in self._all_configured_models():
                        if (self._exhausted_meta.get((key, m_all)) or {}).get("reason") == "invalid_key":
                            self._exhausted.discard((key, m_all))
                            self._exhausted_meta.pop((key, m_all), None)
                self._clear_cooldown_unlocked(key, model=model)
                self._save_quota_state_unlocked()
            return {
                "ok": True,
                "outcome": "available",
                "unlocked": True,
                "key_label": key_lbl,
                "model": model,
                "status_vi": "Còn RPD (API OK)",
                "message": f"{key_lbl} trên {model} vẫn CÒN RPD! Đã mở khóa và sẵn sàng sử dụng.",
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            err_str = _redact(f"{type(exc).__name__}: {exc}", self._api_keys)
            st_code = _status_of(exc)
            err_lower = err_str.lower()
            is_429 = (
                st_code == 429
                or "resource_exhausted" in err_lower
                or "resource has been exhausted" in err_lower
                or "exceeded a quota" in err_lower
                or "quota exceeded" in err_lower
                or "too_many_requests" in err_lower
            )
            if is_429:
                if _is_payload_qps_429(err_lower):
                    with self._key_lock:
                        self._key_qps_counts[(key, model)] = self._key_qps_counts.get((key, model), 0) + 1
                        self._save_quota_state_unlocked()
                    return {
                        "ok": True,
                        "outcome": "rate_limited_qps",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Bị giới hạn QPS tạm thời",
                        "message": f"{key_lbl} trên {model} gặp 429 QPS payload trùng lặp (chưa kết luận hết RPD).",
                        "error": err_str,
                    }
                if _is_regional_rpm_429(err_lower):
                    with self._key_lock:
                        self._key_regional_rpm_counts[(key, model)] = (
                            self._key_regional_rpm_counts.get((key, model), 0) + 1
                        )
                        if _is_zero_quota_limit_token(err_lower):
                            self._quarantine_zero_quota_key_unlocked(key, model, err_str)
                            self._save_quota_state_unlocked()
                            zero_quarantined = True
                        else:
                            self._record_zero_regional_and_cooldown_unlocked(key, model, err_lower)
                            self._save_quota_state_unlocked()
                            zero_quarantined = False
                    if zero_quarantined:
                        return {
                            "ok": True,
                            "outcome": "exhausted_rpd",
                            "unlocked": False,
                            "key_label": key_lbl,
                            "model": model,
                            "status_vi": "Project bị đặt quota vùng = 0 (nghi Warned)",
                            "message": (
                                f"{key_lbl} bị Google đặt hạn mức vùng = 0 ('quota_limit_value': '0') "
                                "— project có thể đang bị Warned/Restricted. Đã tự khóa trên mọi model "
                                "trong chu kỳ này để tránh gửi lặp."
                            ),
                            "error": err_str,
                        }
                    return {
                        "ok": True,
                        "outcome": "rate_limited_regional_rpm",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Giới hạn RPM theo vùng (chưa hết RPD)",
                        "message": (
                            f"{key_lbl} trên {model} gặp giới hạn RPM theo vùng "
                            f"('Request limit per minute for a region'), KHÔNG phải hết RPD ngày."
                        ),
                        "error": err_str,
                    }
                is_zero_quota_limit = _is_zero_quota_limit_token(err_lower)
                is_daily = is_zero_quota_limit or any(t in err_lower for t in (
                    "per day", "per_day", "perday", "requests per day", "requestsperday",
                    "tokensperday", "daily", "rpd", "limit: 0",
                ))
                is_rpm = (not is_zero_quota_limit) and any(t in err_lower for t in (
                    "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                    "tokensperminute", "rpm", "tpm",
                ))
                if is_rpm and not is_daily:
                    with self._key_lock:
                        cd_s = max(_COOLDOWN_S, 65.0) if _COOLDOWN_S > 0 else 0.0
                        self._set_cooldown(key, cd_s, model=model, reason="rpm")
                        self._save_quota_state_unlocked()
                    return {
                        "ok": True,
                        "outcome": "rate_limited_rpm",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Chạm giới hạn RPM/TPM tạm thời",
                        "message": f"{key_lbl} trên {model} đang chạm giới hạn theo phút (RPM/TPM), có thể vẫn còn RPD ngày.",
                        "error": err_str,
                    }
                if is_daily:
                    self._mark_exhausted(key, model, reason="429_daily", error=err_str)
                else:
                    self._mark_exhausted(key, model, reason="429_probe", error=err_str)
                return {
                    "ok": True,
                    "outcome": "exhausted_rpd",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Hết RPD (Google trả 429)",
                    "message": f"{key_lbl} trên {model} bị Google trả về 429: chưa dùng lại được lúc này.",
                    "error": err_str,
                }
            perm_kind = _classify_permanent_key_error(err_lower, st_code)
            if perm_kind is not None:
                self._quarantine_disabled_key(key, perm_kind, st_code, err_str)
                is_suspended = perm_kind in ("suspended_sa", "suspended_project")
                return {
                    "ok": True,
                    "outcome": "invalid_key",
                    "disabled_kind": perm_kind,
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Key bị Google khóa / suspended" if is_suspended else "Key lỗi (401/403)",
                    "message": (
                        f"{key_lbl} bị Google vô hiệu hóa/tạm ngưng ({perm_kind}). Đã cách ly vĩnh viễn trên mọi model (giữ qua reset 15:00 VN)."
                        if is_suspended
                        else f"{key_lbl} bị từ chối xác thực/quyền (401/403). Đã khóa trên mọi model."
                    ),
                    "error": err_str,
                }
            if st_code == 404:
                return {
                    "ok": True,
                    "outcome": "model_not_found",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Không tìm thấy model (404)",
                    "message": f"Model {model} không khả dụng cho {key_lbl} (404).",
                    "error": err_str,
                }
            if _error_consumes_rpd(err_str, st_code):
                self._increment_rpd(model, key, category="transient")
            return {
                "ok": True,
                "outcome": "transient",
                "unlocked": False,
                "key_label": key_lbl,
                "model": model,
                "status_vi": "Quá tải 503 / Lỗi mạng",
                "message": f"{key_lbl} trên {model} gặp lỗi tạm thời (503/Timeout/Mạng), chưa xác nhận được RPD.",
                "error": err_str,
            }

    @staticmethod
    def _build_http_options() -> dict | None:
        """Tạo http_options với read=None (không cắt timeout khi model đang suy nghĩ) nhưng giữ connect/write/pool timeout."""
        for mod_name in ("httpx2", "httpx"):
            try:
                mod = __import__(mod_name)
                timeout_cls = getattr(mod, "Timeout", None)
                if timeout_cls is not None:
                    return {
                        "client_args": {
                            "timeout": timeout_cls(timeout=None, connect=30.0, write=60.0, pool=30.0)
                        }
                    }
            except ImportError:
                continue
        return None

    def _get_or_create_client(self, key: str):
        """Lazy init (thread-safe ngoài `_key_lock`): chỉ tạo genai.Client khi key được dùng lần đầu, tiết kiệm RAM."""
        cached = self._clients.get(key)
        if cached is not None:
            return cached
        with self._client_init_lock:
            cached = self._clients.get(key)
            if cached is not None:
                return cached
            http_opts = self._build_http_options()
            if http_opts is not None:
                try:
                    c = self._genai.Client(api_key=key, http_options=http_opts)
                except TypeError:
                    c = self._genai.Client(api_key=key)
            else:
                c = self._genai.Client(api_key=key)
            try:
                c.interactions.sdk_configuration.retry_config = self._retry_config_cls("none", None, False)
            except Exception:
                pass
            self._clients[key] = c
            return c

    def _evict_client(self, key: str) -> None:
        """Loại bỏ client khỏi cache khi gặp timeout/lỗi kết nối để lượt gọi sau tạo kết nối HTTP sạch."""
        with self._key_lock:
            self._clients.pop(key, None)

    def _record_request(self, key: str, model: str | None = None, *, count_rpd: bool = True) -> None:
        """Ghi nhận request vào bộ đếm RPM sliding window và bộ đếm RPD trong ngày (thread-safe)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            now = time.time()
            self._rpm_tracker.setdefault(key, []).append(now)
            if model:
                self._model_rpm_tracker.setdefault((key, model), []).append(now)
                min_interval = get_model_min_interval_s(model, self.cfg)
                cur_allowed = self._next_allowed_ts.get((key, model), 0.0)
                if now + min_interval > cur_allowed:
                    self._next_allowed_ts[(key, model)] = now + min_interval
                if count_rpd:
                    self._increment_rpd_unlocked(model, key, category="ok")

    def _effective_rpd_stop_limit(self, model: str) -> int:
        """Trả về ngưỡng dừng mềm RPD OK cho một model (rpd_limit - rpd_soft_cap_margin, tối thiểu 1)."""
        rpd_lim = get_model_rpd_per_key(model, self.cfg)
        if rpd_lim <= 0:
            return 0
        margins = getattr(self, "rpd_soft_cap_margin", None) or {}
        if model in margins:
            margin = max(0, int(margins[model]))
        elif _is_lite_model(model):
            margin = max(0, int(margins.get("default_lite", 0)))
        else:
            margin = max(0, int(margins.get("default_non_lite", 0)))
        return max(1, rpd_lim - margin)

    def _increment_rpd_unlocked(
        self, model: str, key: str | None = None, *, category: str = "ok", count: int = 1
    ) -> None:
        """Tăng bộ đếm RPD (gọi bên trong _key_lock).

        Không tự ý khóa (key, model) vào _exhausted chỉ theo bộ đếm cục bộ vì các lỗi 503/Timeout
        có thể không bị Google AI Studio trừ RPD hoặc giới hạn thực tế của key có thể khác cấu hình.
        Chỉ Google 429 (đủ 3 lần), 401/403 hoặc đạt ngưỡng mềm local_ok_rpd (khi bật stop_at_local_ok_rpd) mới đưa (key, model) vào _exhausted.
        """
        inc = max(1, int(count or 1))
        self._rpd_counts[model] = self._rpd_counts.get(model, 0) + inc
        if key:
            pair = (key, model)
            used_on_key = self._key_rpd_counts.get(pair, 0) + inc
            self._key_rpd_counts[pair] = used_on_key
            if category == "ok":
                ok_used = self._key_ok_counts.get(pair, 0) + inc
                self._key_ok_counts[pair] = ok_used
                if getattr(self, "stop_at_local_ok_rpd", False):
                    rpd_lim = get_model_rpd_per_key(model, self.cfg)
                    soft_lim = self._effective_rpd_stop_limit(model)
                    if soft_lim > 0 and ok_used >= soft_lim and pair not in self._exhausted:
                        self._exhausted.add(pair)
                        cap_note = f"{ok_used}/{rpd_lim} RPD OK (ngưỡng mềm {soft_lim})" if soft_lim < rpd_lim else f"{ok_used}/{rpd_lim} RPD OK"
                        self._exhausted_meta[pair] = {
                            "reason": "local_ok_rpd",
                            "error": f"Đã đạt đủ {cap_note} trong chu kỳ",
                            "at": datetime.now().isoformat(timespec="seconds"),
                        }
                        self._idle_429_strikes.pop(pair, None)
                        self._key_zero_regional_streak.pop(pair, None)
                        self._clear_cooldown_unlocked(key, model=model)
                        self._advance_sticky_cursor_past_unlocked(key, model)
            else:
                self._key_transient_counts[pair] = self._key_transient_counts.get(pair, 0) + inc
        self._save_quota_state_unlocked()

    def _increment_rpd(
        self, model: str, key: str | None = None, *, category: str = "ok", count: int = 1
    ) -> None:
        """Tăng bộ đếm RPD khi request đã tiêu tốn lượt gọi trên Google Gemini (kể cả 200 OK, 503, Timeout, JSON lỗi)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            self._increment_rpd_unlocked(model, key, category=category, count=count)

    def _record_extra_hops(self, key: str | None, model: str, extra_hops: int) -> None:
        """Ghi nhận các hop bổ sung vào bộ đếm RPM/pacing nếu SDK chạy nhiều hop trong 1 lần gọi."""
        extras = max(0, int(extra_hops or 0))
        if not key or extras <= 0:
            return
        with self._key_lock:
            now = time.time()
            min_iv = get_model_min_interval_s(model, self.cfg)
            for _ in range(extras):
                self._rpm_tracker.setdefault(key, []).append(now)
                self._model_rpm_tracker.setdefault((key, model), []).append(now)
            if min_iv > 0:
                self._next_allowed_ts[(key, model)] = max(
                    self._next_allowed_ts.get((key, model), 0.0),
                    now + min_iv,
                )
            self._save_quota_state_unlocked()

    def _reserve_specific_key_wait(self, key: str, model: str) -> tuple[float, float]:
        """Đặt chỗ trước slot RPM cho một cặp (key, model) cụ thể (dùng cho probe hoặc continuation hop)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            now = time.time()
            ready_ts = self._earliest_ready_ts_unlocked(key, model, now)
            scheduled_ts = max(now, ready_ts)
            wait_s = max(0.0, scheduled_ts - now)
            min_interval = get_model_min_interval_s(model, self.cfg)
            self._rpm_tracker.setdefault(key, []).append(scheduled_ts)
            self._model_rpm_tracker.setdefault((key, model), []).append(scheduled_ts)
            if min_interval > 0:
                self._next_allowed_ts[(key, model)] = max(
                    self._next_allowed_ts.get((key, model), 0.0),
                    scheduled_ts + min_interval,
                )
            self._save_quota_state_unlocked()
            return wait_s, scheduled_ts

    def _rpm_count(self, key: str, model: str | None = None) -> int:
        """Đếm request của key (hoặc cặp key, model) trong 60s gần nhất, dọn entry cũ. Gọi bên trong _key_lock."""
        cutoff = time.time() - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S)
        if model is not None:
            pair = (key, model)
            if pair in self._model_rpm_tracker:
                self._model_rpm_tracker[pair] = [t for t in self._model_rpm_tracker[pair] if t > cutoff]
                return len(self._model_rpm_tracker[pair])
            return 0
        if key in self._rpm_tracker:
            self._rpm_tracker[key] = [t for t in self._rpm_tracker[key] if t > cutoff]
            return len(self._rpm_tracker[key])
        return 0

    def _get_cooldown_ts_unlocked(self, key: str, model: str) -> float:
        """Lấy mốc hết cooldown của cặp (key, model), có dự phòng cooldown toàn key legacy."""
        pair_cd = self._pair_cooldown.get((key, model), 0.0)
        key_cd = dict.get(self._key_cooldown, key, 0.0) if key in self._legacy_key_cooldown_keys else 0.0
        return max(pair_cd, key_cd)

    def _clear_cooldown_unlocked(self, key: str, model: str | None = None) -> int:
        """Xóa cooldown theo (key, model) hoặc toàn bộ key và đồng bộ lại mirror `_key_cooldown`."""
        removed = 0
        if model is None:
            for pair in [p for p in self._pair_cooldown if p[0] == key]:
                self._pair_cooldown.pop(pair, None)
                self._pair_cooldown_reason.pop(pair, None)
                removed += 1
            if key in self._legacy_key_cooldown_keys:
                self._legacy_key_cooldown_keys.discard(key)
                removed = max(removed, 1)
            self._key_cooldown_reason.pop(key, None)
            if dict.pop(self._key_cooldown, key, None) is not None:
                removed = max(removed, 1)
            return removed
        pair = (key, model)
        if self._pair_cooldown.pop(pair, None) is not None:
            removed = 1
        self._pair_cooldown_reason.pop(pair, None)
        now = time.time()
        rem_max = max(
            (ts for (pk, _), ts in self._pair_cooldown.items() if pk == key and ts > now),
            default=0.0,
        )
        if key in self._legacy_key_cooldown_keys:
            rem_max = max(rem_max, dict.get(self._key_cooldown, key, 0.0))
        if rem_max > now:
            dict.__setitem__(self._key_cooldown, key, rem_max)
        else:
            dict.pop(self._key_cooldown, key, None)
        return removed

    def _earliest_ready_ts_unlocked(self, key: str, model: str, now: float) -> float:
        """Tính thời điểm sớm nhất mà cặp (key, model) được phép gọi request tiếp theo (đảm bảo không vượt RPM và cách nhau >= min_interval_s)."""
        min_interval = get_model_min_interval_s(model, self.cfg)
        rpm_limit = get_model_rpm_per_key(model, self.cfg)
        ready = max(
            now,
            self._get_cooldown_ts_unlocked(key, model),
            self._next_allowed_ts.get((key, model), 0.0),
        )
        # Kiểm tra cửa sổ trượt 60s (+ đệm an toàn _RPM_WINDOW_SAFETY_S chống lệch đồng hồ & trễ mạng) của (key, model)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        pair = (key, model)
        cutoff = now - eff_window
        hist = sorted(t for t in self._model_rpm_tracker.get(pair, []) if t > cutoff)
        self._model_rpm_tracker[pair] = hist
        if len(hist) >= rpm_limit:
            # Phải chờ cho tới khi request cũ thứ (len - rpm_limit) trôi qua trọn cửa sổ an toàn
            oldest_blocking = hist[len(hist) - rpm_limit]
            ready = max(ready, oldest_blocking + eff_window)
        if hist and min_interval > 0:
            ready = max(ready, hist[-1] + min_interval)
        return ready

    def _should_skip_cooled_model_unlocked(
        self,
        cur_model: str,
        downstream_models: list[str],
        skip: set[str] | None,
        now: float,
    ) -> bool:
        """Trả True nếu mọi key còn lại trên `cur_model` đều đang kẹt cooldown (> 1s) trong khi model dự phòng sẵn sàng sớm hơn."""
        if not downstream_models:
            return False
        cands = [
            k for k in self._api_keys
            if (k, cur_model) not in self._exhausted and (not skip or k not in skip)
        ]
        if not cands:
            return False
        if not all(self._get_cooldown_ts_unlocked(k, cur_model) > now for k in cands):
            return False
        cur_earliest = min(self._earliest_ready_ts_unlocked(k, cur_model, now) for k in cands)
        if cur_earliest - now <= 1.0:
            return False
        for fb_m in downstream_models:
            for k in self._api_keys:
                if (k, fb_m) in self._exhausted:
                    continue
                fb_rts = self._earliest_ready_ts_unlocked(k, fb_m, now)
                if fb_rts <= now + 1.0 or fb_rts < cur_earliest - 1.0:
                    return True
        return False

    def _get_cooldown_reason_unlocked(self, key: str, model: str) -> str:
        """Lấy nguyên nhân cooldown của cặp (key, model) hoặc toàn key legacy (gọi trong `_key_lock`)."""
        reason = self._pair_cooldown_reason.get((key, model), "")
        if not reason and key in self._legacy_key_cooldown_keys:
            reason = self._key_cooldown_reason.get(key, "")
        return reason

    def _all_remaining_keys_in_regional_cooldown_unlocked(
        self,
        cur_model: str,
        ordered_models: list[str],
        model_idx: int,
        skip: set[str] | None,
        now: float,
    ) -> bool:
        """Trả True nếu mọi key khả dụng còn lại trên `cur_model` đều đang cooldown sâu do RPM vùng (> 15s)
        hoặc một model ưu tiên đứng trước trong chuỗi sẽ sẵn sàng sớm hơn/cùng lúc, tránh ngủ lặp theo từng model."""
        cands = [
            k for k in self._api_keys
            if (k, cur_model) not in self._exhausted and (not skip or k not in skip)
        ]
        if not cands:
            return False
        for k in cands:
            if self._get_cooldown_ts_unlocked(k, cur_model) <= now + 1.0:
                return False
            if self._get_cooldown_reason_unlocked(k, cur_model) != "regional_rpm":
                return False
        cur_earliest = min(self._earliest_ready_ts_unlocked(k, cur_model, now) for k in cands)
        if cur_earliest - now > 15.0:
            return True
        for prev_m in ordered_models[:model_idx]:
            for k in self._api_keys:
                if (k, prev_m) in self._exhausted:
                    continue
                if self._earliest_ready_ts_unlocked(k, prev_m, now) <= cur_earliest + 1.0:
                    return True
        return False

    def _set_cooldown(
        self,
        key: str,
        duration_s: float | None = None,
        *,
        model: str | None = None,
        reason: str = "",
    ) -> None:
        """Đặt cooldown cho cặp (key, model) (hoặc toàn key khi model=None) sau khi bị 429."""
        cd = _COOLDOWN_S if duration_s is None else duration_s
        if cd > 0:
            until = time.time() + cd
            if model is not None:
                pair = (key, model)
                self._pair_cooldown[pair] = max(self._pair_cooldown.get(pair, 0.0), until)
                if reason:
                    self._pair_cooldown_reason[pair] = reason
                dict.__setitem__(
                    self._key_cooldown,
                    key,
                    max(dict.get(self._key_cooldown, key, 0.0), until),
                )
            else:
                self._legacy_key_cooldown_keys.add(key)
                dict.__setitem__(
                    self._key_cooldown,
                    key,
                    max(dict.get(self._key_cooldown, key, 0.0), until),
                )
                if reason:
                    self._key_cooldown_reason[key] = reason

    def _next_key_client(self) -> tuple[str, any]:
        with self._key_lock:
            k = self._api_keys[self._key_index % len(self._api_keys)]
            self._key_index += 1
            return k, self._get_or_create_client(k)

    def _is_suspected_zero_regional_unlocked(self, key: str, model: str) -> bool:
        """Trả True nếu cặp (key, model) đang có chuỗi lỗi quota_limit_value=0 theo vùng mà chưa có lượt OK."""
        pair = (key, model)
        return (
            self._key_ok_counts.get(pair, 0) == 0
            and self._key_zero_regional_streak.get(pair, 0) >= 1
        )

    def _advance_sticky_cursor_past_unlocked(self, key: str, model: str) -> None:
        """Ở chế độ sticky, tiến con trỏ của `model` sang key kế tiếp sau `key` khi key vừa bị khóa/hạ nhiệt 429."""
        if getattr(self, "key_selection_strategy", "round_robin") != "sticky":
            return
        n = len(self._api_keys)
        if n <= 1:
            return
        try:
            idx = self._api_keys.index(key)
        except ValueError:
            return
        if self._model_cursor.get(model, 0) % n == idx:
            self._model_cursor[model] = (idx + 1) % n

    def _acquire_paced_key_client_with_ts(
        self, model: str, skip: set[str] | None = None
    ) -> tuple[str | None, any, float, float]:
        """Chọn API key TUẦN TỰ cho `model`: ưu tiên key khỏe sẵn sàng ngay từ con trỏ model,
        đẩy các key nghi quota_limit_value=0 vùng xuống sau key khỏe, nếu mọi key còn lại
        đều đang chờ RPM/cooldown thì chọn key sẵn sàng sớm nhất.

        - Bỏ qua các cặp (key, model) đã hết RPD và các key trong `skip` (đã thử trong vòng hiện tại).
        - Đặt chỗ (reserve) thời điểm gọi để mỗi (key, model) không bao giờ vượt RPM / min_interval_s.
        - Khởi tạo genai.Client() bên ngoài `_key_lock` để không chặn luồng khác và không ăn vào cửa sổ pacing.
        Trả về (key, client, wait_seconds, scheduled_ts); nếu không còn key phù hợp, trả về (None, None, 0.0, 0.0).
        """
        with self._key_lock:
            self._check_and_reset_cycle()
            n = len(self._api_keys)
            if n == 0:
                return None, None, 0.0, 0.0
            now = time.time()
            is_sticky = getattr(self, "key_selection_strategy", "round_robin") == "sticky"
            start = self._model_cursor.get(model, 0) % n
            chosen_idx: int | None = None
            chosen_ready_ts: float = 0.0
            suspect_ready_idx: int | None = None
            suspect_wait_idx: int | None = None
            suspect_wait_ts: float = 0.0

            for off in range(n):
                idx = (start + off) % n
                cand = self._api_keys[idx]
                if (cand, model) in self._exhausted:
                    continue
                if skip and cand in skip:
                    continue
                ready_ts = self._earliest_ready_ts_unlocked(cand, model, now)
                is_zero_suspect = self._is_suspected_zero_regional_unlocked(cand, model)
                if is_zero_suspect:
                    if ready_ts <= now:
                        if suspect_ready_idx is None:
                            suspect_ready_idx = idx
                    elif suspect_wait_idx is None or ready_ts < suspect_wait_ts:
                        suspect_wait_idx = idx
                        suspect_wait_ts = ready_ts
                    continue
                if is_sticky:
                    # Chế độ Sticky-Key: bám chặt key khỏe đầu tiên (kể cả phải chờ min_interval_s)
                    # từ con trỏ model hiện tại; nhưng nếu key đang trong thời gian hạ nhiệt phạt 429
                    # (`cd_ts > now`) thì tạm xếp dự phòng và ưu tiên key khỏe kế tiếp không bị cooldown.
                    cd_ts = self._get_cooldown_ts_unlocked(cand, model)
                    if cd_ts <= now:
                        chosen_idx = idx
                        chosen_ready_ts = max(now, ready_ts)
                        break
                    if chosen_idx is None or ready_ts < chosen_ready_ts:
                        chosen_idx = idx
                        chosen_ready_ts = ready_ts
                    continue
                if ready_ts <= now:
                    chosen_idx = idx
                    chosen_ready_ts = now
                    break
                if chosen_idx is None or ready_ts < chosen_ready_ts:
                    chosen_idx = idx
                    chosen_ready_ts = ready_ts

            if chosen_idx is None:
                if suspect_ready_idx is not None:
                    chosen_idx = suspect_ready_idx
                    chosen_ready_ts = now
                elif suspect_wait_idx is not None:
                    chosen_idx = suspect_wait_idx
                    chosen_ready_ts = suspect_wait_ts
            elif (
                chosen_ready_ts > now + 20.0
                and suspect_ready_idx is not None
                and self._key_zero_regional_streak.get((self._api_keys[suspect_ready_idx], model), 0) < 3
            ):
                # Chỉ fallback sang key nghi 0 quota vùng khi streak < 3 và key khỏe phải chờ > 20s
                chosen_idx = suspect_ready_idx
                chosen_ready_ts = now

            if chosen_idx is None:
                return None, None, 0.0, 0.0

            k = self._api_keys[chosen_idx]
            # Chế độ sticky giữ nguyên con trỏ ở key đang bám; chế độ round_robin tiến sang key kế tiếp
            self._model_cursor[model] = chosen_idx if is_sticky else ((chosen_idx + 1) % n)

            min_interval = get_model_min_interval_s(model, self.cfg)
            scheduled_ts = max(now, chosen_ready_ts)
            wait_s = max(0.0, scheduled_ts - now)

            # Đặt chỗ trước (pre-reserve) timestamp để không bao giờ vượt RPM của (key, model)
            self._rpm_tracker.setdefault(k, []).append(scheduled_ts)
            self._model_rpm_tracker.setdefault((k, model), []).append(scheduled_ts)
            if min_interval > 0:
                self._next_allowed_ts[(k, model)] = max(
                    self._next_allowed_ts.get((k, model), 0.0),
                    scheduled_ts + min_interval,
                )
            self._save_quota_state_unlocked()
            need_init = k not in self._clients

        sdk_client = self._get_or_create_client(k)
        if need_init and wait_s == 0.0:
            actual_now = time.time()
            if actual_now > scheduled_ts + 0.02:
                self._update_call_timestamp(k, model, scheduled_ts, actual_now)
                scheduled_ts = actual_now

        return k, sdk_client, wait_s, scheduled_ts

    def _acquire_paced_key_client(
        self, model: str, skip: set[str] | None = None
    ) -> tuple[str | None, any, float]:
        """Wrapper giữ nguyên chữ ký 3-tuple (key, client, wait_seconds)."""
        k, client, wait_s, _ = self._acquire_paced_key_client_with_ts(model, skip=skip)
        return k, client, wait_s

    def _update_call_timestamp_unlocked(
        self, key: str, model: str, reserved_ts: float, actual_ts: float
    ) -> None:
        """Phiên bản không khóa của `_update_call_timestamp` (gọi khi đã giữ `self._key_lock`)."""
        if actual_ts <= reserved_ts:
            return
        for tracker in (
            self._rpm_tracker.get(key),
            self._model_rpm_tracker.get((key, model)),
        ):
            if tracker:
                try:
                    idx = tracker.index(reserved_ts)
                    tracker[idx] = actual_ts
                except ValueError:
                    tracker.append(actual_ts)
                tracker.sort()
        min_interval = get_model_min_interval_s(model, self.cfg)
        if min_interval > 0:
            cur_allowed = self._next_allowed_ts.get((key, model), 0.0)
            if actual_ts + min_interval > cur_allowed:
                self._next_allowed_ts[(key, model)] = actual_ts + min_interval
        self._save_quota_state_unlocked()

    def _update_call_timestamp(self, key: str, model: str, reserved_ts: float, actual_ts: float) -> None:
        """Cập nhật timestamp thực tế khi request bắt đầu chạy (tránh trôi RPM do chờ semaphore/sleep)."""
        if actual_ts <= reserved_ts:
            return
        with self._key_lock:
            self._update_call_timestamp_unlocked(key, model, reserved_ts, actual_ts)

    def _other_rpm_timestamps_unlocked(
        self, key: str, model: str, scheduled_ts: float, now: float
    ) -> list[float]:
        """Lấy danh sách timestamp anh em (loại đúng 1 bản sao `scheduled_ts` của luồng hiện tại) trong cửa sổ hiệu dụng."""
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        cutoff = now - eff_window - 5.0
        raw = sorted(t for t in self._model_rpm_tracker.get((key, model), []) if t > cutoff)
        siblings: list[float] = []
        removed_self = False
        for ts in raw:
            if not removed_self and abs(ts - scheduled_ts) <= 1e-9:
                removed_self = True
                continue
            siblings.append(ts)
        return siblings

    def _sibling_pacing_wait_unlocked(
        self, key: str, model: str, scheduled_ts: float, now: float
    ) -> float:
        """Tính thời gian phải chờ thêm dưới `_key_lock` để tôn trọng `min_interval_s` và `rpm_limit`
        khi có slot anh em trên cùng `(key, model)` đã chạy hoặc đặt chỗ trước/tới hạn."""
        siblings = self._other_rpm_timestamps_unlocked(key, model, scheduled_ts, now)
        if not siblings:
            return 0.0
        # Chỉ xét slot anh em được đặt chỗ trước/cùng lúc với slot hiện tại hoặc đã tới hạn (<= now + 0.02),
        # bảo đảm thứ tự tất định và tránh hai luồng nhảy cóc vô hạn qua đầu nhau.
        blocking = [ts for ts in siblings if ts <= scheduled_ts + 1e-6 or ts <= now + 0.02]
        if not blocking:
            return 0.0
        min_interval = get_model_min_interval_s(model, self.cfg)
        rpm_limit = get_model_rpm_per_key(model, self.cfg)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        tol = min(0.02, min_interval * 0.1) if min_interval > 0 else 0.02
        need_wait = 0.0
        if min_interval > 0:
            latest = blocking[-1]
            if latest + min_interval > now + tol:
                need_wait = max(need_wait, (latest + min_interval) - now)
        if rpm_limit > 0:
            recent = [ts for ts in blocking if ts > now - eff_window]
            if len(recent) >= rpm_limit:
                oldest_blocking = recent[len(recent) - rpm_limit]
                if oldest_blocking + eff_window > now + 0.02:
                    need_wait = max(need_wait, (oldest_blocking + eff_window) - now)
        return need_wait

    def _has_sibling_pacing_conflict_unlocked(
        self, key: str, model: str, scheduled_ts: float, now_pre_call: float
    ) -> bool:
        """Kiểm tra ngay trước lúc gọi API xem có slot anh em nào khiến lượt gọi tại `now_pre_call`
        vi phạm `min_interval_s` hoặc `rpm_limit` hay không (gọi trong `self._key_lock`)."""
        siblings = self._other_rpm_timestamps_unlocked(key, model, scheduled_ts, now_pre_call)
        if not siblings:
            return False
        min_interval = get_model_min_interval_s(model, self.cfg)
        rpm_limit = get_model_rpm_per_key(model, self.cfg)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        tol = min(0.02, min_interval * 0.1) if min_interval > 0 else 0.02
        if min_interval > 0:
            low_bound = now_pre_call - min_interval + tol
            high_bound = now_pre_call + 0.02
            for ts in siblings:
                if low_bound <= ts <= high_bound:
                    return True
        if rpm_limit > 0:
            recent = [ts for ts in siblings if (now_pre_call - eff_window) < ts <= (now_pre_call + 0.02)]
            if len(recent) >= rpm_limit:
                return True
        return False

    def _release_reserved_slot(self, key: str, model: str, reserved_ts: float) -> None:
        """Hoàn trả slot đã đặt chỗ nếu key bị đánh dấu cạn/cooldown trong lúc luồng đang ngủ chờ."""
        with self._key_lock:
            for tracker in (
                self._rpm_tracker.get(key),
                self._model_rpm_tracker.get((key, model)),
            ):
                if tracker:
                    try:
                        tracker.remove(reserved_ts)
                    except ValueError:
                        pass
            min_interval = get_model_min_interval_s(model, self.cfg)
            pair = (key, model)
            if min_interval > 0 and pair in self._next_allowed_ts:
                cur_allowed = self._next_allowed_ts[pair]
                if cur_allowed <= reserved_ts + min_interval + 1e-3:
                    hist = self._model_rpm_tracker.get(pair) or []
                    if not hist:
                        self._next_allowed_ts.pop(pair, None)
                    else:
                        reverted = max(hist) + min_interval
                        if reverted <= time.time():
                            self._next_allowed_ts.pop(pair, None)
                        else:
                            self._next_allowed_ts[pair] = reverted
            self._save_quota_state_unlocked()

    def _has_available_key(self, model: str) -> bool:
        with self._key_lock:
            self._check_and_reset_cycle()
            return any((k, model) not in self._exhausted for k in self._api_keys)

    def _get_available_key_client(self, model: str, *, wait: bool = True) -> tuple[str, any] | tuple[None, None]:
        k, client, wait_s = self._acquire_paced_key_client(model)
        if k is None:
            return None, None
        if wait and wait_s > 0:
            time.sleep(wait_s)
        return k, client

    def _key_label(self, key: str) -> str:
        """Nhãn hiển thị an toàn của API key trong log (chỉ số thứ tự và 4 ký tự cuối)."""
        try:
            idx = self._api_keys.index(key) + 1
        except ValueError:
            idx = 1
        tail = key[-4:] if key and len(key) > 6 else "***"
        return f"Key #{idx} (...{tail})"

    def _gen_config(self, step: str, model_name: str = "", *, timeout_retries: int | None = None) -> dict:
        g = self.cfg["gemini"]
        gc: dict = {}
        by_model = g.get("thinking_level_by_model") or {}
        lvl = None
        if isinstance(by_model, dict) and model_name in by_model:
            per_m = by_model[model_name]
            if isinstance(per_m, dict):
                lvl = per_m.get(step)
            elif isinstance(per_m, str):
                lvl = per_m
        if not lvl:
            step_lvl = (g.get("thinking_level") or {}).get(step)
            # thinking_level mặc định chỉ áp dụng cho dòng 3.x/4.x không phải flash-lite
            # (giữ flash-lite ở mức minimal mặc định trừ khi khai báo riêng trong thinking_level_by_model).
            if step_lvl and not model_name.startswith("gemini-2.") and "lite" not in (model_name or "").lower():
                lvl = step_lvl
        raw_tls_to = getattr(self._tls_timeout_retries, "value", 0)
        eff_to_retries = (
            (int(raw_tls_to) if isinstance(raw_tls_to, (int, float)) and not isinstance(raw_tls_to, bool) else 0)
            if timeout_retries is None
            else int(timeout_retries)
        )
        if lvl and eff_to_retries >= 1 and self.adaptive_thinking_on_timeout:
            lvl_low = str(lvl).strip().lower()
            if lvl_low == "high":
                lvl = "medium"
            elif lvl_low == "medium":
                lvl = "low"
        if lvl and not model_name.startswith("gemini-2."):
            gc["thinking_level"] = lvl
        if g.get("max_output_tokens"):
            gc["max_output_tokens"] = int(g["max_output_tokens"])
        if g.get("temperature") is not None:
            gc["temperature"] = float(g["temperature"])
        return gc

    def _compute_call_timeout_s(
        self,
        model_name: str,
        system: str,
        prompt: str,
        timeout_retries: int = 0,
        *,
        step: str | None = None,
    ) -> float | None:
        """Tính timeout cho 1 lượt gọi API; trả về None nếu cấu hình tắt timeout (chờ tới khi model trả kết quả)."""
        base = get_model_timeout_s(model_name, self.cfg)
        if base is None:
            return None
        step_cap: float | None = None
        if (
            step
            and step in self.timeout_s_by_step
            and self.backoff_max > 0.5
            and not self._is_prioritized_primary_model(model_name, step)
        ):
            step_cap = float(self.timeout_s_by_step[step])
            base = min(base, step_cap)
        total_chars = len(system or "") + len(prompt or "")
        eff = base
        if total_chars > 25_000:
            eff += min(120.0, ((total_chars - 25_000) / 10_000.0) * 30.0)
        if timeout_retries > 0:
            cap = min(900.0, step_cap * 1.5) if step_cap is not None else max(900.0, eff)
            for _ in range(timeout_retries):
                eff = min(cap, max(eff * 1.35, eff + min(60.0, base)))
        elif step_cap is not None:
            eff = min(eff, step_cap + 30.0)
        return round(max(1.0, eff), 1)

    def _should_use_background(
        self,
        eff_timeout: float | None,
        sdk_client,
        *,
        force_bg: bool | None = None,
        model_name: str = "",
    ) -> bool:
        """Quyết định có dùng background=True (store=True + poll) để tránh trần 600s / đứt HTTP đồng bộ hay không."""
        inter = getattr(sdk_client, "interactions", None)
        if not inter or not callable(getattr(inter, "get", None)):
            return False
        if self.background_execution == "never":
            return False
        if self.background_execution == "always":
            return True
        if force_bg is not None:
            return bool(force_bg)
        if eff_timeout is None or float(eff_timeout) >= self.background_min_timeout_s:
            return True
        return bool(
            model_name
            and model_name in self.background_models
            and float(eff_timeout) >= 60.0
        )

    @staticmethod
    def _safe_cleanup_interaction(sdk_client, interaction_id: str | None, *, cancel: bool = False) -> None:
        """Hủy (nếu đang chạy) và xóa bản ghi background interaction trên server Google (best-effort)."""
        if not interaction_id:
            return
        inter = getattr(sdk_client, "interactions", None)
        if not inter:
            return
        if cancel:
            cancel_fn = getattr(inter, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn(id=interaction_id, timeout=5.0)
                except Exception:
                    pass
        delete_fn = getattr(inter, "delete", None)
        if callable(delete_fn):
            try:
                delete_fn(id=interaction_id, timeout=5.0)
            except Exception:
                pass

    def _compose_wire_inputs(self, system: str, prompt: str) -> tuple[str, str | None]:
        """Đóng gói (input, system_instruction) gửi lên Interactions API.

        Khi `inline_system_instruction=True` (mặc định): gộp nguyên tắc hệ thống vào cuối `input`
        (sau nội dung văn bản gốc riêng biệt của từng file) và BỎ trường `system_instruction` tĩnh,
        ngăn cổng Google gom hash QPS chéo mọi file/bước/model/key trên cùng một chuỗi system tĩnh.
        Bản ghi log JSON trên đĩa và `_differentiate_request_payload` vẫn giữ nguyên `system`/`prompt` gốc sạch.
        """
        sys_raw = system or ""
        prm_raw = prompt or ""
        if self.inline_system_instruction:
            sys_clean = sys_raw.strip()
            prm_clean = prm_raw.strip()
            if sys_clean:
                if prm_clean:
                    return f"{prm_clean}\n\n## NGUYÊN TẮC NGHIỆP VỤ CHUNG\n{sys_clean}", None
                return sys_clean, None
            return prm_raw, None
        return prm_raw, (sys_raw if sys_raw else None)

    def _call_background(
        self,
        sdk_client,
        model_name: str,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        eff_timeout: float | None,
        cancel_ev: threading.Event | None,
    ) -> tuple[str, dict, object]:
        """Tạo và theo dõi interaction chạy nền (tránh lỗi 504 deadline_exceeded ở mốc 600s đồng bộ)."""
        t_start = time.monotonic()
        deadline_ts = (t_start + float(eff_timeout)) if eff_timeout is not None else None
        create_timeout = min(60.0, float(eff_timeout)) if eff_timeout is not None else 60.0
        wire_input, wire_system = self._compose_wire_inputs(system, prompt)
        bg_kwargs: dict = {
            "model": model_name,
            "input": wire_input,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "generation_config": self._gen_config(step, model_name),
            "background": True,
            "store": True,
            "timeout": float(create_timeout),
        }
        if wire_system is not None:
            bg_kwargs["system_instruction"] = wire_system
        try:
            resp = sdk_client.interactions.create(**bg_kwargs)
        except Exception as exc:  # noqa: BLE001
            st_c = _status_of(exc)
            low = str(exc).lower()
            if (st_c == 400 or isinstance(exc, TypeError)) and ("background" in low or "store" in low):
                raise _BackgroundUnsupported() from exc
            raise

        self._tls_used_background.value = True
        interaction_id = getattr(resp, "id", None)
        status = str(getattr(resp, "status", "") or "").lower()
        base_poll = max(0.01, float(self.background_poll_interval_s))
        get_transient_errs = 0
        queued_since = time.monotonic() if status == "queued" else None
        allow_queue_watchdog = (
            self.background_queue_timeout_s >= 10.0
            and (eff_timeout is None or float(eff_timeout) >= 180.0)
        )

        try:
            while status in ("in_progress", "queued") and interaction_id:
                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                if deadline_ts is not None and time.monotonic() >= deadline_ts:
                    raise TimeoutError(
                        f"Request timed out after {eff_timeout}s waiting for background interaction."
                    )
                if allow_queue_watchdog and status == "queued":
                    if queued_since is None:
                        queued_since = time.monotonic()
                    else:
                        queued_dur = time.monotonic() - queued_since
                        if queued_dur >= self.background_queue_timeout_s:
                            raise TimeoutError(
                                f"Background interaction remained queued for {round(queued_dur, 1)}s without starting."
                            )
                else:
                    queued_since = None

                elapsed = time.monotonic() - t_start
                if elapsed < 15.0:
                    poll_sleep = min(base_poll, 1.5)
                elif elapsed < 60.0:
                    poll_sleep = base_poll
                else:
                    poll_sleep = min(6.0, max(base_poll, min(4.5, base_poll * 1.5)))

                if deadline_ts is not None:
                    rem = deadline_ts - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(
                            f"Request timed out after {eff_timeout}s waiting for background interaction."
                        )
                    wait_dur = min(poll_sleep, rem)
                else:
                    wait_dur = poll_sleep

                if cancel_ev is not None:
                    if cancel_ev.wait(timeout=wait_dur):
                        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                else:
                    time.sleep(wait_dur)

                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                if deadline_ts is not None:
                    rem = deadline_ts - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(
                            f"Request timed out after {eff_timeout}s waiting for background interaction."
                        )
                    poll_http_timeout = min(30.0, max(5.0, rem))
                else:
                    poll_http_timeout = 30.0

                try:
                    resp = sdk_client.interactions.get(id=interaction_id, timeout=float(poll_http_timeout))
                    get_transient_errs = 0
                    status = str(getattr(resp, "status", "") or "").lower()
                    if status == "queued":
                        if queued_since is None:
                            queued_since = time.monotonic()
                    else:
                        queued_since = None
                except Exception as get_exc:  # noqa: BLE001
                    get_low = str(get_exc).lower()
                    get_st = _status_of(get_exc)
                    is_get_retryable = (
                        is_transient(get_exc)
                        or _is_timeout_error(get_exc, get_low, get_st)
                        or _is_connection_error(get_exc, get_low)
                    )
                    get_transient_errs += 1
                    if not is_get_retryable or get_transient_errs > 10:
                        raise
                    err_wait = min(5.0, 0.5 * get_transient_errs, base_poll if base_poll >= 0.4 else 0.1)
                    if deadline_ts is not None:
                        rem = deadline_ts - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError(
                                f"Request timed out after {eff_timeout}s waiting for background interaction."
                            ) from get_exc
                        err_wait = min(err_wait, rem)
                    if cancel_ev is not None:
                        if cancel_ev.wait(timeout=err_wait):
                            raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.") from get_exc
                    else:
                        time.sleep(err_wait)

            if status == "cancelled":
                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                raise _BackgroundInteractionError("Background interaction was cancelled on server.", status_code=503)

            if status == "failed":
                _raise_failed_background_interaction(resp)

            text = _extract_interaction_text(resp)
            usage = _extract_interaction_usage(resp)
            return text, usage, getattr(resp, "status", None)
        finally:
            self._safe_cleanup_interaction(
                sdk_client,
                interaction_id,
                cancel=(status in ("in_progress", "queued")),
            )

    def _call_background_stream(
        self,
        sdk_client,
        model_name: str,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        eff_timeout: float | None,
        cancel_ev: threading.Event | None,
    ) -> tuple[str, dict, object]:
        """Chạy interaction nền kèm SSE streaming (`background=True, stream=True, store=True`).

        Vượt trần cứng 600s của lời gọi tiền cảnh phía Google mà không cần spam GET poll 3s/lần;
        tự động nối lại luồng bằng `interactions.get(id=..., stream=True, last_event_id=...)` khi
        kết nối SSE đứt/hết hạn proxy giữa chừng, giữ watchdog `queued` (`background_queue_timeout_s`)
        và trần tổng (`background_min_wait_s`), cập nhật tiến độ trực tiếp và dọn `cancel`/`delete`
        trong `finally:`.
        """
        t_start = time.monotonic()
        deadline_ts = (t_start + float(eff_timeout)) if eff_timeout is not None else None
        allow_queue_watchdog = (
            self.background_queue_timeout_s >= 10.0
            and (eff_timeout is None or float(eff_timeout) >= 180.0)
        )
        progress_cb = getattr(self._tls_progress_cb, "value", None)

        interaction_id: str | None = None
        last_event_id: str | None = None
        status = "in_progress"
        last_interaction: object | None = None
        text_parts: list[str] = []
        text_chars = 0
        thought_chars = 0
        stream_phase = "connecting"
        reconnects = 0
        queued_since: float | None = None
        completed_or_terminal = False
        active_stream: object | None = None

        def _close_active_stream() -> None:
            nonlocal active_stream
            st_obj = active_stream
            active_stream = None
            if st_obj is not None:
                close_fn = getattr(st_obj, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

        def _emit_progress(phase_name: str, *, force: bool = False) -> None:
            if callable(progress_cb):
                try:
                    progress_cb(
                        {
                            "background": True,
                            "stream": True,
                            "stream_phase": phase_name,
                            "stream_text_chars": text_chars,
                            "stream_thought_chars": thought_chars,
                            "stream_reconnects": reconnects,
                        },
                        force=force,
                    )
                except Exception:
                    pass

        def _check_deadlines() -> None:
            check_not_cancelled(cancel_ev)
            now_m = time.monotonic()
            if deadline_ts is not None and now_m >= deadline_ts:
                raise TimeoutError(
                    f"Background stream timed out after {eff_timeout}s waiting for completion."
                )
            if allow_queue_watchdog and status == "queued" and queued_since is not None:
                queued_dur = now_m - queued_since
                if queued_dur >= self.background_queue_timeout_s:
                    raise TimeoutError(
                        f"Background interaction remained queued for {round(queued_dur, 1)}s without starting."
                    )

        def _next_stream_timeout() -> object:
            _check_deadlines()
            now_m = time.monotonic()
            bounds: list[float] = []
            if self.stream_idle_timeout_s is not None:
                bounds.append(float(self.stream_idle_timeout_s))
            if deadline_ts is not None:
                bounds.append(max(1.0, deadline_ts - now_m))
            if allow_queue_watchdog and status == "queued" and queued_since is not None:
                bounds.append(max(1.0, self.background_queue_timeout_s - (now_m - queued_since)))
            return _build_stream_timeout(min(bounds) if bounds else None)

        gen_cfg = dict(self._gen_config(step, model_name))
        added_thinking_summaries = False
        if (
            "thinking_summaries" not in gen_cfg
            and not model_name.startswith("gemini-2.")
            and "lite" not in (model_name or "").lower()
        ):
            gen_cfg["thinking_summaries"] = "auto"
            added_thinking_summaries = True

        wire_input, wire_system = self._compose_wire_inputs(system, prompt)
        bg_kwargs: dict = {
            "model": model_name,
            "input": wire_input,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "generation_config": gen_cfg,
            "background": True,
            "store": True,
            "stream": True,
            "timeout": _next_stream_timeout(),
        }
        if wire_system is not None:
            bg_kwargs["system_instruction"] = wire_system

        try:
            raw_resp = sdk_client.interactions.create(**bg_kwargs)
        except Exception as exc:  # noqa: BLE001
            st_c = _status_of(exc)
            low = str(exc).lower()
            if added_thinking_summaries and (st_c == 400 or isinstance(exc, TypeError)) and "thinking_summaries" in low:
                gen_cfg_fallback = dict(gen_cfg)
                gen_cfg_fallback.pop("thinking_summaries", None)
                bg_kwargs["generation_config"] = gen_cfg_fallback
                try:
                    raw_resp = sdk_client.interactions.create(**bg_kwargs)
                except Exception as exc2:  # noqa: BLE001
                    st_c2 = _status_of(exc2)
                    low2 = str(exc2).lower()
                    if (st_c2 == 400 or isinstance(exc2, TypeError)) and ("background" in low2 or "store" in low2):
                        raise _BackgroundUnsupported() from exc2
                    raise
            elif (st_c == 400 or isinstance(exc, TypeError)) and ("background" in low or "store" in low):
                raise _BackgroundUnsupported() from exc
            else:
                raise

        if not _is_interaction_stream(raw_resp):
            # Trường hợp SDK/mock trả thẳng Interaction (không phải SSE stream)
            self._tls_used_background.value = True
            self._tls_used_stream.value = False
            interaction_id = getattr(raw_resp, "id", None)
            status = str(getattr(raw_resp, "status", "") or "").lower()
            try:
                if status == "cancelled":
                    if cancel_ev is not None and cancel_ev.is_set():
                        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                    raise _BackgroundInteractionError("Background interaction was cancelled on server.", status_code=503)
                if status == "failed":
                    _raise_failed_background_interaction(raw_resp)
                return _extract_interaction_text(raw_resp), _extract_interaction_usage(raw_resp), getattr(raw_resp, "status", None)
            finally:
                self._safe_cleanup_interaction(
                    sdk_client,
                    interaction_id,
                    cancel=(status in ("in_progress", "queued")),
                )

        self._tls_used_background.value = True
        self._tls_used_stream.value = True
        active_stream = raw_resp
        _emit_progress("connecting", force=True)

        cleanup_lock = threading.Lock()
        cleanup_done = [False]

        def _cleanup_once(*, force_cancel: bool = False) -> None:
            _close_active_stream()
            with cleanup_lock:
                if cleanup_done[0]:
                    return
                iid = interaction_id
                if not iid:
                    return
                cleanup_done[0] = True
                need_cancel = force_cancel or (status in ("in_progress", "queued"))
            self._safe_cleanup_interaction(sdk_client, iid, cancel=need_cancel)

        cancel_cleanup_box = getattr(self._tls_cancel_cleanup, "value", None)
        if isinstance(cancel_cleanup_box, list):
            cancel_cleanup_box.append(lambda: _cleanup_once(force_cancel=True))

        reconnect_err_streak = 0
        max_reconnect_errors = 10

        try:
            while True:
                _check_deadlines()
                stream_exc: BaseException | None = None
                need_status_probe = False
                saw_event_this_conn = False

                try:
                    for ev in active_stream:
                        _check_deadlines()
                        saw_event_this_conn = True
                        reconnect_err_streak = 0
                        ev_id = getattr(ev, "event_id", None)
                        if isinstance(ev_id, str) and ev_id:
                            last_event_id = ev_id

                        ev_type = str(getattr(ev, "event_type", "") or "").lower()
                        if ev_type == "error":
                            err_obj = getattr(ev, "error", None)
                            err_code = str(getattr(err_obj, "code", "") or "")
                            err_msg = str(getattr(err_obj, "message", "") or str(err_obj or "Stream error"))
                            sc = _map_interaction_error_code(err_code, err_msg)
                            if interaction_id and sc in (504, 408):
                                # Kết nối SSE proxy có thể hết hạn ở mốc 600s trong khi interaction nền vẫn đang chạy:
                                # kiểm tra trạng thái thật trên server và nối lại luồng thay vì hủy oan.
                                need_status_probe = True
                                stream_exc = _StreamInteractionError(
                                    f"Stream error ({err_code or sc}): {err_msg}", status_code=sc
                                )
                                break
                            detail = f"{err_code}: {err_msg}" if (err_code and err_msg) else (err_msg or err_code or "Stream error")
                            raise _BackgroundInteractionError(
                                f"Error code: {sc} - {{'error': {{'message': {detail!r}, 'code': {str(sc)!r}}}}}",
                                status_code=sc,
                            )

                        if ev_type == "interaction.created":
                            inter = getattr(ev, "interaction", None)
                            cand_id = getattr(inter, "id", None) or getattr(ev, "interaction_id", None)
                            if isinstance(cand_id, str) and cand_id:
                                interaction_id = cand_id
                            if inter is not None:
                                last_interaction = inter
                            st_val = str(getattr(inter, "status", None) or getattr(ev, "status", "") or "").lower()
                            if st_val:
                                status = st_val
                            if status == "queued":
                                if queued_since is None:
                                    queued_since = time.monotonic()
                                if stream_phase != "queued":
                                    stream_phase = "queued"
                                    _emit_progress("queued", force=True)
                            else:
                                queued_since = None
                                if stream_phase in ("connecting", "queued", "reconnecting"):
                                    stream_phase = "running"
                                    _emit_progress("running", force=True)

                        elif ev_type == "interaction.status_update":
                            inter = getattr(ev, "interaction", None)
                            cand_id = getattr(ev, "interaction_id", None) or getattr(inter, "id", None)
                            if isinstance(cand_id, str) and cand_id and not interaction_id:
                                interaction_id = cand_id
                            if inter is not None:
                                last_interaction = inter
                            st_val = str(getattr(ev, "status", None) or getattr(inter, "status", "") or "").lower()
                            if st_val:
                                status = st_val
                            if status == "queued":
                                if queued_since is None:
                                    queued_since = time.monotonic()
                                if stream_phase != "queued":
                                    stream_phase = "queued"
                                    _emit_progress("queued", force=True)
                            elif status == "in_progress":
                                queued_since = None
                                if stream_phase in ("connecting", "queued", "reconnecting"):
                                    stream_phase = "running"
                                    _emit_progress("running", force=True)
                            elif status in ("failed", "cancelled", "completed", "incomplete"):
                                queued_since = None
                                if status in ("failed", "cancelled"):
                                    completed_or_terminal = True
                                    break

                        elif ev_type == "step.start":
                            queued_since = None
                            if status == "queued":
                                status = "in_progress"
                            step_obj = getattr(ev, "step", None)
                            s_type = str(getattr(step_obj, "type", "") or "").lower()
                            if s_type == "thought" and stream_phase != "thinking":
                                stream_phase = "thinking"
                                _emit_progress("thinking", force=True)
                            elif s_type == "model_output" and stream_phase != "writing":
                                stream_phase = "writing"
                                _emit_progress("writing", force=True)

                        elif ev_type == "step.delta":
                            queued_since = None
                            if status == "queued":
                                status = "in_progress"
                            delta = getattr(ev, "delta", None)
                            if delta is not None:
                                d_type = str(getattr(delta, "type", "") or "").lower()
                                if d_type == "text" or (not d_type and hasattr(delta, "text")):
                                    chunk = getattr(delta, "text", None)
                                    if isinstance(chunk, str) and chunk:
                                        text_parts.append(chunk)
                                        text_chars += len(chunk)
                                        phase_changed = stream_phase != "writing"
                                        stream_phase = "writing"
                                        _emit_progress("writing", force=phase_changed)
                                elif d_type in ("thought", "thought_summary", "thought_signature"):
                                    t_txt = _extract_thought_delta_text(delta)
                                    if t_txt:
                                        thought_chars += len(t_txt)
                                    if stream_phase != "writing":
                                        phase_changed = stream_phase != "thinking"
                                        stream_phase = "thinking"
                                        _emit_progress("thinking", force=phase_changed)

                        elif ev_type == "interaction.completed":
                            queued_since = None
                            inter = getattr(ev, "interaction", None)
                            if inter is not None:
                                last_interaction = inter
                                cand_id = getattr(inter, "id", None)
                                if isinstance(cand_id, str) and cand_id and not interaction_id:
                                    interaction_id = cand_id
                                st_val = str(getattr(inter, "status", "") or "").lower()
                                status = st_val or "completed"
                            else:
                                status = "completed"
                            if status != "requires_continuation":
                                completed_or_terminal = True
                                break
                except Exception as exc:  # noqa: BLE001
                    stream_exc = exc
                finally:
                    _close_active_stream()

                if completed_or_terminal:
                    break

                if stream_exc is not None:
                    if isinstance(stream_exc, LLMCancelledError):
                        raise stream_exc
                    exc_low = str(stream_exc).lower()
                    if isinstance(stream_exc, TimeoutError) and (
                        "remained queued" in exc_low or "background stream timed out" in exc_low
                    ):
                        raise stream_exc
                    if interaction_id is None:
                        st_e = _status_of(stream_exc)
                        if (st_e == 400 or isinstance(stream_exc, TypeError)) and (
                            "background" in exc_low or "store" in exc_low
                        ):
                            raise _BackgroundUnsupported() from stream_exc
                        raise stream_exc
                    if isinstance(stream_exc, _BackgroundInteractionError):
                        raise stream_exc
                    st_e = _status_of(stream_exc)
                    is_retryable_drop = bool(
                        need_status_probe
                        or _is_timeout_error(stream_exc, exc_low, st_e)
                        or _is_connection_error(stream_exc, exc_low)
                        or is_transient(stream_exc)
                        or st_e is None
                    )
                    if not is_retryable_drop or st_e in (400, 401, 402, 403, 404, 429):
                        raise stream_exc
                elif interaction_id is None:
                    # Stream kết thúc sạch khi chưa có interaction_id (mock đơn giản không phát interaction.created)
                    break

                _check_deadlines()

                # Kiểm tra trạng thái thật trên server khi SSE dừng sớm hoặc gặp proxy deadline_exceeded
                if interaction_id and (need_status_probe or stream_exc is None):
                    probe_timeout = 30.0
                    if deadline_ts is not None:
                        probe_timeout = min(30.0, max(5.0, deadline_ts - time.monotonic()))
                    try:
                        probe_resp = sdk_client.interactions.get(id=interaction_id, timeout=float(probe_timeout))
                        probe_st = str(getattr(probe_resp, "status", "") or "").lower()
                        if probe_st:
                            status = probe_st
                        last_interaction = probe_resp
                        if probe_st in ("completed", "incomplete", "failed", "cancelled"):
                            completed_or_terminal = True
                            break
                        if probe_st == "queued":
                            if queued_since is None:
                                queued_since = time.monotonic()
                            _check_deadlines()
                        elif probe_st == "in_progress":
                            queued_since = None
                    except Exception as probe_exc:  # noqa: BLE001
                        p_low = str(probe_exc).lower()
                        p_st = _status_of(probe_exc)
                        if p_st in (400, 401, 402, 403, 404, 429):
                            raise probe_exc

                reconnect_err_streak = 1 if saw_event_this_conn and stream_exc is None else (reconnect_err_streak + 1)
                if reconnect_err_streak > max_reconnect_errors:
                    if stream_exc is not None:
                        raise stream_exc
                    raise TimeoutError("Background stream disconnected repeatedly before completion.")

                wait_dur = min(5.0, 1.0 * reconnect_err_streak)
                if self.backoff_max <= 0.5:
                    wait_dur = min(0.05, wait_dur)
                if deadline_ts is not None:
                    rem = deadline_ts - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(
                            f"Background stream timed out after {eff_timeout}s waiting for completion."
                        )
                    wait_dur = min(wait_dur, rem)
                if wait_dur > 0:
                    if cancel_ev is not None:
                        if cancel_ev.wait(timeout=wait_dur):
                            raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                    else:
                        time.sleep(wait_dur)

                _check_deadlines()
                reconnects += 1
                stream_phase = "reconnecting"
                _emit_progress("reconnecting", force=True)
                if not last_event_id:
                    text_parts.clear()
                    text_chars = 0

                get_kwargs: dict = {
                    "id": interaction_id,
                    "stream": True,
                    "timeout": _next_stream_timeout(),
                }
                if last_event_id:
                    get_kwargs["last_event_id"] = last_event_id
                try:
                    next_res = sdk_client.interactions.get(**get_kwargs)
                except Exception as reconn_exc:  # noqa: BLE001
                    r_low = str(reconn_exc).lower()
                    r_st = _status_of(reconn_exc)
                    if r_st in (400, 401, 402, 403, 404, 429):
                        raise reconn_exc
                    if reconnect_err_streak >= max_reconnect_errors:
                        raise reconn_exc
                    active_stream = ()
                    continue

                if _is_interaction_stream(next_res):
                    active_stream = next_res
                else:
                    last_interaction = next_res
                    n_st = str(getattr(next_res, "status", "") or "").lower()
                    if n_st:
                        status = n_st
                    if n_st in ("completed", "incomplete", "failed", "cancelled"):
                        completed_or_terminal = True
                        break
                    active_stream = ()

            if status == "cancelled":
                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                raise _BackgroundInteractionError("Background interaction was cancelled on server.", status_code=503)

            if status == "failed":
                _raise_failed_background_interaction(last_interaction)

            text = "".join(text_parts)
            if not text and last_interaction is not None:
                text = _extract_interaction_text(last_interaction)
            usage = _extract_interaction_usage(last_interaction) if last_interaction is not None else {}

            if interaction_id and (not text or not usage):
                try:
                    final_resp = sdk_client.interactions.get(id=interaction_id, timeout=15.0)
                    f_st = str(getattr(final_resp, "status", "") or "").lower()
                    if f_st == "failed":
                        status = "failed"
                        _raise_failed_background_interaction(final_resp)
                    if f_st == "cancelled":
                        status = "cancelled"
                        if cancel_ev is not None and cancel_ev.is_set():
                            raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                        raise _BackgroundInteractionError("Background interaction was cancelled on server.", status_code=503)
                    if not text:
                        text = _extract_interaction_text(final_resp)
                    if not usage:
                        usage = _extract_interaction_usage(final_resp)
                    if f_st:
                        status = f_st
                    last_interaction = final_resp
                except (_BackgroundInteractionError, LLMCancelledError):
                    raise
                except Exception:
                    pass

            final_status = getattr(last_interaction, "status", None) if last_interaction is not None else None
            if not final_status:
                final_status = status if status not in ("in_progress", "queued") else ("completed" if text else status)
            return text, usage, final_status
        finally:
            _cleanup_once(force_cancel=bool(cancel_ev is not None and cancel_ev.is_set()))

    def _call_once(self, model_name, step, system, prompt, schema, client=None, *, timeout: float | None = _UNSET):
        if client is None:
            _, client = self._next_key_client()
        if timeout is not _UNSET:
            eff_timeout = timeout
        else:
            tls_val = getattr(self._tls_timeout, "value", _UNSET)
            eff_timeout = tls_val if tls_val is not _UNSET else get_model_timeout_s(model_name, self.cfg)

        self._tls_used_background.value = False
        self._tls_used_stream.value = False
        tls_bg = getattr(self._tls_use_background, "value", _UNSET)
        force_bg = None if tls_bg is _UNSET else bool(tls_bg)
        if self._should_use_background(eff_timeout, client, force_bg=force_bg, model_name=model_name):
            create_fn_bg = getattr(client.interactions, "create", None)
            get_fn_bg = getattr(client.interactions, "get", None)
            use_bg_stream = bool(
                self.use_streaming
                and _supports_streaming_create(create_fn_bg)
                and _supports_streaming_get(get_fn_bg)
            )
            try:
                if use_bg_stream:
                    return self._call_background_stream(
                        client, model_name, step, system, prompt, schema, eff_timeout, get_active_cancel_event()
                    )
                return self._call_background(
                    client, model_name, step, system, prompt, schema, eff_timeout, get_active_cancel_event()
                )
            except _BackgroundUnsupported:
                self._tls_used_background.value = False
                self._tls_used_stream.value = False

        self._tls_api_hops.value = 1
        hop_epochs: list[float] = []
        self._tls_hop_epochs.value = hop_epochs
        call_key = getattr(self._tls_call_key, "value", None)
        if not isinstance(call_key, str) or not call_key:
            call_key = None
        cancel_ev = get_active_cancel_event()
        create_fn = getattr(client.interactions, "create", None)
        use_manual_cont = _supports_automatic_continuation(create_fn)
        use_stream = bool(self.use_streaming and _supports_streaming_create(create_fn))

        wire_input, wire_system = self._compose_wire_inputs(system, prompt)
        if use_stream:
            stream_idle = None if eff_timeout is None else self.stream_idle_timeout_s
            req_timeout = _build_stream_timeout(stream_idle)
        else:
            req_timeout = float(eff_timeout) if eff_timeout is not None else None
        base_kwargs: dict = {
            "model": model_name,
            "input": wire_input,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "generation_config": self._gen_config(step, model_name),
            "store": False,
            "timeout": req_timeout,
        }
        if use_stream:
            base_kwargs["stream"] = True
            self._tls_used_stream.value = True
        if wire_system is not None:
            base_kwargs["system_instruction"] = wire_system
        if use_manual_cont:
            base_kwargs["automatic_continuation"] = False

        collected_hops: list[object] = []
        sent_token: str | None = None
        while True:
            hop_kwargs = dict(base_kwargs)
            if sent_token is not None:
                hop_kwargs["continuation_token"] = sent_token
                if call_key:
                    wait_s, res_ts = self._reserve_specific_key_wait(call_key, model_name)
                    if wait_s > 0:
                        sleep_with_cancel(wait_s + 0.05, cancel_ev)
                    hop_ts = time.time()
                    self._update_call_timestamp(call_key, model_name, res_ts, hop_ts)
                    hop_epochs.append(round(hop_ts, 3))
                else:
                    min_iv = get_model_min_interval_s(model_name, self.cfg)
                    if min_iv > 0 and self.backoff_max > 0.0:
                        sleep_with_cancel(min_iv, cancel_ev)
            try:
                raw_hop_resp = client.interactions.create(**hop_kwargs)
                progress_cb = getattr(self._tls_progress_cb, "value", None)
                hop_resp = _consume_stream_response(raw_hop_resp, cancel_ev, progress_cb=progress_cb) if use_stream else raw_hop_resp
            except Exception as hop_exc:
                if collected_hops:
                    try:
                        setattr(hop_exc, "_tomtat_completed_hops", len(collected_hops))
                        setattr(hop_exc, "_tomtat_hop_epochs", list(hop_epochs))
                    except Exception:
                        pass
                raise
            collected_hops.append(hop_resp)
            if not use_manual_cont or len(collected_hops) >= _MAX_CONTINUATION_HOPS:
                break
            hop_status = str(getattr(hop_resp, "status", "") or "").lower()
            if hop_status != "requires_continuation":
                break
            next_tok = getattr(hop_resp, "continuation_token", None)
            if not isinstance(next_tok, str) or not next_tok or next_tok == sent_token:
                break
            sent_token = next_tok

        resp = _merge_interaction_hops(collected_hops) if len(collected_hops) > 1 else collected_hops[0]
        c_ids = _extract_continuation_ids(resp)
        extra_unpaced = max(0, len(c_ids) - len(collected_hops))
        if extra_unpaced > 0 and call_key:
            self._record_extra_hops(call_key, model_name, extra_unpaced)
        self._tls_api_hops.value = max(len(collected_hops), len(c_ids), 1)
        self._tls_hop_epochs.value = hop_epochs

        text = _extract_interaction_text(resp) or getattr(resp, "output_text", None) or ""
        usage = {}
        u = getattr(resp, "usage", None)
        if u is not None:
            for k in ("total_input_tokens", "total_output_tokens", "total_thought_tokens",
                      "total_cached_tokens", "total_tokens"):
                usage[k] = getattr(u, k, None)
        status = getattr(resp, "status", None)
        return text, usage, status

    def _reserve_payload_wait(
        self, payload_sig: str, min_wait_s: float = 0.0, *, model: str | None = None
    ) -> float:
        """Giãn nhịp tối thiểu giữa các request có nội dung giống hệt nhau để tránh vượt QPS payload trùng lặp."""
        eff_model = model if model is not None else getattr(self._tls_payload_model, "value", None)
        if isinstance(eff_model, object) and eff_model is _UNSET:
            eff_model = None
        if self.backoff_max >= 2.0:
            min_gap = min(self.backoff_max, max(3.5, self.backoff_base * 1.5))
        elif self.backoff_max > 0.5:
            min_gap = min(self.backoff_max, max(0.05, self.backoff_base * 1.5))
        elif self.backoff_max > 0.1:
            min_gap = min(1.2, self.backoff_max)
        else:
            min_gap = 0.0
        with self._key_lock:
            now = time.time()
            if len(self._payload_next_ts) > 64:
                cutoff = now - 120.0
                self._payload_next_ts = {k: v for k, v in self._payload_next_ts.items() if v > cutoff}
            if len(self._payload_penalty_ts) > 64:
                cutoff = now - 120.0
                self._payload_penalty_ts = {k: v for k, v in self._payload_penalty_ts.items() if v > cutoff}
            if len(self._payload_model_next_ts) > 128:
                cutoff = now - 120.0
                self._payload_model_next_ts = {k: v for k, v in self._payload_model_next_ts.items() if v > cutoff}
            if len(self._payload_model_penalty_ts) > 128:
                cutoff = now - 120.0
                self._payload_model_penalty_ts = {k: v for k, v in self._payload_model_penalty_ts.items() if v > cutoff}
            if eff_model:
                pair = (payload_sig, eff_model)
                p_ready = max(
                    self._payload_next_ts.get(payload_sig, 0.0),
                    self._payload_penalty_ts.get(payload_sig, 0.0),
                    self._payload_model_next_ts.get(pair, 0.0),
                    self._payload_model_penalty_ts.get(pair, 0.0),
                )
            else:
                p_ready = max(
                    self._payload_next_ts.get(payload_sig, 0.0),
                    self._payload_penalty_ts.get(payload_sig, 0.0),
                )
            earliest_start = max(now + max(0.0, min_wait_s), p_ready)
            if min_gap > 0.0 and min_wait_s <= 0.0:
                if eff_model:
                    self._payload_model_next_ts[(payload_sig, eff_model)] = earliest_start + min_gap
                else:
                    self._payload_next_ts[payload_sig] = earliest_start + min_gap
            return max(0.0, earliest_start - now)

    def _reserve_gateway_wait(self, min_wait_s: float = 0.0, *, model: str | None = None) -> float:
        """Giãn nhịp toàn cục giữa các luồng và tôn trọng cooldown cổng API/model khi vừa gặp 429 QPS."""
        if self.backoff_max <= 0.5:
            return 0.0
        eff_model = model if model is not None else getattr(self._tls_payload_model, "value", None)
        if eff_model is _UNSET:
            eff_model = None
        with self._key_lock:
            now = time.time()
            base_ts = now + max(0.0, min_wait_s)
            model_qps_due = self._model_qps_next_ts.get(eff_model, 0.0) if eff_model else 0.0
            earliest = max(base_ts, self._global_qps_next_ts, model_qps_due)
            j_lo, j_hi = getattr(self, "dispatch_jitter_s", (0.0, 0.0))
            dispatch_gap = self.global_min_dispatch_interval_s if len(self._api_keys) > 1 else 0.0
            if dispatch_gap > 0.0:
                cutoff = now - max(10.0, dispatch_gap * 2.0)
                slots = sorted(t for t in self._dispatch_slots if t > cutoff)
                t_cand = earliest
                # Giới hạn jitter tỉ lệ theo dispatch_gap hoặc dùng dispatch_jitter_s tự nhiên khi được cấu hình
                if j_hi > 0.0 and self.backoff_max >= 2.0:
                    jitter_min, jitter_cap = j_lo, j_hi
                else:
                    jitter_cap = min(0.25, max(0.02, dispatch_gap * 0.5))
                    jitter_min = min(0.05, jitter_cap * 0.5)
                for s in slots:
                    if t_cand + dispatch_gap <= s:
                        break
                    if t_cand < s + dispatch_gap:
                        t_cand = s + dispatch_gap + random.uniform(jitter_min, jitter_cap)
                slots.append(t_cand)
                self._dispatch_slots = slots
                earliest = t_cand
            return max(0.0, earliest - now)

    def _schedule_payload_qps_backoff(
        self, payload_sig: str, qps_hits: int, *, model: str | None = None
    ) -> float:
        """Đặt thời gian lùi lũy thừa theo cặp (payload, model), kèm hạ nhiệt model & burst gate ngắn cho luồng khác."""
        if self.backoff_base <= 0:
            qps_backoff = 0.0
        elif self.backoff_max <= 0.5:
            qps_backoff = min(self.backoff_max, self.backoff_base * (2 ** min(max(0, qps_hits - 1), 3)))
        elif self.backoff_max < 2.0:
            raw_exp = self.backoff_base * (2 ** min(max(0, qps_hits), 4))
            qps_backoff = min(self.backoff_max, raw_exp)
        else:
            raw_exp = max(5.0, self.backoff_base * (2 ** min(max(0, qps_hits), 4)))
            qps_backoff = min(35.0, raw_exp) + random.uniform(0.3, 1.2)
        if qps_backoff > 0.0:
            with self._key_lock:
                now = time.time()
                target = now + qps_backoff
                if model and self.backoff_max >= 2.0:
                    pair = (payload_sig, model)
                    if target > self._payload_model_next_ts.get(pair, 0.0):
                        self._payload_model_next_ts[pair] = target
                    if target > self._payload_model_penalty_ts.get(pair, 0.0):
                        self._payload_model_penalty_ts[pair] = target
                    brief_sig = now + min(qps_backoff, 10.0)
                    if brief_sig > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = brief_sig
                    if brief_sig > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = brief_sig
                else:
                    if target > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = target
                    if target > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = target
                if self.backoff_max > 0.5 and self.qps_global_cooldown_s > 0.0:
                    if self.backoff_max >= 2.0:
                        # Giữ _global_qps_next_ts ngắn (4-10s) để tránh đóng băng chéo toàn bộ các hồ sơ khác,
                        # còn chính model vừa dính 429 QPS hạ nhiệt dài hơn (tới qps_global_cooldown_s).
                        if self.qps_global_cooldown_s >= 5.0:
                            global_cd = min(
                                self.qps_global_cooldown_s,
                                max(4.0, min(10.0, self.backoff_base * 3.0)),
                            ) + random.uniform(0.2, 0.6)
                        else:
                            global_cd = self.qps_global_cooldown_s
                        if model:
                            model_cd = min(
                                max(self.qps_global_cooldown_s, 15.0),
                                max(8.0, min(self.qps_global_cooldown_s, qps_backoff)),
                            )
                            m_target = now + model_cd
                            if m_target > self._model_qps_next_ts.get(model, 0.0):
                                self._model_qps_next_ts[model] = m_target
                    else:
                        global_cd = min(self.qps_global_cooldown_s, max(4.0, qps_backoff))
                    g_target = now + global_cd
                    if g_target > self._global_qps_next_ts:
                        self._global_qps_next_ts = g_target
        return qps_backoff

    def _touch_payload_gap_after_failure(self, payload_sig: str) -> None:
        """Đảm bảo sau một lượt gọi lỗi (đặc biệt khi background/timeout chạy lâu làm trôi mốc đặt trước),
        lượt thử lại kế tiếp vẫn giữ khoảng giãn nhịp tối thiểu tính từ thời điểm kết thúc lượt lỗi."""
        if self.backoff_max < 2.0:
            return
        min_gap = min(self.backoff_max, max(3.5, self.backoff_base * 1.5)) + random.uniform(0.15, 0.75)
        with self._key_lock:
            now = time.time()
            target = now + min_gap
            if target > self._payload_next_ts.get(payload_sig, 0.0):
                self._payload_next_ts[payload_sig] = target

    def _differentiate_request_payload(
        self,
        step: str,
        system: str,
        prompt: str,
        *,
        cur_model: str,
        key_lbl: str,
        net_try: int,
        attempt: int,
        global_qps_hits: int,
        qps_pass: int = 0,
        log_dir: Path | None = None,
        context: dict | None = None,
    ) -> tuple[str, str]:
        """Giữ nguyên sạch 100% system_instruction và prompt gốc gửi lên Gemini (không xáo trộn hoặc chèn thẻ nhân tạo)."""
        _ = (step, cur_model, key_lbl, net_try, attempt, global_qps_hits, qps_pass, log_dir, context)
        return (system or ""), (prompt or "")

    def _is_prioritized_primary_model(self, cur_model: str, step: str | None = None) -> bool:
        """Trả True nếu đang bật ưu tiên dùng cạn RPD model chính (non-lite) và `cur_model` là model đầu chuỗi của bước."""
        if not self.prioritize_primary_model_rpd:
            return False
        if _is_lite_model(cur_model):
            return False
        chain = self.models_chain_for_step(step)
        return bool(chain and cur_model == chain[0])

    def _effective_step_chain_unlocked(self, step: str | None = None) -> tuple[list[str], bool]:
        """Trả về `(active_chain, lite_reserved)` (gọi trong `_key_lock`).

        Khi `reserve_lite_until_non_lite_exhausted=True` và bước có cả model non-lite lẫn *-lite:
        - Nếu ít nhất 1 model non-lite vẫn còn >= 1 API key chưa cạn RPD (`_exhausted`), chỉ trả về
          danh sách các model non-lite (`lite_reserved=True`) — tuyệt đối không hạ xuống *-lite.
        - Khi toàn bộ model non-lite đều cạn RPD (0 key khả dụng), tự động mở khóa nhóm *-lite (`lite_reserved=False`).
        - Với bước chỉ có *-lite (vd `judge`), luôn giữ nguyên chuỗi (`lite_reserved=False`).
        """
        full_chain = self.models_chain_for_step(step)
        if not self.reserve_lite_until_non_lite_exhausted:
            return full_chain, False
        non_lite = [m for m in full_chain if not _is_lite_model(m)]
        lite = [m for m in full_chain if _is_lite_model(m)]
        if not non_lite or not lite:
            return full_chain, False
        has_non_lite_avail = any(
            any((k, m) not in self._exhausted for k in self._api_keys)
            for m in non_lite
        )
        if has_non_lite_avail:
            return non_lite, True
        return full_chain, False

    def _has_untried_available_key(self, model: str, tried: set[str] | None = None) -> bool:
        """Kiểm tra còn API key nào chưa bị khóa RPD và chưa thử trong vòng hiện tại cho `model` hay không."""
        with self._key_lock:
            return any(
                (k, model) not in self._exhausted and (not tried or k not in tried)
                for k in self._api_keys
            )

    def _has_other_outage_probe_unlocked(
        self,
        model: str,
        owner_token: object | None = None,
        *,
        exclude_self_active: bool = False,
    ) -> bool:
        """Trả True nếu `model` đang ở trạng thái half-open sau outage và đã có luồng khác nắm quyền probe."""
        if model not in self._model_recovering:
            return False
        cur_owner = self._model_outage_probe_owner.get(model)
        if cur_owner is not None:
            return cur_owner is not owner_token
        min_other = 2 if exclude_self_active else 1
        return self._active_model_calls.get(model, 0) >= min_other

    def _has_other_slow_probe_unlocked(
        self,
        model: str,
        step: str | None,
        owner_token: object | None = None,
        *,
        exclude_self_active: bool = False,
    ) -> bool:
        """Trả True nếu `model` đang ở trạng thái half-open sau slow_step ở bước nhẹ và đã có luồng khác nắm quyền probe."""
        if (
            not step
            or step not in self.slow_step_threshold_s
            or self._is_prioritized_primary_model(model, step)
            or model not in self._step_slow_recovering
        ):
            return False
        cur_owner = self._step_slow_probe_owner.get(model)
        if cur_owner is not None:
            return cur_owner is not owner_token
        min_other = 2 if exclude_self_active else 1
        # Không để cuộc gọi bước nặng đang chạy (vd abstract) chặn luồng bước nhẹ thăm dò hồi phục slow_step,
        # đồng thời vẫn tương thích ngược với kiểm tra/test chỉ tăng trực tiếp _active_model_calls.
        non_light_active = sum(
            len(starts)
            for (m_act, s_act), starts in self._active_step_calls.items()
            if m_act == model and s_act not in self.slow_step_threshold_s
        )
        light_or_legacy_active = max(0, self._active_model_calls.get(model, 0) - non_light_active)
        return light_or_legacy_active >= min_other

    def _has_non_outage_fallback_unlocked(
        self,
        cur_model: str,
        now: float,
        models_chain: list[str] | None = None,
        *,
        owner_token: object | None = None,
    ) -> bool:
        """Kiểm tra có model dự phòng nào còn key khả dụng, không đang hạ nhiệt bão 503/timeout
        và không bị luồng khác giữ probe half-open không (gọi trong _key_lock)."""
        chain = models_chain if models_chain is not None else self.models_chain
        for m in chain:
            if m == cur_model:
                continue
            if self._model_outage_until.get(m, 0.0) > now:
                continue
            if self._has_other_outage_probe_unlocked(m, owner_token):
                continue
            if any((k, m) not in self._exhausted for k in self._api_keys):
                return True
        return False

    def _mark_model_slow_steps_unlocked(
        self, cur_model: str, now_ts: float, *, escalate: bool = True
    ) -> None:
        """Đẩy model đang chậm sang cuối chuỗi cho toàn bộ bước nhẹ đã cấu hình trong `slow_step_threshold_s`
        (KHÔNG bao giờ hạ cấp `abstract`). Gọi bên trong `_key_lock`."""
        if self.backoff_max <= 0.5 or self.slow_step_cooldown_s <= 0.0 or not self.slow_step_threshold_s:
            return
        eligible_steps = [
            s for s in self.slow_step_threshold_s
            if not self._is_prioritized_primary_model(cur_model, s)
        ]
        if not eligible_steps:
            return
        already_cooling = any(
            self._step_slow_model_until.get((cur_model, s), 0.0) > now_ts
            for s in eligible_steps
        )
        if not already_cooling:
            s_strikes = self._step_slow_strikes.get(cur_model, 0) + 1
            self._step_slow_strikes[cur_model] = s_strikes
        else:
            s_strikes = max(1, self._step_slow_strikes.get(cur_model, 1))
        eff_slow_cd = (
            min(900.0, self.slow_step_cooldown_s * min(s_strikes, 3))
            if (escalate and self.backoff_max >= 2.0)
            else self.slow_step_cooldown_s
        )
        until_ts = now_ts + eff_slow_cd
        for s in eligible_steps:
            pair = (cur_model, s)
            if until_ts > self._step_slow_model_until.get(pair, 0.0):
                self._step_slow_model_until[pair] = until_ts
            self._step_slow_model_set_at[pair] = now_ts
        self._step_slow_recovering.add(cur_model)

    def _has_fast_healthy_fallback_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        models_chain: list[str] | None = None,
        *,
        owner_token: object | None = None,
    ) -> bool:
        """Kiểm tra có model dự phòng còn key, không outage, không đang probe half-open
        và không đang chậm (cooldown hoặc in-flight) ở `step` không (gọi trong `_key_lock`)."""
        chain = models_chain if models_chain is not None else self.models_chain
        for m in chain:
            if m == cur_model:
                continue
            if self._model_outage_until.get(m, 0.0) > now:
                continue
            if self._has_other_outage_probe_unlocked(m, owner_token):
                continue
            if self._step_slow_model_until.get((m, step), 0.0) > now:
                continue
            if self._has_other_slow_probe_unlocked(m, step, owner_token):
                continue
            if self._is_model_inflight_slow_unlocked(m, now):
                continue
            if any((k, m) not in self._exhausted for k in self._api_keys):
                return True
        return False

    def _is_model_inflight_slow_unlocked(self, model: str, now: float) -> bool:
        """Trả True nếu `model` đang có cuộc gọi bước nhẹ in-flight đã treo vượt ngưỡng `slow_step_threshold_s`."""
        if not self.slow_step_threshold_s or self.slow_step_cooldown_s <= 0.0:
            return False
        for s_cfg, thr in self.slow_step_threshold_s.items():
            starts = self._active_step_calls.get((model, s_cfg))
            if starts and any((now - st_ts) >= thr for st_ts in starts):
                return True
        return False

    def _get_outage_wake_event_unlocked(self, model: str) -> threading.Event:
        """Lấy Event dùng để đánh thức các luồng đang chờ RPM nếu `model` đột ngột vào outage bão 503."""
        ev = self._model_outage_events.get(model)
        if ev is None:
            ev = threading.Event()
            self._model_outage_events[model] = ev
        return ev

    def _notify_model_outage_unlocked(self, model: str) -> None:
        """Đánh thức toàn bộ luồng đang ngủ chờ RPM trên `model` khi model vừa vào trạng thái outage."""
        ev = self._model_outage_events.pop(model, None)
        if ev is not None:
            ev.set()

    def _compute_503_outage_cooldown_s(self, o_strikes: int) -> float:
        """Tính thời gian hạ nhiệt leo thang cho bão 503 (mặc định 180s -> 360s -> 720s -> 900s)."""
        base_cd = float(self.model_outage_cooldown_s or 0.0)
        if base_cd <= 0.0:
            return 0.0
        if self.backoff_max < 2.0:
            return base_cd
        explicit_max = float(self.model_outage_max_cooldown_s or 0.0)
        if explicit_max > 0.0:
            # Giữ tương thích với test/caller đặt riêng cooldown <= 90s mà không chỉnh max_cooldown_s (90->180->300)
            if base_cd <= 90.0 and explicit_max == 900.0:
                cap_cd = 300.0
            else:
                cap_cd = max(base_cd, explicit_max)
        else:
            cap_cd = max(300.0, base_cd * 5.0)
        exp_pow = min(max(0, int(o_strikes) - 1), 3)
        return min(cap_cd, base_cd * (2 ** exp_pow))

    def get_earliest_outage_remaining_s(
        self, step: str | None = None, *, model_override: str | None = None
    ) -> float:
        """Trả về số giây còn lại tới mốc model đầu tiên hết hạ nhiệt nếu TOÀN BỘ model khả dụng đang outage (0 nếu có model khỏe)."""
        strict_model = normalize_model_override(model_override) or get_active_model_override()
        with self._key_lock:
            now = time.time()
            if strict_model:
                active_chain, lite_reserved = [strict_model], False
            else:
                active_chain, lite_reserved = self._effective_step_chain_unlocked(step)
            avail = [
                m for m in active_chain
                if any((k, m) not in self._exhausted for k in self._api_keys)
            ]
            if not avail:
                return 0.0
            rems: list[float] = []
            for m in avail:
                if (not strict_model) and self._is_prioritized_primary_model(m, step):
                    return 0.0
                rem = self._model_outage_until.get(m, 0.0) - now
                if rem <= 0.0:
                    return 0.0
                rems.append(rem)
            if (not strict_model) and self.allow_lite_on_all_non_lite_outage and lite_reserved:
                full_chain = self.models_chain_for_step(step)
                has_healthy_lite = any(
                    _is_lite_model(m)
                    and self._model_outage_until.get(m, 0.0) <= now
                    and any((k, m) not in self._exhausted for k in self._api_keys)
                    for m in full_chain
                )
                if has_healthy_lite:
                    return 0.0
            return min(rems) if rems else 0.0

    def _try_enter_model_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        *,
        downstream_models: list[str],
        probe_token: object,
        allow_outage_skip: bool = True,
    ) -> tuple[bool, bool, bool]:
        """Kiểm tra và giành quyền probe half-open một cách nguyên tử trước khi bước vào `cur_model` (gọi trong `_key_lock`).

        Trả về `(skip_model, claimed_outage_probe, claimed_slow_probe)`.
        """
        if self.backoff_max <= 0.5:
            return False, False, False

        self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now}
        expired_slow = [k for k, ts in self._step_slow_model_until.items() if ts <= now]
        for ek in expired_slow:
            self._step_slow_model_until.pop(ek, None)
            self._step_slow_model_set_at.pop(ek, None)

        claimed_outage = False
        claimed_slow = False
        is_primary_prio = self._is_prioritized_primary_model(cur_model, step)
        out_until = 0.0 if is_primary_prio else self._model_outage_until.get(cur_model, 0.0)
        if out_until > now:
            if allow_outage_skip or self._has_non_outage_fallback_unlocked(
                cur_model, now, models_chain=downstream_models, owner_token=probe_token
            ):
                return True, False, False
        elif (not is_primary_prio) and cur_model in self._model_recovering:
            if self._has_other_outage_probe_unlocked(cur_model, probe_token):
                if self._has_non_outage_fallback_unlocked(
                    cur_model, now, models_chain=downstream_models, owner_token=probe_token
                ):
                    return True, False, False
            else:
                self._model_outage_probe_owner[cur_model] = probe_token
                claimed_outage = True

        if (
            step in self.slow_step_threshold_s
            and not self._is_prioritized_primary_model(cur_model, step)
        ):
            slow_until = self._step_slow_model_until.get((cur_model, step), 0.0)
            if slow_until > now or self._is_model_inflight_slow_unlocked(cur_model, now):
                if self._has_fast_healthy_fallback_unlocked(
                    cur_model, step, now, models_chain=downstream_models, owner_token=probe_token
                ):
                    if claimed_outage and self._model_outage_probe_owner.get(cur_model) is probe_token:
                        self._model_outage_probe_owner.pop(cur_model, None)
                    return True, False, False
            elif cur_model in self._step_slow_recovering:
                if self._has_other_slow_probe_unlocked(cur_model, step, probe_token):
                    if self._has_fast_healthy_fallback_unlocked(
                        cur_model, step, now, models_chain=downstream_models, owner_token=probe_token
                    ):
                        if claimed_outage and self._model_outage_probe_owner.get(cur_model) is probe_token:
                            self._model_outage_probe_owner.pop(cur_model, None)
                        return True, False, False
                else:
                    self._step_slow_probe_owner[cur_model] = probe_token
                    claimed_slow = True

        return False, claimed_outage, claimed_slow

    def _evaluate_model_skip_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        *,
        fallback_models: list[str] | None,
        outage_baseline: float = 0.0,
        slow_baseline: float = 0.0,
        owner_token: object | None = None,
        exclude_self_active: bool = False,
        allow_outage_skip: bool = True,
    ) -> tuple[bool, bool]:
        """Kiểm tra dưới `_key_lock` xem `cur_model` có vừa rơi vào outage/probe-busy hoặc
        chậm bước nhẹ (cooldown mới / probe-busy / in-flight vượt ngưỡng) để bỏ qua sang model dự phòng không.

        Trả về `(entered_outage, entered_slow)`.
        """
        if self.backoff_max <= 0.5:
            return False, False
        if self._is_prioritized_primary_model(cur_model, step):
            return False, False

        out_until = self._model_outage_until.get(cur_model, 0.0)
        direct_outage = bool(out_until > outage_baseline and out_until > now)
        other_probe = self._has_other_outage_probe_unlocked(
            cur_model, owner_token, exclude_self_active=exclude_self_active
        )
        entered_outage = bool(
            (direct_outage and allow_outage_skip)
            or (
                (direct_outage or other_probe)
                and self._has_non_outage_fallback_unlocked(
                    cur_model, now, models_chain=fallback_models, owner_token=owner_token
                )
            )
        )
        if entered_outage:
            return True, False

        if (
            not step
            or step not in self.slow_step_threshold_s
            or self._is_prioritized_primary_model(cur_model, step)
        ):
            return False, False

        slow_until = self._step_slow_model_until.get((cur_model, step), 0.0)
        slow_triggered = (
            (slow_until > slow_baseline and slow_until > now)
            or self._has_other_slow_probe_unlocked(
                cur_model, step, owner_token, exclude_self_active=exclude_self_active
            )
            or self._is_model_inflight_slow_unlocked(cur_model, now)
        )
        entered_slow = bool(
            slow_triggered
            and self._has_fast_healthy_fallback_unlocked(
                cur_model, step, now, models_chain=fallback_models, owner_token=owner_token
            )
        )
        return False, entered_slow

    def _unregister_active_call(self, cur_model: str, step: str, active_t0: float) -> None:
        """Giảm bộ đếm cuộc gọi in-flight và gỡ mốc `active_t0` khỏi `_active_step_calls`."""
        active_pair = (cur_model, step)
        with self._key_lock:
            rem_m = self._active_model_calls.get(cur_model, 1) - 1
            if rem_m <= 0:
                self._active_model_calls.pop(cur_model, None)
            else:
                self._active_model_calls[cur_model] = rem_m
            s_list = self._active_step_calls.get(active_pair)
            if s_list:
                try:
                    s_list.remove(active_t0)
                except ValueError:
                    pass
                if not s_list:
                    self._active_step_calls.pop(active_pair, None)

    def _ordered_models_for_call(self, step: str | None = None) -> list[str]:
        """Ưu tiên các model khỏe và nhanh; đẩy model quá chậm ở bước nhẹ (slow_step), model đang có probe hồi phục
        (half-open single-probe gate) và model đang bão 503/timeout xuống cuối.
        Tôn trọng rào chắn `reserve_lite_until_non_lite_exhausted` và `prioritize_primary_model_rpd`."""
        with self._key_lock:
            chain, _ = self._effective_step_chain_unlocked(step)
            if self.backoff_max <= 0.5:
                return list(chain)
            if (
                not self._model_outage_until
                and not self._step_slow_model_until
                and not self._model_recovering
                and not self._step_slow_recovering
                and not self._model_outage_probe_owner
                and not self._step_slow_probe_owner
                and not self._active_step_calls
            ):
                return list(chain)
            now = time.time()
            self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now}
            expired_slow = [k for k, ts in self._step_slow_model_until.items() if ts <= now]
            for ek in expired_slow:
                self._step_slow_model_until.pop(ek, None)
                self._step_slow_model_set_at.pop(ek, None)
            step_is_light = bool(step and step in self.slow_step_threshold_s)
            healthy: list[str] = []
            slow_only: list[str] = []
            outage: list[str] = []
            for m in chain:
                is_prio_m = self._is_prioritized_primary_model(m, step)
                is_outage = (not is_prio_m) and (
                    m in self._model_outage_until
                    or self._has_other_outage_probe_unlocked(m)
                )
                if is_outage:
                    outage.append(m)
                    continue
                is_slow = False
                if step_is_light and not is_prio_m:
                    if (
                        (m, step) in self._step_slow_model_until
                        or self._has_other_slow_probe_unlocked(m, step)
                        or self._is_model_inflight_slow_unlocked(m, now)
                    ):
                        is_slow = True
                if is_slow:
                    slow_only.append(m)
                else:
                    healthy.append(m)
            if not slow_only and not outage:
                return list(chain)
            slow_only.sort(key=lambda m: self._step_slow_model_until.get((m, step), now + 1.0))
            outage.sort(key=lambda m: self._model_outage_until.get(m, now + 1.0))
            return healthy + slow_only + outage

    def _compute_wait_reason_unlocked(
        self,
        key: str,
        model: str,
        payload_sig: str,
        eff_wait_s: float,
        rpm_wait_s: float,
        now: float,
    ) -> str:
        """Phân loại nguyên nhân chờ thực tế trước khi gọi API để ghi log và hiển thị UI chính xác."""
        if eff_wait_s < 0.5:
            return ""
        pair_p = max(
            self._payload_model_penalty_ts.get((payload_sig, model), 0.0),
            self._payload_penalty_ts.get(payload_sig, 0.0),
        )
        if pair_p > now + 0.25 and (pair_p - now) >= max(rpm_wait_s - 0.3, 0.25):
            return "qps_payload"
        qps_gate_due = max(self._global_qps_next_ts, self._model_qps_next_ts.get(model, 0.0))
        if qps_gate_due > now + 0.25 and (qps_gate_due - now) >= max(rpm_wait_s - 0.3, 0.25):
            return "qps_gateway"
        if rpm_wait_s >= 0.4:
            cd_ts = self._get_cooldown_ts_unlocked(key, model)
            if cd_ts > now + 0.25 and (cd_ts - now) >= rpm_wait_s - 0.3:
                return "cooldown"
            return "rpm"
        return "dispatch_stagger"

    def _raise_cancelled_log(
        self,
        record: dict,
        log_dir: Path | None,
        log_path: Path | None,
        t_start: float,
        *,
        in_flight: bool,
        cur_key: str,
        cur_model: str,
        scheduled_ts: float,
    ) -> None:
        if in_flight:
            self._increment_rpd(cur_model, cur_key, category="transient")
        else:
            self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
        record.update(
            in_progress=False,
            phase="done",
            status="cancelled",
            action="cancelled_in_flight" if in_flight else "cancelled_while_waiting",
            duration_s=round(time.time() - t_start, 2),
            error="Đã dừng theo yêu cầu của người dùng.",
        )
        write_log(log_dir, record, self._api_keys, log_path=log_path)
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")

    def _call_once_cancellable(
        self,
        cancel_ev: threading.Event,
        cur_model: str,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        cur_client,
        cur_key: str,
        scheduled_ts: float,
        t_init: float,
        t0: float,
        record: dict,
        log_dir: Path | None,
        log_path: Path | None,
        *,
        step_chain: list[str] | None = None,
        outage_at_acquire: float = 0.0,
        slow_at_acquire: float = 0.0,
        probe_token: object | None = None,
        allow_outage_skip: bool = True,
    ) -> tuple[str, dict, object]:
        sem = self._semaphore
        acquired_sem = False
        while not acquired_sem:
            if cancel_ev.is_set():
                self._raise_cancelled_log(
                    record, log_dir, log_path, t_init,
                    in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                )
            acquired_sem = sem.acquire(timeout=0.1)
        registered_active = False
        active_t0 = t0
        try:
            if cancel_ev.is_set():
                self._raise_cancelled_log(
                    record, log_dir, log_path, t_init,
                    in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                )
            with self._key_lock:
                self._sync_external_locks_unlocked()
                now_pre_call = time.time()
                cd_pre_call = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                pre_call_outage, pre_call_slow = self._evaluate_model_skip_unlocked(
                    cur_model,
                    step,
                    now_pre_call,
                    fallback_models=step_chain,
                    outage_baseline=outage_at_acquire,
                    slow_baseline=slow_at_acquire,
                    owner_token=probe_token,
                    allow_outage_skip=allow_outage_skip,
                )
                pre_call_unusable = bool(
                    (cur_key, cur_model) in self._exhausted
                    or cd_pre_call > now_pre_call
                    or self._has_sibling_pacing_conflict_unlocked(
                        cur_key, cur_model, scheduled_ts, now_pre_call
                    )
                )
                if not (pre_call_outage or pre_call_slow or pre_call_unusable):
                    self._update_call_timestamp_unlocked(cur_key, cur_model, scheduled_ts, now_pre_call)
                    self._active_model_calls[cur_model] = self._active_model_calls.get(cur_model, 0) + 1
                    self._active_step_calls.setdefault((cur_model, step), []).append(now_pre_call)
                    registered_active = True
                    active_t0 = now_pre_call
            if pre_call_outage or pre_call_slow or pre_call_unusable:
                raise _PreCallSkipped(entered_outage=pre_call_outage, entered_slow=pre_call_slow)
            self._tls_api_start_ts.value = active_t0
            res_box: list[tuple[str, dict, object]] = []
            exc_box: list[BaseException] = []
            used_bg_box: list[bool] = []
            used_stream_box: list[bool] = []
            api_hops_box: list[int] = []
            hop_epochs_box: list[list[float]] = []
            call_done = threading.Event()
            tls_timeout = getattr(self._tls_timeout, "value", _UNSET)
            tls_bg = getattr(self._tls_use_background, "value", _UNSET)
            tls_to_retries = getattr(self._tls_timeout_retries, "value", _UNSET)
            tls_key = getattr(self._tls_call_key, "value", cur_key)
            tls_progress_cb = getattr(self._tls_progress_cb, "value", None)
            cancel_cleanup_hooks: list = []

            def _run_cancel_cleanups() -> None:
                for fn in list(cancel_cleanup_hooks):
                    try:
                        fn()
                    except Exception:
                        pass

            def _run_call_once():
                prev_t = getattr(self._tls_timeout, "value", _UNSET)
                prev_bg = getattr(self._tls_use_background, "value", _UNSET)
                prev_used_bg = getattr(self._tls_used_background, "value", _UNSET)
                prev_used_stream = getattr(self._tls_used_stream, "value", _UNSET)
                prev_to_retries = getattr(self._tls_timeout_retries, "value", _UNSET)
                prev_key = getattr(self._tls_call_key, "value", _UNSET)
                prev_hops = getattr(self._tls_api_hops, "value", _UNSET)
                prev_ep = getattr(self._tls_hop_epochs, "value", _UNSET)
                prev_prog = getattr(self._tls_progress_cb, "value", None)
                prev_cc = getattr(self._tls_cancel_cleanup, "value", None)
                self._tls_timeout.value = tls_timeout
                self._tls_use_background.value = tls_bg
                self._tls_used_background.value = False
                self._tls_used_stream.value = False
                self._tls_timeout_retries.value = tls_to_retries
                self._tls_call_key.value = tls_key
                self._tls_api_hops.value = 1
                self._tls_hop_epochs.value = []
                self._tls_progress_cb.value = tls_progress_cb
                self._tls_cancel_cleanup.value = cancel_cleanup_hooks
                try:
                    with bind_cancel_event(cancel_ev):
                        res_box.append(
                            self._call_once(cur_model, step, system, prompt, schema, client=cur_client)
                        )
                except BaseException as call_exc:  # noqa: BLE001
                    exc_box.append(call_exc)
                finally:
                    used_bg_box.append(bool(getattr(self._tls_used_background, "value", False)))
                    used_stream_box.append(bool(getattr(self._tls_used_stream, "value", False)))
                    api_hops_box.append(max(1, int(getattr(self._tls_api_hops, "value", 1) or 1)))
                    hop_epochs_box.append(list(getattr(self._tls_hop_epochs, "value", []) or []))
                    self._tls_timeout.value = prev_t
                    self._tls_use_background.value = prev_bg
                    self._tls_used_background.value = prev_used_bg
                    self._tls_used_stream.value = prev_used_stream
                    self._tls_timeout_retries.value = prev_to_retries
                    self._tls_call_key.value = prev_key
                    self._tls_api_hops.value = prev_hops
                    self._tls_hop_epochs.value = prev_ep
                    self._tls_progress_cb.value = prev_prog
                    self._tls_cancel_cleanup.value = prev_cc
                    call_done.set()

            threading.Thread(target=_run_call_once, name=f"tomtat_call_{step}", daemon=True).start()
            while not call_done.wait(timeout=0.1):
                if cancel_ev.is_set():
                    _run_cancel_cleanups()
                    self._raise_cancelled_log(
                        record, log_dir, log_path, active_t0,
                        in_flight=True, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                    )
            if used_bg_box:
                self._tls_used_background.value = used_bg_box[-1]
            if used_stream_box:
                self._tls_used_stream.value = used_stream_box[-1]
            if api_hops_box:
                self._tls_api_hops.value = api_hops_box[-1]
            if hop_epochs_box:
                self._tls_hop_epochs.value = hop_epochs_box[-1]
            if cancel_ev.is_set():
                _run_cancel_cleanups()
                self._raise_cancelled_log(
                    record, log_dir, log_path, active_t0,
                    in_flight=True, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                )
            if exc_box:
                raise exc_box[0]
            return res_box[0]
        finally:
            if registered_active:
                self._unregister_active_call(cur_model, step, active_t0)
            if acquired_sem:
                sem.release()

    def _release_probe_leases(self, held_probes: list[tuple[str, object]]) -> None:
        """Giải phóng toàn bộ quyền probe half-open đang giữ bởi luồng hiện tại."""
        if not held_probes:
            return
        with self._key_lock:
            while held_probes:
                m_rel, tok_rel = held_probes.pop()
                if self._model_outage_probe_owner.get(m_rel) is tok_rel:
                    self._model_outage_probe_owner.pop(m_rel, None)
                if self._step_slow_probe_owner.get(m_rel) is tok_rel:
                    self._step_slow_probe_owner.pop(m_rel, None)

    def generate_json(
        self,
        step,
        system,
        prompt,
        schema,
        *,
        log_dir=None,
        attempt=0,
        context=None,
        model_override: str | None = None,
    ):
        """Gọi model theo chiến lược TUẦN TỰ:

        - Model ưu tiên theo models_chain (4 Hydrogen -> 3.8 -> 3.6 -> ...), hoặc khóa cứng 1 model duy nhất
          khi `model_override` / `bind_model_override` được chỉ định (không tự fallback sang model khác).
        - Với mỗi model, gọi lần lượt từ con trỏ hiện tại (key kế tiếp sau key thành công gần nhất)
          tới key cuối, rồi quay vòng lại key #1, cho tới khi thành công.
        - 429 RPD/RPM -> đủ 3 lần trên cùng (key, model) mới đánh dấu hết RPD trong chu kỳ ngày.
        - 429 QPS payload trùng lặp -> lỗi tạm thời toàn cục, KHÔNG tính strike RPD và KHÔNG khóa key; chỉ lùi chờ theo payload.
        - 503 / timeout / 5xx / JSON lỗi -> chuyển sang key kế tiếp, vòng sau thử lại key này.
        - Khi mọi key đều hết RPD cho model -> chuyển sang model kế tiếp (trừ khi đang khóa cứng model).
        """
        held_probes: list[tuple[str, object]] = []
        try:
            return self._generate_json_loop(
                step, system, prompt, schema,
                log_dir=log_dir, attempt=attempt, context=context,
                held_probes=held_probes,
                model_override=model_override,
            )
        finally:
            self._release_probe_leases(held_probes)

    def _generate_json_loop(
        self,
        step,
        system,
        prompt,
        schema,
        *,
        log_dir=None,
        attempt=0,
        context=None,
        held_probes=None,
        model_override: str | None = None,
    ):
        if held_probes is None:
            held_probes = []
        self.sync_keys()
        self.sync_config()
        cancel_ev = get_active_cancel_event()
        check_not_cancelled(cancel_ev)
        if self._anti_sweep_tripped:
            raise LLMAntiSweepError(self._anti_sweep_reason or "Cầu dao Anti-Sweep đang kích hoạt.")
        strict_model = normalize_model_override(model_override) or get_active_model_override()
        last_exc: BaseException | None = None
        net_try = 0
        global_qps_hits = 0
        payload_sig = hashlib.sha256(
            f"{step}\0{system or ''}\0{prompt or ''}".encode("utf-8", errors="replace")
        ).hexdigest()[:24]
        step_chain = [strict_model] if strict_model else self.models_chain_for_step(step)
        eff_qps_recovery_rounds = self.max_qps_recovery_rounds if self.backoff_max > 0.5 else 0
        max_regional_recovery = max(0, self.max_rounds_per_model - 1) if self.max_rounds_per_model else 0
        max_non_reg_recovery = max(6, len(step_chain) * 2)
        qps_pass = 0
        regional_passes_used = 0
        non_reg_passes_used = 0
        routing_fallback_passes = 0
        all_outage_waited = 0
        tried_lite_outage_fallback = False
        forced_models_override: list[str] | None = None
        forced_allow_routing_skip: bool | None = None
        saw_regional_hit = False
        storm_errors = 0
        hit_error_cap = False
        active_chain = list(step_chain)
        lite_reserved_this_pass = False

        def _hit_storm_cap() -> bool:
            nonlocal storm_errors, hit_error_cap
            storm_errors += 1
            eff_cap = self._effective_max_errors_per_call()
            if eff_cap > 0 and storm_errors >= eff_cap:
                hit_error_cap = True
                return True
            return False

        def _inspect_all_outage_unlocked(chain_to_check: list[str], now_ts: float) -> tuple[bool, float, list[str], bool]:
            """Kiểm tra xem TOÀN BỘ model còn key trong `chain_to_check` có đang bị outage hoặc probe-busy không.
            Trả về `(all_blocked, earliest_wait_s, blocked_models, has_probe_busy)`."""
            self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now_ts}
            avail = [
                m for m in chain_to_check
                if any((k, m) not in self._exhausted for k in self._api_keys)
            ]
            if not avail:
                return False, 0.0, [], False
            rems: list[float] = []
            has_probe_busy = False
            for m in avail:
                if (not strict_model) and self._is_prioritized_primary_model(m, step):
                    return False, 0.0, [], False
                rem = self._model_outage_until.get(m, 0.0) - now_ts
                if rem > 0.0:
                    rems.append(rem)
                elif self._has_other_outage_probe_unlocked(m):
                    has_probe_busy = True
                    rems.append(min(10.0, max(1.0, float(self.all_outage_inline_wait_s or 10.0))))
                else:
                    return False, 0.0, [], False
            return True, (min(rems) if rems else 0.0), avail, has_probe_busy

        def _format_outage_error(avail_models: list[str], wait_s_val: float) -> LLMAllModelsOutageError:
            rem_int = max(1, int(round(wait_s_val)))
            mins, secs = divmod(rem_int, 60)
            rem_vi = f"{mins} phút {secs} giây" if mins > 0 else f"{secs} giây"
            if strict_model:
                return LLMAllModelsOutageError(
                    f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) "
                    f"đang hạ nhiệt sau bão 503 để bảo toàn RPD (còn ~{rem_vi}) — đã khóa cứng model nên "
                    f"không tự chuyển sang model khác. Hãy chọn model khác, chuyển về 'Tự động', hoặc mở hạ nhiệt trong bảng RPD.",
                    retry_after_s=wait_s_val,
                    outage_models=[strict_model],
                )
            lite_note = (
                " (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
                if lite_reserved_this_pass
                else ""
            )
            return LLMAllModelsOutageError(
                f"Gọi Gemini tạm nghỉ ở bước {step}: Toàn bộ model khả dụng ({', '.join(avail_models)}) "
                f"đều đang hạ nhiệt sau bão 503 để bảo toàn RPD (còn ~{rem_vi}).{lite_note}",
                retry_after_s=wait_s_val,
                outage_models=list(avail_models),
            )

        while True:
            with self._key_lock:
                self._check_and_reset_cycle()
                self._sync_external_locks_unlocked()
                if strict_model:
                    active_chain, lite_reserved_this_pass = [strict_model], False
                else:
                    active_chain, lite_reserved_this_pass = self._effective_step_chain_unlocked(step)
                all_out_now = False
                all_out_wait = 0.0
                all_out_models: list[str] = []
                all_out_probe_busy = False
                healthy_lite_fallback: list[str] = []
                if self.backoff_max > 0.5 and forced_models_override is None:
                    now_loop = time.time()
                    all_out_now, all_out_wait, all_out_models, all_out_probe_busy = _inspect_all_outage_unlocked(
                        active_chain, now_loop
                    )
                    if (
                        all_out_now
                        and not strict_model
                        and self.allow_lite_on_all_non_lite_outage
                        and lite_reserved_this_pass
                        and not tried_lite_outage_fallback
                    ):
                        healthy_lite_fallback = [
                            m for m in step_chain
                            if _is_lite_model(m)
                            and self._model_outage_until.get(m, 0.0) <= now_loop
                            and not self._has_other_outage_probe_unlocked(m)
                            and any((k, m) not in self._exhausted for k in self._api_keys)
                        ]
            if healthy_lite_fallback:
                tried_lite_outage_fallback = True
                forced_models_override = healthy_lite_fallback
                forced_allow_routing_skip = True
            elif all_out_now:
                if (
                    not strict_model
                    and self.all_outage_inline_wait_s > 0.0
                    and all_out_wait <= self.all_outage_inline_wait_s
                    and all_outage_waited < (2 if all_out_probe_busy else 1)
                ):
                    all_outage_waited += 1
                    sleep_with_cancel(all_out_wait + 0.1, cancel_ev)
                    continue
                raise _format_outage_error(all_out_models, all_out_wait)

            ordered_models = (
                [strict_model]
                if strict_model
                else (
                    forced_models_override
                    if forced_models_override is not None
                    else self._ordered_models_for_call(step)
                )
            )
            allow_routing_skip = (
                False
                if strict_model
                else (
                    forced_allow_routing_skip
                    if forced_allow_routing_skip is not None
                    else (forced_models_override is None or len(ordered_models) > 1)
                )
            )
            forced_models_override = None
            forced_allow_routing_skip = None
            saw_regional_cooldown_skip = False
            skipped_routing_models: list[str] = []
            for model_idx, cur_model in enumerate(ordered_models):
                self._release_probe_leases(held_probes)
                if hit_error_cap:
                    break
                check_not_cancelled(cancel_ev)
                if not self._has_available_key(cur_model):
                    continue  # toàn bộ key đã hết RPD cho model này -> model kế tiếp

                downstream_models = ordered_models[model_idx + 1:] if allow_routing_skip else []
                probe_token = object()
                with self._key_lock:
                    skip_before_enter, claimed_outage_probe, claimed_slow_probe = self._try_enter_model_unlocked(
                        cur_model,
                        step,
                        time.time(),
                        downstream_models=downstream_models,
                        probe_token=probe_token,
                        allow_outage_skip=allow_routing_skip,
                    )
                if skip_before_enter:
                    if cur_model not in skipped_routing_models:
                        skipped_routing_models.append(cur_model)
                    continue
                if claimed_outage_probe or claimed_slow_probe:
                    held_probes.append((cur_model, probe_token))

                round_no = 1
                tried_this_round: set[str] = set()
                regional_rpm_keys_this_round: set[str] = set()
                bg_overload_keys_this_round: set[str] = set()
                qps_keys_this_round: set[str] = set()
                skip_model = False
                made_api_call_on_model = False
                qps_streak = 0
                timeouts_on_model = 0
                transient_on_model = 0
                force_bg_next: bool | None = None

                while not skip_model:
                    check_not_cancelled(cancel_ev)
                    with self._key_lock:
                        self._check_and_reset_cycle()
                        now_skip_chk = time.time()
                        slow_at_acquire = (
                            self._step_slow_model_until.get((cur_model, step), 0.0)
                            if step in self.slow_step_threshold_s
                            else 0.0
                        )
                        eff_slow_baseline = slow_at_acquire if force_bg_next is not None else 0.0
                        retry_skip_outage = False
                        retry_skip_slow = False
                        if tried_this_round:
                            retry_skip_outage, retry_skip_slow = self._evaluate_model_skip_unlocked(
                                cur_model,
                                step,
                                now_skip_chk,
                                fallback_models=downstream_models,
                                outage_baseline=0.0,
                                slow_baseline=eff_slow_baseline,
                                owner_token=probe_token,
                                allow_outage_skip=allow_routing_skip,
                            )
                        should_skip_cooled = (
                            False
                            if (retry_skip_outage or retry_skip_slow)
                            else (
                                self._should_skip_cooled_model_unlocked(
                                    cur_model, downstream_models, tried_this_round, now_skip_chk
                                )
                                if downstream_models
                                else False
                            )
                        )
                        all_regional_cooled = (
                            False
                            if (retry_skip_outage or retry_skip_slow or should_skip_cooled)
                            else self._all_remaining_keys_in_regional_cooldown_unlocked(
                                cur_model, ordered_models, model_idx, tried_this_round, now_skip_chk
                            )
                        )
                        if should_skip_cooled:
                            has_reg_reason = any(
                                self._get_cooldown_reason_unlocked(k, cur_model) == "regional_rpm"
                                for k in self._api_keys
                                if (k, cur_model) not in self._exhausted
                                and (not tried_this_round or k not in tried_this_round)
                            )
                            if has_reg_reason:
                                saw_regional_cooldown_skip = True
                        elif all_regional_cooled:
                            saw_regional_cooldown_skip = True
                    if retry_skip_outage or retry_skip_slow or should_skip_cooled or all_regional_cooled:
                        if (
                            not made_api_call_on_model
                            and not all_regional_cooled
                            and cur_model not in skipped_routing_models
                        ):
                            skipped_routing_models.append(cur_model)
                        skip_model = True
                        break
                    cur_key, cur_client, wait_s, scheduled_ts = self._acquire_paced_key_client_with_ts(
                        cur_model, skip=tried_this_round
                    )
                    if cur_key is None:
                        if not self._has_available_key(cur_model):
                            break  # mọi key đã hết RPD (429) -> model kế tiếp
                        with self._key_lock:
                            non_exh_tried = [
                                k for k in tried_this_round
                                if (k, cur_model) not in self._exhausted
                            ]
                        all_regional_in_round = (
                            bool(non_exh_tried)
                            and set(non_exh_tried).issubset(regional_rpm_keys_this_round)
                        )
                        if all_regional_in_round:
                            break  # toàn bộ key thử trong vòng đều gặp RPM vùng -> chuyển sang model dự phòng / vòng phục hồi
                        all_cooled_in_round = (
                            bool(non_exh_tried)
                            and bool(bg_overload_keys_this_round)
                            and set(non_exh_tried).issubset(
                                regional_rpm_keys_this_round | bg_overload_keys_this_round | qps_keys_this_round
                            )
                        )
                        if all_cooled_in_round:
                            break  # toàn bộ key khả dụng trong vòng đều gặp 429 xử lý nền / RPM vùng / QPS -> chuyển model dự phòng ngay
                        non_reg_tried = max(0, len(non_exh_tried) - len(regional_rpm_keys_this_round))
                        if (
                            self._is_prioritized_primary_model(cur_model, step)
                            and non_reg_tried > 0
                            and (
                                (timeouts_on_model > 0 and (timeouts_on_model + transient_on_model) >= non_reg_tried)
                                or (
                                    self.max_transient_per_model
                                    and transient_on_model >= self.max_transient_per_model
                                    and transient_on_model >= non_reg_tried
                                )
                            )
                        ):
                            break  # toàn bộ key khả dụng trong vòng đều timeout/503 -> tạm chuyển model dự phòng cho lượt gọi này
                        if (
                            self._is_prioritized_primary_model(cur_model, step)
                            and qps_streak >= 3
                            and qps_streak >= max(1, non_reg_tried)
                        ):
                            break  # đã quét hết 1 vòng toàn bộ key của model chính mà vẫn bị 429 QPS -> chuyển model dự phòng / vòng phục hồi
                        # Đã quét hết 1 vòng pool mà chưa thành công (503 / lỗi tạm thời) -> quay lại từ đầu
                        if self.max_rounds_per_model and round_no >= self.max_rounds_per_model:
                            break  # tạm hạ xuống model kế tiếp cho lượt gọi này (không đánh dấu hết RPD)
                        round_no += 1
                        tried_this_round.clear()
                        regional_rpm_keys_this_round.clear()
                        bg_overload_keys_this_round.clear()
                        qps_keys_this_round.clear()
                        sleep_with_cancel(max(0.0, min(self.backoff_max, self.backoff_base)), cancel_ev)
                        continue

                    prev_tls_pm = getattr(self._tls_payload_model, "value", _UNSET)
                    self._tls_payload_model.value = cur_model
                    try:
                        payload_wait_s = self._reserve_payload_wait(payload_sig, min_wait_s=wait_s)
                        gateway_wait_s = self._reserve_gateway_wait(min_wait_s=max(wait_s, payload_wait_s))
                    finally:
                        self._tls_payload_model.value = prev_tls_pm
                    eff_wait_s = max(wait_s, payload_wait_s, gateway_wait_s)
                    payload_reserved = wait_s <= 0.0

                    with self._key_lock:
                        self._sync_external_locks_unlocked()
                        now_pre_sleep = time.time()
                        pre_sleep_outage, pre_sleep_slow = self._evaluate_model_skip_unlocked(
                            cur_model,
                            step,
                            now_pre_sleep,
                            fallback_models=downstream_models,
                            outage_baseline=0.0,
                            slow_baseline=eff_slow_baseline,
                            owner_token=probe_token,
                            allow_outage_skip=allow_routing_skip,
                        )
                        pre_sleep_cd = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                        pre_sleep_unusable = bool(
                            (cur_key, cur_model) in self._exhausted
                            or (pre_sleep_cd > scheduled_ts + 0.01 and pre_sleep_cd > now_pre_sleep)
                        )
                        init_wait_reason = (
                            self._compute_wait_reason_unlocked(
                                cur_key, cur_model, payload_sig, eff_wait_s, wait_s, now_pre_sleep
                            )
                            if not (pre_sleep_outage or pre_sleep_slow or pre_sleep_unusable)
                            else ""
                        )
                    if pre_sleep_outage or pre_sleep_slow:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        if not made_api_call_on_model and cur_model not in skipped_routing_models:
                            skipped_routing_models.append(cur_model)
                        skip_model = True
                        break
                    if pre_sleep_unusable:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        continue
                    if eff_wait_s > 0.0 and now_pre_sleep + eff_wait_s > scheduled_ts + 0.01:
                        target_sched_ts = now_pre_sleep + eff_wait_s
                        self._update_call_timestamp(cur_key, cur_model, scheduled_ts, target_sched_ts)
                        scheduled_ts = target_sched_ts

                    tried_this_round.add(cur_key)
                    net_try += 1
                    key_lbl = self._key_label(cur_key)
                    call_timeout = self._compute_call_timeout_s(
                        cur_model, system, prompt, timeout_retries=timeouts_on_model, step=step
                    )
                    will_use_bg = self._should_use_background(
                        call_timeout, cur_client, force_bg=force_bg_next, model_name=cur_model
                    )
                    inter_obj_init = getattr(cur_client, "interactions", None)
                    will_use_stream = bool(
                        self.use_streaming
                        and _supports_streaming_create(getattr(inter_obj_init, "create", None))
                        and (not will_use_bg or _supports_streaming_get(getattr(inter_obj_init, "get", None)))
                    )
                    if (
                        will_use_bg
                        and call_timeout is not None
                        and call_timeout >= 180.0
                        and self.background_min_wait_s > 0.0
                    ):
                        bg_floor = (
                            max(self.background_min_wait_s, 1200.0)
                            if timeouts_on_model >= 1
                            else self.background_min_wait_s
                        )
                        call_timeout = round(max(call_timeout, bg_floor), 1)
                    t_init = time.time()
                    record = {
                        "step": step,
                        "attempt": attempt,
                        "net_try": net_try,
                        "model": cur_model,
                        **({"model_override": strict_model} if strict_model else {}),
                        "key_label": key_lbl,
                        "round": round_no,
                        "timeout_s": call_timeout,
                        **({"background": True} if will_use_bg else {}),
                        **({"stream": True} if will_use_stream else {}),
                        "started_at": datetime.now().isoformat(timespec="seconds"),
                        "started_epoch": round(t_init, 3),
                        "in_progress": True,
                        "phase": "waiting_rpm" if eff_wait_s >= 0.5 else "calling_api",
                        "wait_s": round(eff_wait_s, 1) if eff_wait_s >= 0.5 else 0,
                        **({"wait_reason": init_wait_reason} if init_wait_reason else {}),
                        "status": "waiting" if eff_wait_s >= 0.5 else "running",
                        "generation_config": self._gen_config(step, cur_model, timeout_retries=timeouts_on_model),
                        "system": system,
                        "prompt": prompt,
                        "schema": schema,
                    }
                    log_path = write_log(log_dir, record, self._api_keys)

                    if eff_wait_s > 0:
                        with self._key_lock:
                            self._sync_external_locks_unlocked()
                            now_before_wait = time.time()
                            cooldown_before_wait = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                            payload_penalty_before_wait = max(
                                self._payload_penalty_ts.get(payload_sig, 0.0),
                                self._payload_model_penalty_ts.get((payload_sig, cur_model), 0.0),
                            )
                            pre_wait_outage, pre_wait_slow = self._evaluate_model_skip_unlocked(
                                cur_model,
                                step,
                                now_before_wait,
                                fallback_models=downstream_models,
                                outage_baseline=0.0,
                                slow_baseline=eff_slow_baseline,
                                owner_token=probe_token,
                                allow_outage_skip=allow_routing_skip,
                            )
                            pre_wait_unusable = bool(
                                (cur_key, cur_model) in self._exhausted
                                or (cooldown_before_wait > scheduled_ts + 0.01 and cooldown_before_wait > now_before_wait)
                            )
                        if pre_wait_outage or pre_wait_slow or pre_wait_unusable:
                            self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="skipped",
                                action=(
                                    "fallback_model_outage"
                                    if pre_wait_outage
                                    else ("fallback_slow_model" if pre_wait_slow else "requeue_after_wait")
                                ),
                            )
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if pre_wait_outage or pre_wait_slow:
                                if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                    skipped_routing_models.append(cur_model)
                                skip_model = True
                                break
                            tried_this_round.discard(cur_key)
                            continue
                        total_waited_s = 0.0
                        rem_wait_s = eff_wait_s
                        abort_to_next_model = False
                        abort_to_next_key = False
                        with self._key_lock:
                            outage_wake_ev = self._get_outage_wake_event_unlocked(cur_model)
                        while rem_wait_s > 0:
                            sleep_target_s = rem_wait_s + 0.05
                            if time.sleep is _REAL_TIME_SLEEP and self.backoff_max > 0.5 and sleep_target_s > 0.5:
                                slept_chunk_total = 0.0
                                while slept_chunk_total < sleep_target_s:
                                    if cancel_ev is not None and cancel_ev.is_set():
                                        self._raise_cancelled_log(
                                            record, log_dir, log_path, t_init,
                                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                        )
                                    if outage_wake_ev.is_set():
                                        break
                                    step_s = min(0.4, sleep_target_s - slept_chunk_total)
                                    if cancel_ev is not None:
                                        if cancel_ev.wait(timeout=step_s):
                                            self._raise_cancelled_log(
                                                record, log_dir, log_path, t_init,
                                                in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                            )
                                    else:
                                        if outage_wake_ev.wait(timeout=step_s):
                                            break
                                    slept_chunk_total += step_s
                                total_waited_s += min(rem_wait_s, slept_chunk_total)
                            else:
                                if cancel_ev is not None:
                                    if cancel_ev.wait(timeout=sleep_target_s):
                                        self._raise_cancelled_log(
                                            record, log_dir, log_path, t_init,
                                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                        )
                                else:
                                    time.sleep(sleep_target_s)
                                total_waited_s += rem_wait_s
                            # Trong lúc ngủ chờ, luồng khác có thể đã đánh dấu key cạn RPD, phạt cooldown mới,
                            # model vào bão 503/probe half-open/chậm bước nhẹ (cooldown hoặc in-flight),
                            # hoặc vừa gặp 429 QPS và đẩy _global_qps_next_ts / _model_qps_next_ts ra xa hơn.
                            with self._key_lock:
                                self._sync_external_locks_unlocked()
                                now_after_wait = time.time()
                                cur_cd = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                                entered_outage, entered_slow = self._evaluate_model_skip_unlocked(
                                    cur_model,
                                    step,
                                    now_after_wait,
                                    fallback_models=downstream_models,
                                    outage_baseline=0.0,
                                    slow_baseline=eff_slow_baseline,
                                    owner_token=probe_token,
                                    allow_outage_skip=allow_routing_skip,
                                )
                                became_unusable = (
                                    (cur_key, cur_model) in self._exhausted
                                    or (cur_cd > scheduled_ts + 0.01 and cur_cd > now_after_wait)
                                )
                                need_qps_gate_wait = 0.0
                                need_pacing_wait = 0.0
                                cur_payload_penalty = max(
                                    self._payload_penalty_ts.get(payload_sig, 0.0),
                                    self._payload_model_penalty_ts.get((payload_sig, cur_model), 0.0),
                                )
                                if not (entered_outage or entered_slow or became_unusable):
                                    if self.backoff_max > 0.5:
                                        qps_due = max(
                                            self._global_qps_next_ts,
                                            self._model_qps_next_ts.get(cur_model, 0.0),
                                        )
                                        if cur_payload_penalty > payload_penalty_before_wait + 0.02:
                                            qps_due = max(qps_due, cur_payload_penalty)
                                        if qps_due > now_after_wait + 0.02:
                                            need_qps_gate_wait = qps_due - now_after_wait
                                    need_pacing_wait = self._sibling_pacing_wait_unlocked(
                                        cur_key, cur_model, scheduled_ts, now_after_wait
                                    )
                                aborted_qps_spiral = bool(
                                    self.backoff_max >= 2.0
                                    and not (entered_outage or entered_slow or became_unusable)
                                    and need_qps_gate_wait > 12.0
                                    and total_waited_s >= 10.0
                                    and self._has_non_outage_fallback_unlocked(
                                        cur_model, now_after_wait, models_chain=downstream_models, owner_token=probe_token
                                    )
                                )
                                if not (entered_outage or entered_slow or became_unusable or aborted_qps_spiral):
                                    req_prelim_wait = max(need_qps_gate_wait, need_pacing_wait)
                                    if req_prelim_wait > 0.0:
                                        prelim_sched_ts = now_after_wait + req_prelim_wait
                                        if prelim_sched_ts > scheduled_ts + 0.01:
                                            self._update_call_timestamp_unlocked(
                                                cur_key, cur_model, scheduled_ts, prelim_sched_ts
                                            )
                                            scheduled_ts = prelim_sched_ts
                            if entered_outage or entered_slow or became_unusable or aborted_qps_spiral:
                                self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                                record.update(
                                    in_progress=False,
                                    phase="done",
                                    status="skipped",
                                    action=(
                                        "fallback_model_outage"
                                        if entered_outage
                                        else (
                                            "fallback_slow_model"
                                            if entered_slow
                                            else ("fallback_qps_wait" if aborted_qps_spiral else "requeue_after_wait")
                                        )
                                    ),
                                )
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if entered_outage or entered_slow or aborted_qps_spiral:
                                    if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                        skipped_routing_models.append(cur_model)
                                    abort_to_next_model = True
                                else:
                                    tried_this_round.discard(cur_key)
                                    abort_to_next_key = True
                                break
                            if need_qps_gate_wait > 0.0 or need_pacing_wait > 0.0 or not payload_reserved:
                                prev_tls_pm_w = getattr(self._tls_payload_model, "value", _UNSET)
                                self._tls_payload_model.value = cur_model
                                try:
                                    extra_p_wait = 0.0
                                    if not payload_reserved:
                                        payload_reserved = True
                                        extra_p_wait = self._reserve_payload_wait(payload_sig, min_wait_s=0.0)
                                    req_extra_wait = max(need_qps_gate_wait, need_pacing_wait, extra_p_wait)
                                    if req_extra_wait > 0.0:
                                        payload_penalty_before_wait = max(payload_penalty_before_wait, cur_payload_penalty)
                                        extra_g_wait = self._reserve_gateway_wait(min_wait_s=req_extra_wait)
                                finally:
                                    self._tls_payload_model.value = prev_tls_pm_w
                                if req_extra_wait > 0.0:
                                    rem_wait_s = max(req_extra_wait, extra_g_wait)
                                    target_sched_ts = now_after_wait + rem_wait_s
                                    if target_sched_ts > scheduled_ts + 0.01:
                                        self._update_call_timestamp(cur_key, cur_model, scheduled_ts, target_sched_ts)
                                        scheduled_ts = target_sched_ts
                                    new_total_wait = total_waited_s + rem_wait_s
                                    if new_total_wait >= 0.5:
                                        with self._key_lock:
                                            up_reason = self._compute_wait_reason_unlocked(
                                                cur_key, cur_model, payload_sig, rem_wait_s, need_pacing_wait, now_after_wait
                                            )
                                        record.update(
                                            phase="waiting_rpm",
                                            status="waiting",
                                            wait_s=round(new_total_wait, 1),
                                            **({"wait_reason": up_reason} if up_reason else {}),
                                        )
                                        log_path = write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    continue
                            rem_wait_s = 0.0
                        if abort_to_next_model:
                            break
                        if abort_to_next_key:
                            continue

                    if cancel_ev is not None and cancel_ev.is_set():
                        self._raise_cancelled_log(
                            record, log_dir, log_path, t_init,
                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                        )

                    call_system, call_prompt = self._differentiate_request_payload(
                        step,
                        system,
                        prompt,
                        cur_model=cur_model,
                        key_lbl=key_lbl,
                        net_try=net_try,
                        attempt=attempt,
                        global_qps_hits=global_qps_hits,
                        qps_pass=qps_pass,
                        log_dir=log_dir,
                        context=context,
                    )

                    t0 = time.time()
                    record.update(
                        started_at=datetime.now().isoformat(timespec="seconds"),
                        started_epoch=round(t0, 3),
                        in_progress=True,
                        phase="calling_api",
                        status="running",
                    )
                    log_path = write_log(log_dir, record, self._api_keys, log_path=log_path)

                    used_bg = False
                    used_stream = False
                    api_call_t0 = t0
                    progress_lock = threading.Lock()
                    progress_state = {"closed": False, "last_write": 0.0, "last_phase": "", "last_reconn": 0}

                    def _on_live_progress(update: dict, *, force: bool = False) -> None:
                        if not isinstance(update, dict):
                            return
                        with progress_lock:
                            if progress_state["closed"]:
                                return
                            if cancel_ev is not None and cancel_ev.is_set():
                                return
                            now_p = time.monotonic()
                            new_phase = str(update.get("stream_phase") or "")
                            new_reconn = int(update.get("stream_reconnects") or 0)
                            changed_state = (
                                new_phase != progress_state["last_phase"]
                                or new_reconn != progress_state["last_reconn"]
                            )
                            record.update(update)
                            if not (log_dir is not None and log_path is not None):
                                return
                            if not (force or changed_state or (now_p - progress_state["last_write"]) >= 2.0):
                                return
                            progress_state["last_write"] = now_p
                            progress_state["last_phase"] = new_phase
                            progress_state["last_reconn"] = new_reconn
                            snap = dict(record)
                        try:
                            write_log(log_dir, snap, self._api_keys, log_path=log_path)
                        except Exception:
                            pass

                    try:
                        prev_tls_timeout = getattr(self._tls_timeout, "value", _UNSET)
                        prev_tls_bg = getattr(self._tls_use_background, "value", _UNSET)
                        prev_tls_used_bg = getattr(self._tls_used_background, "value", _UNSET)
                        prev_tls_used_stream = getattr(self._tls_used_stream, "value", _UNSET)
                        prev_tls_to_retries = getattr(self._tls_timeout_retries, "value", _UNSET)
                        prev_tls_key = getattr(self._tls_call_key, "value", _UNSET)
                        prev_tls_hops = getattr(self._tls_api_hops, "value", _UNSET)
                        prev_tls_ep = getattr(self._tls_hop_epochs, "value", _UNSET)
                        prev_tls_api_start = getattr(self._tls_api_start_ts, "value", _UNSET)
                        prev_tls_progress = getattr(self._tls_progress_cb, "value", None)
                        self._tls_timeout.value = call_timeout
                        self._tls_use_background.value = force_bg_next if force_bg_next is not None else _UNSET
                        self._tls_used_background.value = False
                        self._tls_used_stream.value = False
                        self._tls_timeout_retries.value = timeouts_on_model
                        self._tls_call_key.value = cur_key
                        self._tls_api_hops.value = 1
                        self._tls_hop_epochs.value = []
                        self._tls_api_start_ts.value = t0
                        self._tls_progress_cb.value = _on_live_progress
                        try:
                            if cancel_ev is None:
                                sem = self._semaphore
                                with sem:
                                    registered_active = False
                                    active_t0 = t0
                                    try:
                                        with self._key_lock:
                                            self._sync_external_locks_unlocked()
                                            now_pre_call = time.time()
                                            cd_pre_call = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                                            pre_call_outage, pre_call_slow = self._evaluate_model_skip_unlocked(
                                                cur_model,
                                                step,
                                                now_pre_call,
                                                fallback_models=downstream_models,
                                                outage_baseline=0.0,
                                                slow_baseline=eff_slow_baseline,
                                                owner_token=probe_token,
                                                allow_outage_skip=allow_routing_skip,
                                            )
                                            pre_call_unusable = bool(
                                                (cur_key, cur_model) in self._exhausted
                                                or cd_pre_call > now_pre_call
                                                or self._has_sibling_pacing_conflict_unlocked(
                                                    cur_key, cur_model, scheduled_ts, now_pre_call
                                                )
                                            )
                                            if not (pre_call_outage or pre_call_slow or pre_call_unusable):
                                                self._update_call_timestamp_unlocked(
                                                    cur_key, cur_model, scheduled_ts, now_pre_call
                                                )
                                                self._active_model_calls[cur_model] = (
                                                    self._active_model_calls.get(cur_model, 0) + 1
                                                )
                                                self._active_step_calls.setdefault((cur_model, step), []).append(
                                                    now_pre_call
                                                )
                                                registered_active = True
                                                active_t0 = now_pre_call
                                        if pre_call_outage or pre_call_slow or pre_call_unusable:
                                            raise _PreCallSkipped(
                                                entered_outage=pre_call_outage,
                                                entered_slow=pre_call_slow,
                                            )
                                        self._tls_api_start_ts.value = active_t0
                                        text, usage, status = self._call_once(
                                            cur_model, step, call_system, call_prompt, schema, client=cur_client
                                        )
                                    finally:
                                        if registered_active:
                                            self._unregister_active_call(cur_model, step, active_t0)
                            else:
                                text, usage, status = self._call_once_cancellable(
                                    cancel_ev, cur_model, step, call_system, call_prompt, schema, cur_client,
                                    cur_key, scheduled_ts, t_init, t0, record, log_dir, log_path,
                                    step_chain=downstream_models,
                                    outage_at_acquire=0.0,
                                    slow_at_acquire=eff_slow_baseline,
                                    probe_token=probe_token,
                                    allow_outage_skip=allow_routing_skip,
                                )
                            call_hops = max(1, int(getattr(self._tls_api_hops, "value", 1) or 1))
                            extra_hop_epochs = list(getattr(self._tls_hop_epochs, "value", []) or [])
                        finally:
                            with progress_lock:
                                progress_state["closed"] = True
                            raw_start_ts = getattr(self._tls_api_start_ts, "value", t0)
                            api_call_t0 = float(raw_start_ts) if isinstance(raw_start_ts, (int, float)) else t0
                            used_bg = bool(getattr(self._tls_used_background, "value", False))
                            used_stream = bool(getattr(self._tls_used_stream, "value", False))
                            self._tls_timeout.value = prev_tls_timeout
                            self._tls_use_background.value = prev_tls_bg
                            self._tls_used_background.value = prev_tls_used_bg
                            self._tls_used_stream.value = prev_tls_used_stream
                            self._tls_timeout_retries.value = prev_tls_to_retries
                            self._tls_call_key.value = prev_tls_key
                            self._tls_api_hops.value = prev_tls_hops
                            self._tls_hop_epochs.value = prev_tls_ep
                            self._tls_api_start_ts.value = prev_tls_api_start
                            self._tls_progress_cb.value = prev_tls_progress
                            if used_bg:
                                record["background"] = True
                            else:
                                record.pop("background", None)
                            if used_stream:
                                record["stream"] = True
                            else:
                                record.pop("stream", None)
                        made_api_call_on_model = True
                        qps_streak = 0
                        with self._key_lock:
                            self._idle_429_strikes.pop((cur_key, cur_model), None)
                            self._key_zero_regional_streak.pop((cur_key, cur_model), None)
                            self._clear_cooldown_unlocked(cur_key, model=cur_model)
                        if call_hops > 1:
                            record["api_hops"] = call_hops
                            record["hop_epochs"] = [round(api_call_t0, 3)] + extra_hop_epochs
                        self._increment_rpd(cur_model, cur_key, category="ok", count=call_hops)
                        now_ok = time.time()
                        dur = now_ok - api_call_t0
                        is_light_step_ok = bool(
                            self.backoff_max > 0.5
                            and self.slow_step_cooldown_s > 0.0
                            and step in self.slow_step_threshold_s
                            and not self._is_prioritized_primary_model(cur_model, step)
                        )
                        if is_light_step_ok and dur >= self.slow_step_threshold_s[step]:
                            with self._key_lock:
                                self._mark_model_slow_steps_unlocked(cur_model, now_ok, escalate=True)
                        record.update(
                            in_progress=False,
                            phase="done",
                            duration_s=round(dur, 2),
                            response_text=text,
                            usage=usage,
                            status=str(status),
                            api_status=str(status) if status is not None else "",
                        )
                        if str(status or "").lower() == "incomplete" or not (text or "").strip():
                            thought_tok = (usage or {}).get("total_thought_tokens") or 0
                            out_tok = (usage or {}).get("total_output_tokens") or 0
                            max_tok = (record.get("generation_config") or {}).get("max_output_tokens")
                            if str(status or "").lower() == "incomplete" or (
                                max_tok and (thought_tok + out_tok) >= int(max_tok)
                            ):
                                err_msg = (
                                    f"Phản hồi bị cắt do chạm trần max_output_tokens={max_tok} "
                                    f"(api_status={status}, think={thought_tok}, out={out_tok}); "
                                    f"hãy tăng max_output_tokens hoặc giảm thinking_level"
                                )
                            else:
                                err_msg = (
                                    f"Phản hồi rỗng từ Gemini (api_status={status}, "
                                    f"think={thought_tok}, out={out_tok})"
                                )
                            self._touch_payload_gap_after_failure(payload_sig)
                            record.update(status="error", error=err_msg)
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            last_exc = LLMError(err_msg)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        data = _parse_json(text)
                        with self._key_lock:
                            outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                            if api_call_t0 >= outage_set_at - 1e-6:
                                had_saved_outage = cur_model in self._model_outage_until
                                self._model_503_streak.pop(cur_model, None)
                                self._model_timeout_streak.pop(cur_model, None)
                                self._model_outage_until.pop(cur_model, None)
                                self._model_outage_set_at.pop(cur_model, None)
                                self._model_outage_strikes.pop(cur_model, None)
                                self._model_timeout_outage_strikes.pop(cur_model, None)
                                self._model_recovering.discard(cur_model)
                                if self._model_outage_probe_owner.get(cur_model) is probe_token:
                                    self._model_outage_probe_owner.pop(cur_model, None)
                                if had_saved_outage:
                                    self._save_quota_state_unlocked()
                            if is_light_step_ok and dur < self.slow_step_threshold_s[step]:
                                # Chỉ dọn slow cooldown nếu cuộc gọi này thực sự bắt đầu sau mốc ghi nhận chậm gần nhất
                                # (tránh luồng anh em cũ tình cờ xong nhanh xóa mất cooldown luồng khác vừa đặt).
                                latest_set_at = max(
                                    (self._step_slow_model_set_at.get((cur_model, s), 0.0) for s in self.slow_step_threshold_s),
                                    default=0.0,
                                )
                                if api_call_t0 >= latest_set_at - 1e-6:
                                    for s in self.slow_step_threshold_s:
                                        self._step_slow_model_until.pop((cur_model, s), None)
                                        self._step_slow_model_set_at.pop((cur_model, s), None)
                                    self._step_slow_strikes.pop(cur_model, None)
                                    self._step_slow_recovering.discard(cur_model)
                                    if self._step_slow_probe_owner.get(cur_model) is probe_token:
                                        self._step_slow_probe_owner.pop(cur_model, None)
                        record["parsed_ok"] = True
                        write_log(log_dir, record, self._api_keys, log_path=log_path)
                        return LLMResult(data=data, text=text, usage=usage, duration_s=dur, model=cur_model)
                    except LLMCancelledError:
                        raise
                    except _PreCallSkipped as skip_exc:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="skipped",
                            action=(
                                "fallback_model_outage"
                                if skip_exc.entered_outage
                                else ("fallback_slow_model" if skip_exc.entered_slow else "requeue_after_wait")
                            ),
                        )
                        write_log(log_dir, record, self._api_keys, log_path=log_path)
                        if skip_exc.entered_outage or skip_exc.entered_slow:
                            if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                skipped_routing_models.append(cur_model)
                            skip_model = True
                            break
                        tried_this_round.discard(cur_key)
                        continue
                    except json.JSONDecodeError as exc:
                        made_api_call_on_model = True
                        qps_streak = 0
                        self._touch_payload_gap_after_failure(payload_sig)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(time.time() - api_call_t0, 2),
                            error=f"JSON không hợp lệ: {exc}",
                        )
                        write_log(log_dir, record, self._api_keys, log_path=log_path)
                        last_exc = exc
                        if _hit_storm_cap():
                            skip_model = True
                            break
                        continue  # thử key kế tiếp
                    except Exception as exc:  # noqa: BLE001
                        made_api_call_on_model = True
                        err_str = _redact(f"{type(exc).__name__}: {exc}", self._api_keys)
                        st_code = _status_of(exc)
                        manual_hops_done = max(0, int(getattr(exc, "_tomtat_completed_hops", 0) or 0))
                        exc_c_ids = _extract_continuation_ids(exc)
                        extra_unpaced_hops = max(0, (len(exc_c_ids) - 1) - manual_hops_done) if exc_c_ids else 0
                        if extra_unpaced_hops > 0:
                            self._record_extra_hops(cur_key, cur_model, extra_unpaced_hops)
                        completed_hops = max(manual_hops_done, max(0, len(exc_c_ids) - 1) if exc_c_ids else 0)
                        if completed_hops > 0:
                            self._increment_rpd(cur_model, cur_key, category="ok", count=completed_hops)
                            record["completed_hops"] = completed_hops
                            record["api_hops"] = completed_hops + 1
                            hop_eps = getattr(exc, "_tomtat_hop_epochs", None)
                            if isinstance(hop_eps, list) and hop_eps:
                                record["hop_epochs"] = [round(api_call_t0, 3)] + hop_eps
                        # Lỗi 503 (high demand), 500, 502, 504 hoặc Timeout vẫn được tính vào ước tính RPD
                        if _error_consumes_rpd(err_str, st_code):
                            self._increment_rpd(cur_model, cur_key, category="transient")
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(time.time() - api_call_t0, 2),
                            error=err_str,
                        )
                        last_exc = exc
                        err_lower = err_str.lower()
                        is_quota_429 = (
                            st_code == 429
                            or "resource_exhausted" in err_lower
                            or "resource has been exhausted" in err_lower
                            or "exceeded a quota" in err_lower
                            or "quota exceeded" in err_lower
                            or "too_many_requests" in err_lower
                        )
                        if is_quota_429:
                            if _is_payload_qps_429(err_lower):
                                # Giới hạn QPS theo payload giống nhau trên cổng Google: KHÔNG tính strike RPD, KHÔNG khóa key
                                with self._key_lock:
                                    self._key_qps_counts[(cur_key, cur_model)] = (
                                        self._key_qps_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    self._save_quota_state_unlocked()
                                qps_streak += 1
                                global_qps_hits += 1
                                qps_keys_this_round.add(cur_key)
                                qps_backoff_step = (qps_streak + qps_pass) if self.backoff_max >= 2.0 else global_qps_hits
                                self._schedule_payload_qps_backoff(payload_sig, qps_backoff_step, model=cur_model)
                                record["action"] = "backoff_payload_qps"
                                record["qps_retry"] = qps_streak
                                if qps_pass > 0:
                                    record["qps_recovery_round"] = qps_pass
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                if not getattr(self, "hop_key_on_transient", True):
                                    # Chế độ không nhảy key khi 429 QPS: ở lại đúng key hiện tại sau backoff, tối đa 2 lần rồi trượt model
                                    tried_this_round.discard(cur_key)
                                    if qps_streak >= 2:
                                        skip_model = True
                                    continue
                                if qps_streak >= 3:
                                    # Khi bật ưu tiên dùng hết model chính (vd gemini-4-hydrogen) và vẫn còn key chưa thử
                                    # trong vòng này, KHÔNG nhảy xuống model thấp hơn chỉ vì 3 lần 429 QPS tạm thời;
                                    # nhưng chặn tối đa primary_qps_cap lần/vòng (tính cả khi QPS xen kẽ nhiều lỗi nền BG429)
                                    # để tránh quét cạn hàng chục key trong một cơn bão QPS.
                                    primary_qps_cap = max(6, min(8, len(self._api_keys)))
                                    combined_qps_bg = qps_streak + (len(bg_overload_keys_this_round) if len(self._api_keys) > 6 else 0)
                                    if (
                                        combined_qps_bg < primary_qps_cap
                                        and self._is_prioritized_primary_model(cur_model, step)
                                        and self._has_untried_available_key(cur_model, tried_this_round)
                                    ):
                                        continue
                                    skip_model = True
                                continue
                            if _is_regional_rpm_429(err_lower):
                                if _is_zero_quota_limit_token(err_lower):
                                    # Project bị Google đặt hạn mức vùng = 0 (Warned/Restricted):
                                    # khóa ngay toàn bộ model của key trong chu kỳ hiện tại để tránh gửi lặp vô ích.
                                    with self._key_lock:
                                        self._key_regional_rpm_counts[(cur_key, cur_model)] = (
                                            self._key_regional_rpm_counts.get((cur_key, cur_model), 0) + 1
                                        )
                                        self._quarantine_zero_quota_key_unlocked(cur_key, cur_model, err_str)
                                        if self.backoff_max >= 2.0:
                                            t_zq_gap = time.time() + 1.5
                                            if t_zq_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_zq_gap
                                        self._save_quota_state_unlocked()
                                    record["action"] = "mark_exhausted_rpd"
                                    record["rate_limit_kind"] = "zero_quota_regional"
                                    write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    if self._anti_sweep_tripped:
                                        raise LLMAntiSweepError(self._anti_sweep_reason)
                                    if _hit_storm_cap():
                                        skip_model = True
                                        break
                                    continue
                                # Giới hạn RPM theo vùng tạm thời ('Request limit per minute for a region', KHÔNG phải quota=0):
                                # KHÔNG đánh dấu _exhausted và KHÔNG tăng _idle_429_strikes.
                                # Không xóa qps_streak khi xen kẽ QPS + regional để tránh quét lặp vô hạn quá ngưỡng QPS.
                                saw_regional_hit = True
                                regional_rpm_keys_this_round.add(cur_key)
                                with self._key_lock:
                                    self._key_regional_rpm_counts[(cur_key, cur_model)] = (
                                        self._key_regional_rpm_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    self._record_zero_regional_and_cooldown_unlocked(cur_key, cur_model, err_lower)
                                    self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                    if self.backoff_max >= 2.0:
                                        t_rg_gap = time.time() + 1.5
                                        if t_rg_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_rg_gap
                                    self._save_quota_state_unlocked()
                                record["action"] = "cooldown_regional_rpm"
                                record["rate_limit_kind"] = "regional_rpm"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if _is_transient_processing_429(err_lower):
                                # Trong chế độ background=True, Google trả về thông điệp chung
                                # 'RESOURCE_EXHAUSTED: There was a problem processing your request' cho cả khi
                                # key đã hết RPD ngày (20/20) lẫn quá tải xử lý nền tạm thời.
                                # Vì vậy phải đặt cooldown theo cặp (key, model) và đếm strike 429:
                                # đủ 3 lần liên tiếp không thành công xen giữa sẽ khóa (key, model) trong chu kỳ ngày.
                                # Giữ nguyên qps_streak nếu vừa xen kẽ 429 QPS để thoát xoáy QPS+BG429 đúng hạn mức.
                                bg_overload_keys_this_round.add(cur_key)
                                if (time.time() - t0) < 4.0:
                                    self._touch_payload_gap_after_failure(payload_sig)
                                with self._key_lock:
                                    self._key_bg_429_counts[(cur_key, cur_model)] = (
                                        self._key_bg_429_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    prev_strikes = self._idle_429_strikes.get((cur_key, cur_model), 0)
                                    strikes = prev_strikes + 1
                                    self._idle_429_strikes[(cur_key, cur_model)] = strikes
                                    exhausted_now = strikes >= 3
                                    if exhausted_now:
                                        self._check_and_reset_cycle()
                                        self._exhausted.add((cur_key, cur_model))
                                        self._exhausted_meta[(cur_key, cur_model)] = {
                                            "reason": "429_bg_3x",
                                            "error": err_str[:500],
                                            "at": datetime.now().isoformat(timespec="seconds"),
                                        }
                                        self._idle_429_strikes.pop((cur_key, cur_model), None)
                                    else:
                                        if _COOLDOWN_S > 0:
                                            if self.backoff_max > 0.5:
                                                cd_s = max(_COOLDOWN_S, 180.0 if strikes == 1 else 300.0)
                                            else:
                                                cd_s = max(_COOLDOWN_S, 65.0)
                                        else:
                                            cd_s = _COOLDOWN_S
                                        self._set_cooldown(cur_key, cd_s, model=cur_model, reason="bg_overload")
                                    self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                    self._save_quota_state_unlocked()
                                record["action"] = "mark_exhausted_rpd" if exhausted_now else "cooldown_bg_overload"
                                record["rate_limit_kind"] = "bg_processing_429"
                                record["strikes_429"] = strikes
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            qps_streak = 0
                            self._touch_payload_gap_after_failure(payload_sig)
                            is_zero_quota_limit = (not _is_regional_rpm_429(err_lower)) and _is_zero_quota_limit_token(err_lower)
                            is_explicit_daily_quota = is_zero_quota_limit or any(tok in err_lower for tok in (
                                "per day", "per_day", "perday", "requests per day", "requestsperday",
                                "tokensperday", "daily", "rpd", "limit: 0",
                            ))
                            is_explicit_rpm_quota = (not is_zero_quota_limit) and any(tok in err_lower for tok in (
                                "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                                "tokensperminute", "rpm", "tpm",
                            ))
                            # Lỗi 429 hết RPD ngày (vd: "limit: 20 requests per day on Free Tier", "daily", "rpd",
                            # "limit: 0", hoặc 'quota_limit_value': '0') -> khóa NGAY cặp (key, model) ở lần đầu tiên
                            # trong chu kỳ ngày (đến 15:00 VN), tuyệt đối không chờ 3 lần và không gọi lại.
                            # Chỉ các lỗi 429 tạm thời (RPM/TPM hoặc project quota chung) mới đặt cooldown >= 65s và đếm 3 lần.
                            with self._key_lock:
                                prev_strikes = self._idle_429_strikes.get((cur_key, cur_model), 0)
                                strikes = max(3, prev_strikes + 1) if is_zero_quota_limit else (prev_strikes + 1)
                                exhausted_now = bool(is_explicit_daily_quota or strikes >= 3)
                                if exhausted_now:
                                    self._check_and_reset_cycle()
                                    self._exhausted.add((cur_key, cur_model))
                                    reason_code = (
                                        "429_daily"
                                        if is_explicit_daily_quota
                                        else ("429_rpm_3x" if is_explicit_rpm_quota else "429_project_3x")
                                    )
                                    self._exhausted_meta[(cur_key, cur_model)] = {
                                        "reason": reason_code,
                                        "error": err_str[:500],
                                        "at": datetime.now().isoformat(timespec="seconds"),
                                    }
                                    self._idle_429_strikes.pop((cur_key, cur_model), None)
                                    self._pair_cooldown.pop((cur_key, cur_model), None)
                                    self._pair_cooldown_reason.pop((cur_key, cur_model), None)
                                else:
                                    cd_s = (
                                        max(_COOLDOWN_S, 65.0)
                                        if (
                                            (_COOLDOWN_S > 0 and is_explicit_rpm_quota)
                                            or (_COOLDOWN_S >= 1.0)
                                        )
                                        else _COOLDOWN_S
                                    )
                                    cd_reason = "rpm" if is_explicit_rpm_quota else "project"
                                    self._set_cooldown(cur_key, cd_s, model=cur_model, reason=cd_reason)
                                    self._idle_429_strikes[(cur_key, cur_model)] = strikes
                                self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                self._save_quota_state_unlocked()
                            if exhausted_now:
                                record["action"] = "mark_exhausted_rpd"
                            elif is_explicit_rpm_quota:
                                record["action"] = "cooldown_rpm"
                            else:
                                record["action"] = "cooldown_project_quota"
                            record["strikes_429"] = strikes
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        qps_streak = 0
                        perm_kind = _classify_permanent_key_error(err_lower, st_code)
                        if perm_kind is not None:
                            # Key lỗi xác thực / bị suspended -> loại khỏi mọi model & lưu disabled_keys.json vĩnh viễn qua reset 15:00 VN
                            self._quarantine_disabled_key(cur_key, perm_kind, st_code, err_str)
                            if self.backoff_max >= 2.0:
                                with self._key_lock:
                                    t_inv_gap = time.time() + 1.5
                                    if t_inv_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                        self._payload_next_ts[payload_sig] = t_inv_gap
                            record["action"] = "invalid_key"
                            record["disabled_kind"] = perm_kind
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if self._anti_sweep_tripped:
                                raise LLMAntiSweepError(self._anti_sweep_reason)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        if (time.time() - api_call_t0) < 4.0:
                            self._touch_payload_gap_after_failure(payload_sig)
                        if st_code == 404:
                            record["action"] = "model_not_found"
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            _hit_storm_cap()
                            skip_model = True
                            continue
                        if _is_timeout_error(exc, err_lower, st_code):
                            self._evict_client(cur_key)
                            timeouts_on_model += 1
                            dur_s = round(time.time() - api_call_t0, 2)
                            is_server_504 = _is_server_deadline_exceeded(exc, err_lower, st_code)
                            record["timeout_retry"] = timeouts_on_model

                            is_primary_priority = self._is_prioritized_primary_model(cur_model, step)
                            untried_keys_left = self._has_untried_available_key(cur_model, tried_this_round)

                            if is_primary_priority:
                                # Ưu tiên dùng hết RPD model chính trước: KHÔNG đóng băng cả model (_model_outage_until)
                                # và KHÔNG trượt model sau 1-2 lần timeout khi vẫn còn key khả dụng chưa thử.
                                hit_long_wall = False
                                reached_retry_limit = not untried_keys_left
                                hit_timeout_outage = False
                            else:
                                # Chỉ xem 504 deadline_exceeded từ cổng Google hoặc tường timeout nền streaming
                                # (hết trần 900s / kẹt queued quá 300s) là đụng tường thời gian;
                                # không cắt model vì dur_s >= 480s ở timeout polling thường khi chưa đạt max_timeouts_per_model.
                                is_bg_stream_timeout = bool(
                                    used_bg
                                    and used_stream
                                    and (
                                        "remained queued" in err_lower
                                        or "background stream timed out" in err_lower
                                        or is_server_504
                                    )
                                )
                                hit_long_wall = bool(
                                    is_bg_stream_timeout
                                    or (
                                        is_server_504
                                        and (used_bg or dur_s >= 300.0 or (call_timeout is not None and call_timeout >= 540.0))
                                    )
                                )
                                reached_retry_limit = bool(
                                    self.max_timeouts_per_model and timeouts_on_model >= self.max_timeouts_per_model
                                )
                                hit_timeout_outage = False
                                if self.backoff_max > 0.5:
                                    with self._key_lock:
                                        now_to = time.time()
                                        already_in_outage = self._model_outage_until.get(cur_model, 0.0) > now_to
                                        outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                                        is_stale_pre_outage = bool(
                                            outage_set_at > 0.0 and api_call_t0 < outage_set_at - 1e-6
                                        )
                                        has_outage_fb = self._has_non_outage_fallback_unlocked(
                                            cur_model, now_to, models_chain=downstream_models, owner_token=probe_token
                                        )
                                        is_light_step = bool(
                                            step in self.slow_step_threshold_s
                                            and self.slow_step_cooldown_s > 0.0
                                            and not self._is_prioritized_primary_model(cur_model, step)
                                        )
                                        latest_slow_set_at = (
                                            max(
                                                (
                                                    self._step_slow_model_set_at.get((cur_model, s), 0.0)
                                                    for s in self.slow_step_threshold_s
                                                ),
                                                default=0.0,
                                            )
                                            if is_light_step
                                            else 0.0
                                        )
                                        is_stale_pre_slow = bool(
                                            latest_slow_set_at > 0.0 and api_call_t0 < latest_slow_set_at - 1e-6
                                        )
                                        is_half_open_slow = bool(
                                            is_light_step
                                            and not is_stale_pre_slow
                                            and cur_model in self._step_slow_recovering
                                            and self._step_slow_model_until.get((cur_model, step), 0.0) <= now_to
                                        )
                                        is_slow_light_timeout = bool(
                                            is_light_step
                                            and (
                                                dur_s >= self.slow_step_threshold_s[step]
                                                or is_half_open_slow
                                                or is_server_504
                                                or (call_timeout is not None and dur_s >= call_timeout * 0.8)
                                            )
                                        )
                                        if already_in_outage:
                                            # Model đã đang trong chu kỳ outage hiện hành -> KHÔNG đếm lặp
                                            # để leo thang strikes từ cùng một đợt lỗi đồng thời.
                                            if is_slow_light_timeout:
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=False)
                                            if has_outage_fb:
                                                hit_timeout_outage = True
                                        elif is_stale_pre_outage:
                                            # Luồng cũ khởi chạy TRƯỚC mốc outage gần nhất trả timeout muộn sau khi outage hết hạn:
                                            # không coi là probe half-open thất bại để tránh mở lại/leo thang mạch ngắt oan.
                                            if is_slow_light_timeout:
                                                self._mark_model_slow_steps_unlocked(
                                                    cur_model, now_to, escalate=not is_stale_pre_slow
                                                )
                                                if self._has_fast_healthy_fallback_unlocked(
                                                    cur_model,
                                                    step,
                                                    now_to,
                                                    models_chain=downstream_models,
                                                    owner_token=probe_token,
                                                ):
                                                    hit_timeout_outage = True
                                            if (
                                                not hit_timeout_outage
                                                and self._has_other_outage_probe_unlocked(cur_model, probe_token)
                                                and has_outage_fb
                                            ):
                                                hit_timeout_outage = True
                                        else:
                                            t_streak = self._model_timeout_streak.get(cur_model, 0) + 1
                                            self._model_timeout_streak[cur_model] = t_streak
                                            prev_503_streak = self._model_503_streak.get(cur_model, 0)
                                            if self.backoff_max >= 2.0:
                                                self._model_503_streak[cur_model] = prev_503_streak + 1
                                            is_half_open_outage = bool(
                                                cur_model in self._model_recovering
                                                and self._model_outage_until.get(cur_model, 0.0) <= now_to
                                            )
                                            is_mixed_503_then_long_timeout = bool(
                                                self.backoff_max >= 2.0
                                                and prev_503_streak >= 1
                                                and dur_s >= 30.0
                                                and self.model_timeout_outage_threshold
                                                and has_outage_fb
                                            )
                                            is_dead_stream_timeout = bool(
                                                used_stream
                                                and (
                                                    is_bg_stream_timeout
                                                    or (self.stream_idle_timeout_s is not None and has_outage_fb)
                                                )
                                            )
                                            should_cool = bool(
                                                (is_server_504 and dur_s >= 480.0)
                                                or is_dead_stream_timeout
                                                or (
                                                    self.model_timeout_outage_threshold
                                                    and t_streak >= self.model_timeout_outage_threshold
                                                )
                                                or (
                                                    is_half_open_outage
                                                    and self.model_timeout_outage_threshold
                                                    and has_outage_fb
                                                )
                                                or is_mixed_503_then_long_timeout
                                            )
                                            if should_cool:
                                                if self.model_timeout_outage_cooldown_s > 0.0:
                                                    to_strikes = self._model_timeout_outage_strikes.get(cur_model, 0) + 1
                                                    self._model_timeout_outage_strikes[cur_model] = to_strikes
                                                    eff_to_cd = (
                                                        min(600.0, self.model_timeout_outage_cooldown_s * (2 ** min(to_strikes - 1, 2)))
                                                        if self.backoff_max >= 2.0
                                                        else self.model_timeout_outage_cooldown_s
                                                    )
                                                    self._model_outage_until[cur_model] = max(
                                                        self._model_outage_until.get(cur_model, 0.0),
                                                        now_to + eff_to_cd,
                                                    )
                                                    self._model_outage_set_at[cur_model] = now_to
                                                    self._model_recovering.add(cur_model)
                                                    self._notify_model_outage_unlocked(cur_model)
                                                    self._save_quota_state_unlocked()
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=is_light_step)
                                                self._model_timeout_streak[cur_model] = 0
                                                self._model_503_streak[cur_model] = 0
                                                if has_outage_fb:
                                                    hit_timeout_outage = True
                                            elif is_slow_light_timeout:
                                                # Ngay ở lần timeout thật đầu tiên của bước nhẹ (label/extract),
                                                # lập tức đánh dấu model chậm cho toàn bộ bước nhẹ (KHÔNG chạm abstract).
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=True)
                                                if self._has_fast_healthy_fallback_unlocked(
                                                    cur_model,
                                                    step,
                                                    now_to,
                                                    models_chain=downstream_models,
                                                    owner_token=probe_token,
                                                ):
                                                    hit_timeout_outage = True

                            if not getattr(self, "hop_key_on_transient", True):
                                # Chế độ an toàn không nhảy key khi timeout: thử lại trên đúng key hiện tại tối đa max_timeouts_per_model lần rồi hạ model
                                tried_this_round.discard(cur_key)
                                max_to = max(1, int(self.max_timeouts_per_model or 2))
                                if timeouts_on_model >= max_to or hit_long_wall or hit_timeout_outage:
                                    record["action"] = "fallback_timeout"
                                    write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "retry_same_key_timeout"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if hit_long_wall or reached_retry_limit or hit_timeout_outage:
                                record["action"] = "fallback_timeout"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            if not used_bg and self.background_execution != "never" and (call_timeout is None or call_timeout >= 60.0):
                                force_bg_next = True
                            record["action"] = "next_key_timeout"
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        is_conn_err = _is_connection_error(exc, err_lower)
                        if is_conn_err:
                            self._evict_client(cur_key)
                        if is_transient(exc) or st_code is None:
                            # 503 high demand / 5xx (tốn RPD) vs lỗi kết nối cục bộ (0 RPD):
                            # - Với 503 (Google AI Studio vẫn tính vào RPD): trượt NGAY sau 1 lần gọi & mở mạch hạ nhiệt leo thang (180s->360s->720s->900s).
                            # - Với ConnectionError cục bộ (0 RPD): không đóng băng cả model 3 phút, chỉ retry nhẹ trên socket mới.
                            transient_on_model += 1
                            record["transient_retry"] = transient_on_model
                            is_primary_priority = self._is_prioritized_primary_model(cur_model, step)
                            untried_keys_left = self._has_untried_available_key(cur_model, tried_this_round)
                            is_503_err = _is_503_overload_error(exc, err_lower, st_code)
                            counts_for_503_outage = (not is_conn_err) and (
                                is_503_err or st_code in (500, 502) or _error_consumes_rpd(err_str, st_code)
                            )
                            hit_outage_breaker = False
                            tripped_outage_now = False
                            outage_cd_logged = 0.0
                            outage_strikes_logged = 0
                            if self.backoff_max > 0.5:
                                raw_tr = max(0.0, self.backoff_base * (1.5 ** min(max(0, transient_on_model - 1), 3)))
                                tr_jitter = random.uniform(0.05, min(0.6, self.backoff_max * 0.25))
                                tr_wait = min(self.backoff_max, raw_tr + tr_jitter)
                                with self._key_lock:
                                    now_tr = time.time()
                                    if self.backoff_max >= 2.0:
                                        pair_tr = (payload_sig, cur_model)
                                        if now_tr + tr_wait > self._payload_model_next_ts.get(pair_tr, 0.0):
                                            self._payload_model_next_ts[pair_tr] = now_tr + tr_wait
                                    elif now_tr + tr_wait > self._payload_next_ts.get(payload_sig, 0.0):
                                        self._payload_next_ts[payload_sig] = now_tr + tr_wait
                                    if (not is_primary_priority) and counts_for_503_outage:
                                        tr_dur = now_tr - api_call_t0
                                        already_in_outage = self._model_outage_until.get(cur_model, 0.0) > now_tr
                                        outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                                        is_stale_pre_outage = bool(
                                            outage_set_at > 0.0 and api_call_t0 < outage_set_at - 1e-6
                                        )
                                        has_outage_fb = self._has_non_outage_fallback_unlocked(
                                            cur_model, now_tr, models_chain=downstream_models, owner_token=probe_token
                                        )
                                        if already_in_outage:
                                            # Model đã đang hạ nhiệt outage -> KHÔNG cộng lặp strikes và KHÔNG retry lặp trên model đang outage.
                                            tripped_outage_now = True
                                            if has_outage_fb:
                                                hit_outage_breaker = True
                                        elif is_stale_pre_outage:
                                            # Luồng cũ bắt đầu TRƯỚC mốc outage vừa trả 503 muộn sau khi cooldown hết:
                                            # không coi là probe half-open thất bại để tránh leo thang mạch ngắt oan.
                                            if (
                                                self._has_other_outage_probe_unlocked(cur_model, probe_token)
                                                and has_outage_fb
                                            ):
                                                hit_outage_breaker = True
                                        else:
                                            streak = self._model_503_streak.get(cur_model, 0) + 1
                                            is_half_open_outage = bool(
                                                cur_model in self._model_recovering
                                                and self._model_outage_until.get(cur_model, 0.0) <= now_tr
                                            )
                                            # 1) Probe thăm dò half-open (_model_recovering) lỗi 503 đầu tiên, hoặc
                                            # 2) Một lỗi 503 treo rất lâu (>= 30s)
                                            # -> LUÔN mở lại/kích hoạt mạch ngắt ngay lập tức (kể cả khi các model sau cũng đang outage).
                                            if self.model_outage_threshold and (
                                                is_half_open_outage
                                                or (self.backoff_max >= 2.0 and tr_dur >= 30.0)
                                            ):
                                                streak = max(streak, self.model_outage_threshold)
                                            self._model_503_streak[cur_model] = streak
                                            if self.model_outage_threshold and streak >= self.model_outage_threshold:
                                                if self.model_outage_cooldown_s > 0.0:
                                                    o_strikes = self._model_outage_strikes.get(cur_model, 0) + 1
                                                    self._model_outage_strikes[cur_model] = o_strikes
                                                    eff_outage_cd = self._compute_503_outage_cooldown_s(o_strikes)
                                                    self._model_outage_until[cur_model] = max(
                                                        self._model_outage_until.get(cur_model, 0.0),
                                                        now_tr + eff_outage_cd,
                                                    )
                                                    self._model_outage_set_at[cur_model] = now_tr
                                                    self._model_recovering.add(cur_model)
                                                    self._notify_model_outage_unlocked(cur_model)
                                                    self._save_quota_state_unlocked()
                                                    outage_cd_logged = eff_outage_cd
                                                    outage_strikes_logged = o_strikes
                                                self._model_503_streak[cur_model] = 0
                                                self._model_timeout_streak[cur_model] = 0
                                                tripped_outage_now = True
                                                if has_outage_fb:
                                                    hit_outage_breaker = True
                            if outage_cd_logged > 0.0:
                                record["outage_cooldown_s"] = round(outage_cd_logged, 1)
                                record["outage_strikes"] = outage_strikes_logged
                            eff_503_cap = (
                                max(
                                    max(1, int(self.max_503_retries_per_model or 1)),
                                    int(self.model_outage_threshold or 0),
                                )
                                if (self.backoff_max > 0.5 and is_503_err and not is_primary_priority)
                                else 0
                            )
                            if not getattr(self, "hop_key_on_transient", True):
                                # Chế độ an toàn không nhảy key khi 503/tạm thời: giữ nguyên key hiện tại;
                                # với 503 (tốn RPD) và mạch ngắt bật: trượt ngay sau 1 lần gọi (eff_503_cap=1 / tripped_outage_now)
                                # thay vì đốt 2-3 lần RPD trên cùng model.
                                tried_this_round.discard(cur_key)
                                base_same_cap = max(1, int(self.max_retries or 2))
                                max_tr_same = min(base_same_cap, eff_503_cap) if eff_503_cap > 0 else base_same_cap
                                if hit_outage_breaker or tripped_outage_now or transient_on_model >= max_tr_same:
                                    if self.backoff_max >= 2.0:
                                        with self._key_lock:
                                            t_fb_gap = time.time() + 1.5
                                            if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_fb_gap
                                    record["action"] = (
                                        "fallback_model_outage"
                                        if (hit_outage_breaker or tripped_outage_now)
                                        else "fallback_transient"
                                    )
                                    write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "retry_same_key"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if is_primary_priority:
                                # Ưu tiên chất lượng: thử hết TẤT CẢ các key khả dụng trên model chính (vd gemini-4-hydrogen)
                                # trước khi tạm chuyển xuống model non-lite kế tiếp (3.8-flash / 3.6-flash);
                                # KHÔNG đóng băng model chính trong _model_outage_until.
                                # Nếu pool chỉ còn rất ít key (< max_transient_per_model), vẫn cho phép thử thêm vòng theo max_rounds_per_model
                                # thay vì bỏ cuộc ngay sau 1-2 lần 503 thoáng qua.
                                if not untried_keys_left and self.max_transient_per_model and transient_on_model >= self.max_transient_per_model:
                                    if self.backoff_max >= 2.0:
                                        with self._key_lock:
                                            t_fb_gap = time.time() + 1.5
                                            if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_fb_gap
                                    record["action"] = "fallback_transient"
                                    write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "next_key"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if hit_outage_breaker or tripped_outage_now:
                                if self.backoff_max >= 2.0:
                                    with self._key_lock:
                                        t_fb_gap = time.time() + 1.5
                                        if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_fb_gap
                                record["action"] = "fallback_model_outage"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            eff_tr_limit = (
                                min(self.max_transient_per_model, eff_503_cap)
                                if (self.max_transient_per_model and eff_503_cap > 0)
                                else (eff_503_cap if eff_503_cap > 0 else self.max_transient_per_model)
                            )
                            if eff_tr_limit and transient_on_model >= eff_tr_limit:
                                if self.backoff_max >= 2.0:
                                    with self._key_lock:
                                        t_fb_gap = time.time() + 1.5
                                        if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_fb_gap
                                record["action"] = "fallback_transient"
                                write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            record["action"] = "next_key"
                            write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        # Lỗi không thể thử lại (vd 400) -> sẽ lặp lại trên mọi key, chuyển sang model kế tiếp
                        record["action"] = "next_model"
                        write_log(log_dir, record, self._api_keys, log_path=log_path)
                        _hit_storm_cap()
                        skip_model = True

                self._release_probe_leases(held_probes)

            self._release_probe_leases(held_probes)
            if hit_error_cap:
                break

            # Nếu lượt vừa rồi đang khóa nhóm *-lite (reserve_lite_until_non_lite_exhausted) và
            # toàn bộ các model non-lite vừa cạn RPD trong chính lượt gọi này -> mở khóa ngay nhóm *-lite!
            if lite_reserved_this_pass:
                with self._key_lock:
                    _, still_lite_reserved = self._effective_step_chain_unlocked(step)
                if not still_lite_reserved and any(
                    self._has_available_key(m) for m in step_chain if _is_lite_model(m)
                ):
                    continue

            # Nếu có model còn key nhưng vừa bị bỏ qua vì định tuyến (outage/slow/probe_busy/cooled)
            # trong khi toàn bộ model đứng sau lại cạn key giữa chừng (chưa gửi được lượt nào hoặc
            # không còn model nào khác có key), tuyệt đối không báo nhầm "tất cả API key đều đã hết RPD"
            # mà quét bù lại đúng các model khả dụng đã bị bỏ qua — TRỪ KHI mọi model còn lại đang hạ nhiệt bão 503.
            post_all_out = False
            post_out_wait = 0.0
            post_out_models: list[str] = []
            post_out_probe_busy = False
            if self.backoff_max > 0.5:
                with self._key_lock:
                    post_all_out, post_out_wait, post_out_models, post_out_probe_busy = _inspect_all_outage_unlocked(
                        active_chain, time.time()
                    )

            last_exc_is_503 = bool(
                last_exc is not None
                and _is_503_overload_error(last_exc, str(last_exc).lower(), _status_of(last_exc))
            )
            if (
                skipped_routing_models
                and not saw_regional_cooldown_skip
                and routing_fallback_passes < max(2, len(active_chain))
            ):
                skipped_set = set(skipped_routing_models)
                skipped_with_keys = [m for m in skipped_routing_models if self._has_available_key(m)]
                other_avail = any(
                    self._has_available_key(m) for m in ordered_models if m not in skipped_set
                )
                # Không quét bù đâm ngược vào model đang hạ nhiệt 503 trừ khi model đứng sau vừa cạn key thật (429/401/403)
                block_sweep_by_outage = bool(
                    post_all_out and (last_exc is None or last_exc_is_503 or other_avail)
                )
                if skipped_with_keys and not block_sweep_by_outage and (last_exc is None or not other_avail):
                    routing_fallback_passes += 1
                    forced_models_override = skipped_with_keys
                    forced_allow_routing_skip = False
                    continue

            if post_all_out:
                if (
                    not strict_model
                    and self.allow_lite_on_all_non_lite_outage
                    and lite_reserved_this_pass
                    and not tried_lite_outage_fallback
                ):
                    with self._key_lock:
                        now_lite_chk = time.time()
                        has_healthy_lite = any(
                            _is_lite_model(m)
                            and self._model_outage_until.get(m, 0.0) <= now_lite_chk
                            and any((k, m) not in self._exhausted for k in self._api_keys)
                            for m in step_chain
                        )
                    if has_healthy_lite:
                        continue
                if (
                    not strict_model
                    and self.all_outage_inline_wait_s > 0.0
                    and post_out_wait <= self.all_outage_inline_wait_s
                    and all_outage_waited < (2 if post_out_probe_busy else 1)
                ):
                    all_outage_waited += 1
                    sleep_with_cancel(post_out_wait + 0.1, cancel_ev)
                    continue
                raise _format_outage_error(post_out_models, post_out_wait)

            # Nếu kết thúc 1 vòng chuỗi model mà lỗi cuối là 429 QPS tạm thời và vẫn còn key khả dụng,
            # không bỏ cuộc dừng file ngay mà tiếp tục vòng phục hồi QPS sau khi hạ nhiệt cổng chung.
            can_recover_qps = (
                qps_pass < eff_qps_recovery_rounds
                and global_qps_hits > 0
                and (self.backoff_max < 2.0 or global_qps_hits < 16)
                and last_exc is not None
                and _is_payload_qps_429(str(last_exc).lower())
                and any(self._has_available_key(m) for m in active_chain)
            )
            if can_recover_qps:
                qps_pass += 1
                check_not_cancelled(cancel_ev)
                if self.backoff_max >= 2.0:
                    rec_wait = (
                        min(max(self.qps_global_cooldown_s, 15.0), max(12.0, 12.0 * qps_pass))
                        + random.uniform(1.0, 3.0)
                    )
                else:
                    rec_wait = min(self.backoff_max, max(0.15, self.qps_global_cooldown_s))
                with self._key_lock:
                    now_rec = time.time()
                    rec_target = now_rec + rec_wait
                    g_rec_target = now_rec + min(rec_wait, 10.0) if self.backoff_max >= 2.0 else rec_target
                    if g_rec_target > self._global_qps_next_ts:
                        self._global_qps_next_ts = g_rec_target
                    if rec_target > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = rec_target
                    if rec_target > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = rec_target
                    for m_rec_qps in active_chain:
                        pair_q = (payload_sig, m_rec_qps)
                        if rec_target > self._payload_model_next_ts.get(pair_q, 0.0):
                            self._payload_model_next_ts[pair_q] = rec_target
                        if rec_target > self._payload_model_penalty_ts.get(pair_q, 0.0):
                            self._payload_model_penalty_ts[pair_q] = rec_target
                sleep_with_cancel(rec_wait, cancel_ev)
                continue

            is_reg_exc = (
                last_exc is not None
                and _is_regional_rpm_429(str(last_exc).lower())
                and not _is_zero_quota_limit_token(str(last_exc).lower())
            )
            if is_reg_exc:
                saw_regional_hit = True
            can_recover_regional = (
                regional_passes_used < max_regional_recovery
                and (is_reg_exc or saw_regional_cooldown_skip)
                and any(self._has_available_key(m) for m in active_chain)
            )
            if can_recover_regional:
                check_not_cancelled(cancel_ev)
                with self._key_lock:
                    now_rec = time.time()
                    earliest_reg: float | None = None
                    earliest_other_strike: float | None = None
                    earliest_any: float | None = None
                    for m_rec in active_chain:
                        for k_rec in self._api_keys:
                            if (k_rec, m_rec) in self._exhausted:
                                continue
                            rts = self._earliest_ready_ts_unlocked(k_rec, m_rec, now_rec)
                            if earliest_any is None or rts < earliest_any:
                                earliest_any = rts
                            cd_ts = self._get_cooldown_ts_unlocked(k_rec, m_rec)
                            cd_reason = self._get_cooldown_reason_unlocked(k_rec, m_rec)
                            if cd_ts > now_rec and cd_reason == "regional_rpm":
                                if earliest_reg is None or rts < earliest_reg:
                                    earliest_reg = rts
                            elif cd_ts > now_rec or self._idle_429_strikes.get((k_rec, m_rec), 0) > 0:
                                if earliest_other_strike is None or rts < earliest_other_strike:
                                    earliest_other_strike = rts

                    wake_non_regional = (
                        earliest_reg is not None
                        and earliest_other_strike is not None
                        and earliest_other_strike < earliest_reg - 1.0
                        and non_reg_passes_used < max_non_reg_recovery
                    )
                    if wake_non_regional:
                        non_reg_passes_used += 1
                        target_ready = earliest_other_strike
                    else:
                        regional_passes_used += 1
                        target_ready = earliest_reg if earliest_reg is not None else earliest_any
                    cd_wait = (
                        max(0.0, (target_ready - now_rec) + 0.05)
                        if (target_ready is not None and target_ready > now_rec)
                        else 0.0
                    )
                base_wait = max(0.0, min(self.backoff_max, self.backoff_base))
                sleep_with_cancel(max(base_wait, cd_wait), cancel_ev)
                continue
            break

        with self._key_lock:
            now_err = time.time()
            diag_chain = active_chain if active_chain else step_chain
            has_regional_cd_remaining = any(
                (k_err, m_err) not in self._exhausted
                and self._get_cooldown_reason_unlocked(k_err, m_err) == "regional_rpm"
                and self._get_cooldown_ts_unlocked(k_err, m_err) > now_err
                for m_err in diag_chain
                for k_err in self._api_keys
            )
            has_bg_cd_remaining = any(
                (k_err, m_err) not in self._exhausted
                and self._get_cooldown_reason_unlocked(k_err, m_err) == "bg_overload"
                and self._get_cooldown_ts_unlocked(k_err, m_err) > now_err
                for m_err in diag_chain
                for k_err in self._api_keys
            )
            has_any_avail = any(
                (k_err, m_err) not in self._exhausted
                for m_err in diag_chain
                for k_err in self._api_keys
            )

        if last_exc is None:
            if saw_regional_cooldown_skip or has_regional_cd_remaining:
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) hiện đang trong thời gian hạ nhiệt "
                        f"do giới hạn RPM theo vùng 'Request limit per minute for a region' trên tất cả API key khả dụng "
                        f"— đã khóa cứng model nên không tự chuyển sang model khác. Hãy đợi qua cửa sổ 60s hoặc chọn model khác."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Mọi API key khả dụng trên các model ({', '.join(diag_chain)}) "
                    f"đều đang trong thời gian hạ nhiệt do giới hạn RPM theo vùng 'Request limit per minute for a region' "
                    f"— đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác."
                )
            if has_bg_cd_remaining:
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đang tạm hạ nhiệt sau lỗi 429 xử lý nền "
                        f"trên tất cả API key khả dụng — đã khóa cứng model nên không tự chuyển sang model khác."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Mọi API key khả dụng trên các model ({', '.join(diag_chain)}) "
                    f"đều đang tạm hạ nhiệt sau lỗi 429 xử lý nền (nghi hết RPD hoặc quá tải nền); hãy đợi vài phút rồi thử lại hoặc kiểm tra bảng RPD."
                )
            if not has_any_avail:
                with self._key_lock:
                    reasons_in_chain = [
                        (self._exhausted_meta.get((k_err, m_err)) or {}).get("reason")
                        for m_err in diag_chain
                        for k_err in self._api_keys
                    ]
                has_manual_blk = any(r in ("manual_key", "manual_pair") for r in reasons_in_chain)
                all_manual_or_dis = bool(reasons_in_chain) and all(
                    r in ("manual_key", "manual_pair", "invalid_key") for r in reasons_in_chain
                )
                if has_manual_blk and all_manual_or_dis:
                    if strict_model:
                        raise LLMError(
                            f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) không có API key khả dụng "
                            f"(tất cả {len(self._api_keys)} key đều đang bị khóa thủ công hoặc vô hiệu hóa) — "
                            f"đã khóa cứng model nên không tự chuyển sang model khác. Hãy mở khóa trong bảng RPD hoặc chọn model khác."
                        )
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Tất cả {len(self._api_keys)} API key trên các model "
                        f"({', '.join(diag_chain)}) đều đang bị khóa thủ công hoặc vô hiệu hóa — không key nào được phép gọi Google API. "
                        f"Hãy mở khóa trong bảng RPD nếu muốn tiếp tục."
                    )
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đã hết hạn mức RPD "
                        f"trên tất cả {len(self._api_keys)} API key — đã khóa cứng model nên không tự chuyển sang model khác. "
                        f"Hãy chọn model khác (hoặc chuyển về 'Tự động') hay chờ tới 15:00 giờ VN (reset hạn mức)."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Tất cả {len(self._api_keys)} API key đều đã hết RPD (429) hoặc liên tục quá tải (503) "
                    f"trên mọi model ({', '.join(diag_chain)}). Vui lòng thử lại sau hoặc chờ tới 15:00 giờ VN (reset hạn mức)."
                )
            if strict_model:
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đang tạm quá tải (503) hoặc tạm nghỉ "
                    f"— đã khóa cứng model nên không tự chuyển sang model khác. Hãy chọn model khác hoặc thử lại sau."
                )
            lite_note = (
                " (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
                if lite_reserved_this_pass
                else ""
            )
            raise LLMError(
                f"Gọi Gemini thất bại ở bước {step}: Các model ({', '.join(diag_chain)}) đang tạm quá tải (503) hoặc tạm nghỉ; "
                f"vui lòng thử lại sau.{lite_note}"
            )
        msg = _redact(f"{type(last_exc).__name__}: {last_exc}", self._api_keys)
        st = _status_of(last_exc)
        perm_kind_final = _classify_permanent_key_error(msg.lower(), st)
        hint = ""
        if perm_kind_final in ("suspended_sa", "suspended_project"):
            hint = (
                " (API key / Service account hoặc Project Google Cloud đã bị Google vô hiệu hóa/tạm ngưng; "
                "đã tự cách ly vĩnh viễn khỏi pool — vui lòng kiểm tra AI Studio / xóa key chết khỏi api_keys.txt)"
            )
        elif st in (401, 403) or perm_kind_final == "invalid_key":
            hint = " (kiểm tra GEMINI_API_KEY và quyền truy cập model)"
        elif st == 402:
            hint = " (Hết số dư tiền nạp trước trên Google AI Studio; vui lòng nạp thêm tiền tại https://ai.studio/projects hoặc https://ai.google.dev/gemini-api/docs/billing#prepay)"
        elif st == 404:
            step_primary = step_chain[0] if step_chain else self.model
            hint = f" (model '{step_primary}' không tồn tại hoặc tài khoản chưa được dùng; đổi gemini.model trong config.yaml)"
        elif (
            st == 429
            or _is_regional_rpm_429(msg.lower())
            or _is_payload_qps_429(msg.lower())
        ):
            low_msg = msg.lower()
            is_zero_q_msg = (not _is_regional_rpm_429(low_msg)) and _is_zero_quota_limit_token(low_msg)
            is_daily_msg = is_zero_q_msg or any(tok in low_msg for tok in (
                "per day", "per_day", "perday", "requests per day", "requestsperday",
                "tokensperday", "daily", "rpd", "limit: 0",
            ))
            is_rpm_msg = (not is_zero_q_msg) and (not is_daily_msg) and any(tok in low_msg for tok in (
                "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                "tokensperminute", "rpm", "tpm",
            ))
            if _is_payload_qps_429(low_msg):
                hint = " (Google đang giới hạn QPS do nội dung prompt giống nhau được gửi liên tiếp; hãy đợi vài giây rồi thử lại — RPD các key KHÔNG bị khóa)"
            elif _is_regional_rpm_429(low_msg):
                if _is_zero_quota_limit_token(low_msg):
                    hint = (
                        " (project của API key đang bị Google đặt quota vùng = 0 / nghi Warned hoặc Restricted; "
                        "đã tự khóa key trong chu kỳ — hãy xóa key khỏi api_keys.txt hoặc kiểm tra AI Studio)"
                    )
                else:
                    hint = " (Google đang giới hạn RPM theo vùng 'Request limit per minute for a region' trên các key đã thử — đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác)"
            elif _is_transient_processing_429(low_msg):
                hint = " (Google trả lỗi 429 khi xử lý tác vụ chạy nền 'There was a problem processing your request' — thường do key đã hết RPD ngày hoặc hệ thống nền đang quá tải; đủ 3 lần liên tiếp key sẽ tự động khóa đến 15:00 giờ VN)"
            elif has_any_avail and (saw_regional_cooldown_skip or has_regional_cd_remaining or saw_regional_hit):
                hint = " (Google đang giới hạn RPM theo vùng 'Request limit per minute for a region' trên các key còn lại — đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác)"
            elif has_any_avail and is_rpm_msg:
                hint = (
                    f" (Google đang giới hạn tốc độ theo phút RPM/TPM tạm thời trên các key đã thử cho model '{strict_model}' "
                    "— vẫn còn API key khả dụng, KHÔNG phải hết RPD ngày; hãy thử lại sau ít giây)"
                    if strict_model
                    else " (Google đang giới hạn tốc độ theo phút RPM/TPM tạm thời trên các key đã thử "
                    "— vẫn còn API key khả dụng, KHÔNG phải hết RPD ngày; hãy thử lại sau ít giây)"
                )
            elif has_any_avail and hit_error_cap:
                hint = (
                    f" (vẫn còn API key khả dụng cho model '{strict_model}' chưa thử trong lượt này; hãy thử lại để tiếp tục sang key kế tiếp)"
                    if strict_model
                    else " (vẫn còn API key / model khả dụng chưa thử hết trong lượt này; hãy thử lại để tiếp tục sang key kế tiếp)"
                )
            else:
                if strict_model:
                    hint = (
                        f" (mọi key đều đã hết RPD cho model '{strict_model}'; "
                        "hãy chọn model khác, chuyển về 'Tự động', hoặc chờ tới 15:00 giờ VN)"
                    )
                else:
                    hint = " (mọi key đều đã hết RPD trên mọi model; chờ tới 15:00 giờ VN (reset hạn mức) hoặc thêm key mới)"
        elif _is_timeout_error(last_exc, msg.lower(), st):
            hint = (
                " (mọi model đã thử đều vượt quá thời gian chờ phản hồi hoặc gặp giới hạn 504 từ Google; "
                "hãy kiểm tra kết nối mạng, giữ background_execution: auto hoặc thử lại sau khi máy chủ bớt nghẽn)"
            )
        if strict_model:
            hint = f"{hint} (đã khóa cứng model '{strict_model}' theo lựa chọn của bạn nên không tự chuyển sang model khác)"
        elif lite_reserved_this_pass and has_any_avail:
            hint = f"{hint} (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
        if hit_error_cap:
            hint = f"{hint} (đã dừng sớm sau {storm_errors} lỗi thử lại theo giới hạn max_errors_per_call)"
        raise LLMError(f"Gọi Gemini thất bại ở bước {step}: {msg}{hint}")
