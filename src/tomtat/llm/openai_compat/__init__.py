"""Sub-package `tomtat.llm.openai_compat` — OpenAI-compatible client (Proxy Web đa tài khoản)."""
from __future__ import annotations

from .client import OpenAICompatClient
from .json_repair import (
    _CANNED_REFUSAL_PATTERNS,
    _CITE_ARTIFACT_RE,
    _CODE_FENCE_RE,
    _LOWER_TIER_TOKEN_RE,
    _PRO_CATEGORY_ALIASES,
    _detect_missing_reasoning,
    _detect_model_downgrade,
    _escape_json_control_chars,
    _extract_choice_content,
    _extract_error_message,
    _extract_top_level_json_objects,
    _fix_invalid_json_escapes,
    _format_inline_schema_instruction,
    _is_canned_refusal,
    _is_proxy_deadline_error,
    _is_proxy_rate_limit_error,
    _is_session_expired_error,
    _is_transient_connection_drop,
    _is_unsupported_model_error,
    _match_enum_value,
    _normalize_reasoning_effort,
    _normalize_usage,
    _repair_unescaped_quotes_for_schema,
    _snippet,
    _strip_model_prefix,
    _strip_trailing_commas,
    _try_parse_json_dict,
    _unwrap_json_dict,
    _validate_and_normalize_schema,
)
from .locks import (
    PROXY_LOCKS_FILENAME,
    build_proxy_lock_reason,
    format_remaining_vi,
    format_unlock_at_vi,
    get_active_proxy_locks,
    get_proxy_lock_summary,
    load_proxy_account_locks,
    lock_proxy_account_on_disk,
    normalize_proxy_url,
    resolve_proxy_locks_path,
    unlock_proxy_accounts_on_disk,
)
from .pool import _ProxyEndpointState
from .probe import (
    _is_local_url,
    _probe_single_openai_endpoint,
    _proxy_label,
    _proxy_short_tag,
    probe_openai_compat,
)

__all__ = [
    "OpenAICompatClient",
    "probe_openai_compat",
    "_ProxyEndpointState",
    "PROXY_LOCKS_FILENAME",
    "build_proxy_lock_reason",
    "format_remaining_vi",
    "format_unlock_at_vi",
    "get_active_proxy_locks",
    "get_proxy_lock_summary",
    "load_proxy_account_locks",
    "lock_proxy_account_on_disk",
    "normalize_proxy_url",
    "resolve_proxy_locks_path",
    "unlock_proxy_accounts_on_disk",
]
