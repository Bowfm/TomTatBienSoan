"""Lớp cơ sở, kiểu dữ liệu, context hủy/model-override và tiện ích chung cho mọi LLM client.

Logic quản lý quota RPD/RPM và đối soát log của Gemini được tách sang `quota.py` và `quota_logs.py`
(re-export ở cuối file này để bảo đảm tương thích ngược với các module & test hiện có).
"""
from __future__ import annotations

import contextlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
_RPM_WINDOW_S = 60.0        # cửa sổ trượt đếm RPM (giây)
_COOLDOWN_S = 30             # thời gian cooldown sau khi key bị 429 (giây)
_QUOTA_FILE_LOCK = threading.Lock()

_CANCEL_TLS = threading.local()
_MODEL_OVERRIDE_TLS = threading.local()
_JUDGE_BACKFILL_TLS = threading.local()
_JUDGE_ALL_ACCOUNTS_TLS = threading.local()
_DEFER_JUDGE_TLS = threading.local()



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
        from .openai_compat.locks import get_proxy_lock_summary

        oc = get_openai_compat_config(cfg)
        urls = list(oc.get("base_urls") or [])
        lock_sum = get_proxy_lock_summary(cfg, urls=urls)
        return {
            "provider": "openai_compat",
            "primary_model": oc["model"],
            "fallback_models": list(oc["fallback_models"]),
            "configured_models": _get_openai_compat_models_chain(cfg),
            "base_url": oc["base_url"],
            "base_urls": urls,
            "endpoint_count": len(urls),
            "active_endpoint_count": lock_sum["active_endpoints"],
            "locked_endpoint_count": lock_sum["locked_endpoints"],
            "all_endpoints_locked": lock_sum["all_locked"],
            "earliest_unlock": lock_sum["earliest_unlock"],
            "has_api_key": bool(oc["api_key"]),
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
            "send_system_as_user": bool(oc["send_system_as_user"]),
            "reasoning_effort": dict(oc.get("reasoning_effort") or {}),
            "reasoning_effort_by_model": dict(oc.get("reasoning_effort_by_model") or {}),
            "endpoint_policies": dict(oc.get("endpoint_policies") or {}),
            "has_judge_only_endpoint": any(
                isinstance((oc.get("endpoint_policies") or {}).get(u), dict)
                and bool((oc.get("endpoint_policies") or {})[u].get("exclusive_for_allowed_steps"))
                and set((oc.get("endpoint_policies") or {})[u].get("allowed_steps") or ()) == {"judge"}
                for u in urls
            ),
            "helper_endpoint_count": sum(
                1
                for u in urls
                if isinstance((oc.get("endpoint_policies") or {}).get(u), dict)
                and str((oc.get("endpoint_policies") or {})[u].get("role") or "full") != "full"
            ),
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


class LLMAllProxyLockedError(LLMError):
    """Toàn bộ tài khoản Proxy Web hiện đều đang bị khóa tạm thủ công."""

    def __init__(
        self,
        message: str,
        *,
        unlock_in_s: float = 0.0,
        unlock_at: str = "",
        unlock_at_epoch: float = 0.0,
        earliest_label: str = "",
        has_schedule: bool = False,
    ):
        super().__init__(message)
        self.unlock_in_s = max(0.0, float(unlock_in_s or 0.0))
        self.unlock_at = str(unlock_at or "")
        self.unlock_at_epoch = float(unlock_at_epoch or 0.0)
        self.earliest_label = str(earliest_label or "")
        self.has_schedule = bool(has_schedule)


class LLMCancelledError(Exception):
    """Tiến trình gọi AI bị hủy theo yêu cầu dừng của người dùng."""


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


def is_judge_backfill_context() -> bool:
    """Trả True nếu luồng hiện tại đang chạy chấm bù G-Eval nền (nhường ưu tiên TK chuyên chấm cho bài chính)."""
    return bool(getattr(_JUDGE_BACKFILL_TLS, "active", False))


@contextlib.contextmanager
def bind_judge_backfill_context(active: bool = True):
    """Đánh dấu luồng hiện tại thuộc đợt chấm bù G-Eval nền (BUG-139)."""
    prev = bool(getattr(_JUDGE_BACKFILL_TLS, "active", False))
    _JUDGE_BACKFILL_TLS.active = bool(active)
    try:
        yield
    finally:
        _JUDGE_BACKFILL_TLS.active = prev


def is_judge_all_accounts_context() -> bool:
    """Trả True nếu luồng hiện tại cho phép huy động toàn bộ TK Proxy mở (Pro/Ultra + Edu) cho bước `judge`
    và mỗi TK dùng model chính tốt nhất của mình (BUG-140 / BUG-145)."""
    val = getattr(_JUDGE_ALL_ACCOUNTS_TLS, "active", False)
    if callable(val):
        if getattr(_JUDGE_ALL_ACCOUNTS_TLS, "evaluating", False):
            return False
        _JUDGE_ALL_ACCOUNTS_TLS.evaluating = True
        try:
            return bool(val())
        except Exception:
            return False
        finally:
            _JUDGE_ALL_ACCOUNTS_TLS.evaluating = False
    return bool(val)


@contextlib.contextmanager
def bind_judge_all_accounts_context(active: object = True):
    """Bật/tắt (hoặc gắn hàm đánh giá động tại thời điểm vào bước `judge`) chế độ chấm G-Eval trên toàn bộ
    tài khoản mở cho luồng hiện tại (BUG-140 / BUG-145)."""
    prev = getattr(_JUDGE_ALL_ACCOUNTS_TLS, "active", False)
    _JUDGE_ALL_ACCOUNTS_TLS.active = active if callable(active) else bool(active)
    try:
        yield
    finally:
        _JUDGE_ALL_ACCOUNTS_TLS.active = prev


def is_defer_judge_context() -> bool:
    """Trả True nếu luồng pipeline đang tách pha Chấm G-Eval sang làn `judge_only` bất đồng bộ (BUG-142)."""
    return bool(getattr(_DEFER_JUDGE_TLS, "active", False))


@contextlib.contextmanager
def bind_defer_judge_context(active: bool = True):
    """Bật/tắt chế độ hoãn bước G-Eval nội tuyến trong `process_file` để luồng Pro nhả slot ngay (BUG-142)."""
    prev = bool(getattr(_DEFER_JUDGE_TLS, "active", False))
    _DEFER_JUDGE_TLS.active = bool(active)
    try:
        yield
    finally:
        _DEFER_JUDGE_TLS.active = prev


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


# Re-export quota & log reconciliation helpers để giữ tương thích ngược với caller/test cũ
from .quota import (  # noqa: E402, F401
    DEFAULT_MIN_INTERVAL_S,
    DEFAULT_RPD_LIMITS,
    DEFAULT_RPM_LIMITS,
    DEFAULT_TIMEOUT_S,
    _DISABLED_KIND_VI,
    _EXHAUSTED_REASON_VI,
    _clear_zero_quota_history_unlocked,
    _disabled_keys_path,
    _get_next_quota_reset_local_str,
    _get_quota_cycle_date,
    _get_quota_cycle_start_local_prefix,
    _get_quota_cycle_start_utc,
    _load_and_reconcile_quota_state,
    _load_disabled_keys,
    _load_disabled_keys_unlocked,
    _load_manual_locked_keys,
    _load_manual_locked_keys_unlocked,
    _manual_locked_keys_path,
    _pacific_dst_bounds_utc,
    _parse_timeout_value,
    _record_disabled_key,
    _record_zero_quota_cycle,
    _remove_disabled_keys,
    _remove_manual_locks_unlocked,
    _save_disabled_keys_unlocked,
    _save_manual_locked_keys_unlocked,
    _zero_quota_history_path,
    get_key_rpd_details,
    get_model_min_interval_s,
    get_model_rpd_per_key,
    get_model_rpm_per_key,
    get_model_timeout_s,
    get_rpd_status,
    lock_quota_on_disk,
    unlock_quota_on_disk,
)
from .quota_logs import (  # noqa: E402, F401
    _KEY_LABEL_RE,
    _LOG_RPD_CACHE,
    _LOG_RPD_CACHE_LOCK,
    _classify_log_rpd_entry,
    _classify_permanent_key_error,
    _error_consumes_rpd,
    _format_key_label,
    _get_cached_cycle_log_records,
    _heal_qps_exhausted_items,
    _heal_regional_rpm_exhausted_items,
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
    _match_log_key_label,
    _reconcile_recent_rpm_from_logs,
    _reconcile_rpd_details_from_logs,
    _reconcile_rpd_from_logs,
    _safe_key_id,
)

