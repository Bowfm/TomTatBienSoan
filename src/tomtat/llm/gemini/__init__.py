"""Sub-package `tomtat.llm.gemini` — Google AI Studio GeminiClient đã tách theo trách nhiệm.

Các hook nhạy cảm với monkeypatch (`time`, `_COOLDOWN_S`, `get_model_rpm_per_key`,
`get_model_min_interval_s`, `write_log`, `_get_quota_cycle_date`) được giữ tại namespace package này
và các submodule đọc động qua `_g()` để bảo toàn 100% tương thích test.
"""
from __future__ import annotations

import time

from ..base import _COOLDOWN_S, write_log
from ..quota import get_model_min_interval_s, get_model_rpm_per_key
from .client import GeminiClient
from .pool import _MirrorCooldownDict
from .stream import (
    _BackgroundInteractionError,
    _BackgroundUnsupported,
    _MAX_CONTINUATION_HOPS,
    _PreCallSkipped,
    _RPM_WINDOW_SAFETY_S,
    _StreamInteractionError,
    _build_stream_timeout,
    _consume_stream_response,
    _extract_continuation_ids,
    _extract_interaction_text,
    _extract_interaction_usage,
    _extract_thought_delta_text,
    _is_interaction_stream,
    _is_lite_model,
    _map_interaction_error_code,
    _merge_interaction_hops,
    _raise_failed_background_interaction,
    _supports_automatic_continuation,
    _supports_streaming_create,
    _supports_streaming_get,
)


def _get_quota_cycle_date() -> str:
    """Delegate tới `tomtat.llm._get_quota_cycle_date` để monkeypatch hoạt động thống nhất."""
    import tomtat.llm as _llm_pkg

    return _llm_pkg._get_quota_cycle_date()


__all__ = [
    "GeminiClient",
    "_COOLDOWN_S",
    "_MirrorCooldownDict",
    "_BackgroundInteractionError",
    "_BackgroundUnsupported",
    "_PreCallSkipped",
    "_StreamInteractionError",
    "_get_quota_cycle_date",
    "_is_lite_model",
    "get_model_min_interval_s",
    "get_model_rpm_per_key",
    "time",
    "write_log",
]
