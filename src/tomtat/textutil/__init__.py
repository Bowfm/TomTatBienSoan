"""Sub-package `tomtat.textutil` — chuẩn hóa, tách câu, đếm từ và kiểm tra vệ sinh văn bản tiếng Việt."""
from __future__ import annotations

from .core import (
    DEFAULT_ABBREVIATIONS,
    DEFAULT_HEADING_WORDS,
    TextConfig,
    TextProcessor,
    _no_split_after_dot,
    bigrams,
    configure,
    count_words,
    get_active_config,
    lines_of,
    nfc,
    norm,
    split_sentences,
)
from .hygiene import (
    _COMMON_ENGLISH_LEAK_WORDS,
    _CONTEXT_IMPROPER_VI_ABBREVS,
    _STRICT_IMPROPER_VI_ABBREVS,
    _is_vietnamese_syllable,
    find_foreign_latin_words,
    find_foreign_script_chars,
    find_improper_abbreviations,
    find_literal_escapes,
    unescape_escaped_newlines,
)

__all__ = [
    "DEFAULT_ABBREVIATIONS",
    "DEFAULT_HEADING_WORDS",
    "TextConfig",
    "TextProcessor",
    "configure",
    "get_active_config",
    "nfc",
    "norm",
    "count_words",
    "lines_of",
    "bigrams",
    "split_sentences",
    "find_literal_escapes",
    "unescape_escaped_newlines",
    "find_foreign_script_chars",
    "find_foreign_latin_words",
    "find_improper_abbreviations",
]
