"""Sub-package `tomtat.units` — chia đơn vị câu/đề mục, nhận diện cấu trúc, ghép và cắt tỉa trích chọn."""
from __future__ import annotations

from .core import (
    EXTRACT_MARK_CLOSE,
    EXTRACT_MARK_OPEN,
    abstract_targets,
    annotated_source_text,
    assemble_extract,
    build_units,
    compute_budget,
    ensure_excerpt_terminal_punctuation,
    find_extract_ocr_glued_noise,
    inspect_docx,
    join_excerpt_spans,
    normalize_excerpts,
    normalize_selections,
    parse_spec,
    source_text,
    source_text_for_label,
    units_content_digest,
    units_listing,
    unwrap_ocr_line_breaks,
)
from .structure import (
    detect_doc_numbered_sequences,
    detect_doc_section_headings,
    ensure_extract_headings,
    find_extract_numbered_sequence_gaps,
)
from .trimming import (
    shift_selections_after_split,
    split_unit_in_data,
    trim_extract_selections,
)

__all__ = [
    "EXTRACT_MARK_OPEN",
    "EXTRACT_MARK_CLOSE",
    "build_units",
    "unwrap_ocr_line_breaks",
    "compute_budget",
    "abstract_targets",
    "inspect_docx",
    "units_content_digest",
    "normalize_selections",
    "normalize_excerpts",
    "ensure_excerpt_terminal_punctuation",
    "assemble_extract",
    "join_excerpt_spans",
    "find_extract_ocr_glued_noise",
    "parse_spec",
    "units_listing",
    "source_text",
    "source_text_for_label",
    "annotated_source_text",
    "detect_doc_numbered_sequences",
    "detect_doc_section_headings",
    "find_extract_numbered_sequence_gaps",
    "ensure_extract_headings",
    "trim_extract_selections",
    "split_unit_in_data",
    "shift_selections_after_split",
]
