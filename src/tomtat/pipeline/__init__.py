"""Sub-package `tomtat.pipeline` — Pipeline xử lý file .docx: inspect -> label -> extract -> abstract -> judge."""
from __future__ import annotations

from .orchestrator import (
    Pipeline,
    _LinkedCancelEvent,
    _NoSaveWorkspaceProxy,
    _blocked_suspicious_result,
    _clear_judge_skip_flags,
    _clear_judge_state,
    _run_judge_if_eligible,
    _run_label_and_extract_parallel,
    process_file,
)
from .stale import (
    LABEL_REVIEW_FLAG,
    STALE_DEPENDENTS,
    STEPS_ORDER,
    _add_flag,
    _ai_label_baseline,
    _clear_stale,
    _format_ai_version_note,
    _mark_stale_after,
    _remove_flag,
    _snapshot_ai_label_fields,
    _step_has_content,
    _sync_missing_reasoning_flag,
    sync_manual_label_metadata,
)
from .steps import (
    _build_compress_info,
    _format_sequence_gap_problems,
    _generate_abstract_loop,
    finalize_status,
    step_abstract,
    step_extract,
    step_inspect,
    step_judge,
    step_label,
    step_label_and_extract,
)

__all__ = [
    "STEPS_ORDER",
    "STALE_DEPENDENTS",
    "LABEL_REVIEW_FLAG",
    "Pipeline",
    "process_file",
    "step_inspect",
    "step_label",
    "step_extract",
    "step_label_and_extract",
    "step_abstract",
    "step_judge",
    "finalize_status",
    "sync_manual_label_metadata",
]
