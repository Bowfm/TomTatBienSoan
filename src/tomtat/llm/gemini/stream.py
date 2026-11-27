"""Giao thức gọi Gemini Interactions API (foreground streaming, background streaming, continuation hops)."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import random
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from .. import base as _base
from ..base import (
    BaseClient,
    LLMAllModelsOutageError,
    LLMAntiSweepError,
    LLMCancelledError,
    LLMError,
    LLMResult,
    _QUOTA_FILE_LOCK,
    _RPM_WINDOW_S,
    _is_503_overload_error,
    _is_connection_error,
    _is_server_deadline_exceeded,
    _is_timeout_error,
    _parse_json,
    _redact,
    _status_of,
    bind_cancel_event,
    check_not_cancelled,
    get_active_cancel_event,
    get_active_model_override,
    is_transient,
    normalize_model_override,
    sleep_with_cancel,
)
from ..quota import (
    _disabled_keys_path,
    _load_disabled_keys,
    _load_manual_locked_keys,
    _load_manual_locked_keys_unlocked,
    _manual_locked_keys_path,
    _record_disabled_key,
    _record_zero_quota_cycle,
    _remove_disabled_keys,
    _remove_manual_locks_unlocked,
    _save_manual_locked_keys_unlocked,
    get_model_rpd_per_key,
    get_model_timeout_s,
)
from ..quota_logs import (
    _classify_permanent_key_error,
    _error_consumes_rpd,
    _format_key_label,
    _heal_qps_exhausted_items,
    _heal_regional_rpm_exhausted_items,
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
    _match_log_key_label,
    _reconcile_recent_rpm_from_logs,
    _reconcile_rpd_details_from_logs,
)

_UNSET = object()
_RPM_WINDOW_SAFETY_S = 2.5
_MAX_CONTINUATION_HOPS = 8


def _g():
    return sys.modules[__package__]


import time as _real_time
_REAL_TIME_SLEEP = _real_time.sleep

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

class _GeminiStreamMixin:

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
        t_start = _g().time.monotonic()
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
        queued_since = _g().time.monotonic() if status == "queued" else None
        allow_queue_watchdog = (
            self.background_queue_timeout_s >= 10.0
            and (eff_timeout is None or float(eff_timeout) >= 180.0)
        )

        try:
            while status in ("in_progress", "queued") and interaction_id:
                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                if deadline_ts is not None and _g().time.monotonic() >= deadline_ts:
                    raise TimeoutError(
                        f"Request timed out after {eff_timeout}s waiting for background interaction."
                    )
                if allow_queue_watchdog and status == "queued":
                    if queued_since is None:
                        queued_since = _g().time.monotonic()
                    else:
                        queued_dur = _g().time.monotonic() - queued_since
                        if queued_dur >= self.background_queue_timeout_s:
                            raise TimeoutError(
                                f"Background interaction remained queued for {round(queued_dur, 1)}s without starting."
                            )
                else:
                    queued_since = None

                elapsed = _g().time.monotonic() - t_start
                if elapsed < 15.0:
                    poll_sleep = min(base_poll, 1.5)
                elif elapsed < 60.0:
                    poll_sleep = base_poll
                else:
                    poll_sleep = min(6.0, max(base_poll, min(4.5, base_poll * 1.5)))

                if deadline_ts is not None:
                    rem = deadline_ts - _g().time.monotonic()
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
                    _g().time.sleep(wait_dur)

                if cancel_ev is not None and cancel_ev.is_set():
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
                if deadline_ts is not None:
                    rem = deadline_ts - _g().time.monotonic()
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
                            queued_since = _g().time.monotonic()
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
                        rem = deadline_ts - _g().time.monotonic()
                        if rem <= 0:
                            raise TimeoutError(
                                f"Request timed out after {eff_timeout}s waiting for background interaction."
                            ) from get_exc
                        err_wait = min(err_wait, rem)
                    if cancel_ev is not None:
                        if cancel_ev.wait(timeout=err_wait):
                            raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.") from get_exc
                    else:
                        _g().time.sleep(err_wait)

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
        t_start = _g().time.monotonic()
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
            now_m = _g().time.monotonic()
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
            now_m = _g().time.monotonic()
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
                                    queued_since = _g().time.monotonic()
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
                                    queued_since = _g().time.monotonic()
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
                        probe_timeout = min(30.0, max(5.0, deadline_ts - _g().time.monotonic()))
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
                                queued_since = _g().time.monotonic()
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
                    rem = deadline_ts - _g().time.monotonic()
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
                        _g().time.sleep(wait_dur)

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
                    hop_ts = _g().time.time()
                    self._update_call_timestamp(call_key, model_name, res_ts, hop_ts)
                    hop_epochs.append(round(hop_ts, 3))
                else:
                    min_iv = _g().get_model_min_interval_s(model_name, self.cfg)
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
                now_pre_call = _g().time.time()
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
