"""Xử lý văn bản tiếng Việt: chuẩn hóa NFC, đếm từ, tách câu.

Tái cấu trúc từ skill_ref/.../scripts/common.py, có sửa:
- viết tắt ghép (PGS.TS., Th.S.) không bị tách;
- đề mục "Điều 5. ...", "Chương II. ...", "I. ...", "a. ..." không bị tách sau số thứ tự;
- danh sách viết tắt và từ dẫn đề mục lấy từ cấu hình.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable
import unicodedata

DEFAULT_ABBREVIATIONS = frozenset({
    "tp", "ts", "pgs", "gs", "ths", "th", "bs", "ks", "cn", "tt", "tx", "q", "p", "đ",
    "nxb", "vd", "tr", "st", "ncs", "mr", "mrs", "ms", "dr", "no", "đc", "ubnd", "hđnd",
    "sđd", "tlđd",
})
DEFAULT_HEADING_WORDS = frozenset({
    "điều", "chương", "mục", "phần", "khoản", "bài", "tiết", "phụ lục",
})


@dataclass(frozen=True)
class TextConfig:
    """Cấu hình bất biến (immutable) cho tách câu và xử lý văn bản."""
    abbreviations: frozenset[str] = DEFAULT_ABBREVIATIONS
    heading_words: frozenset[str] = DEFAULT_HEADING_WORDS

    def split_sentences(self, text: str | None) -> list[str]:
        return split_sentences(text, config=self)

    def count_words(self, text: str | None, mode: str = "whitespace_alnum") -> int:
        return count_words(text, mode=mode)


TextProcessor = TextConfig


_active_config: TextConfig = TextConfig()

_SPLIT_RE = re.compile(r'([.!?…]+["”’\')\]]*)\s+')
_NO_SPACE_SPLIT_RE = re.compile(
    r'(?<=[^\W\d_]{2})([.!?…]+["”’\')\]]*)(?=[^\W\d_]{2})'
)
_ROMAN_RE = re.compile(r"^[IVXLCDM]{1,6}$")
_QUOTES = '"“”‘’()[]'
_STARTER_PUNCT = frozenset('"“‘([«-–—+*#~>•·▪▫●○◆◇■□►▸»')
_DOMAIN_TLDS = frozenset({
    "com", "net", "org", "vn", "edu", "gov", "io", "co", "uk", "info", "biz",
    "html", "htm", "php", "asp", "aspx", "jsp", "pdf", "doc", "docx", "xls", "xlsx",
    "jpg", "jpeg", "png", "gif", "webp", "mp3", "mp4", "zip", "rar",
})
_ALPHA_WORD_RE = re.compile(r"[A-Za-zÀ-ỹđĐ]+")
_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:|\\\\[A-Za-z0-9_.-]+)"
    r"(?:\\(?:[^\s\\.,;)\"'”’]+(?:\.[^\s\\.,;)\"'”’]+)*|\.\.?))+(?<!\.)"
)
_ESCAPE_SEQ_RE = re.compile(r"\\+(?:r\\+n|n\\+r|[nrt])")
_UNICODE_CTRL_ESC_RE = re.compile(r"\\+u(?:000[aAdD9]|00[aA]0|202[89])")
_SOURCE_BSLASH_TOK_RE = re.compile(r"\\+[A-Za-z]+")
_NAMED_HTML_ENTITIES: dict[str, str] = {
    "newline": "\n",
    "tab": " ",
    "nbsp": " ",
    "amp": "&",
    "lt": "<",
    "gt": ">",
    "quot": '"',
    "apos": "'",
    "ndash": "–",
    "mdash": "—",
    "hellip": "…",
    "lsquo": "‘",
    "rsquo": "’",
    "ldquo": "“",
    "rdquo": "”",
}
_HTML_ENTITY_RE = re.compile(
    r"&(?:#(?P<dec>\d{1,7})|#[xX](?P<hex>[0-9a-fA-F]{1,6})"
    r"|(?P<name>newline|tab|nbsp|amp|lt|gt|quot|apos|ndash|mdash|hellip|lsquo|rsquo|ldquo|rdquo));",
    re.IGNORECASE,
)
_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_SPACE_SENTINEL = "\uf8ffTOMTAT_SP\uf8ff"


def configure(abbreviations: Iterable[str] | None = None,
              heading_words: Iterable[str] | None = None) -> TextConfig:
    """Đặt danh sách viết tắt / từ dẫn đề mục (lấy từ config.yaml)."""
    global _active_config
    new_abbrevs = (
        frozenset(nfc(a).lower().strip(".") for a in abbreviations)
        if abbreviations is not None
        else _active_config.abbreviations
    )
    new_headings = (
        frozenset(nfc(h).lower() for h in heading_words)
        if heading_words is not None
        else _active_config.heading_words
    )
    _active_config = TextConfig(abbreviations=new_abbrevs, heading_words=new_headings)
    return _active_config


def get_active_config() -> TextConfig:
    """Lấy cấu hình xử lý văn bản hiện hành."""
    return _active_config


def nfc(text: str | None) -> str:
    return unicodedata.normalize("NFC", text or "")


def norm(text: str | None) -> str:
    """Chuẩn hóa Unicode NFC và gộp khoảng trắng."""
    return re.sub(r"\s+", " ", nfc(text)).strip()


def _is_real_windows_path(cand: str) -> bool:
    """Phân biệt đường dẫn Windows thực (`C:\\new\\a.txt`) với nhãn/câu tiếng Việt (`A:\\nĐoạn`)."""
    if cand.startswith("\\\\"):
        return True
    if len(cand) >= 3 and cand[1] == ":" and cand[2] == "\\":
        after = cand[3:]
        if not after:
            return False
        if after[0] in ("n", "r", "t") and (len(after) == 1 or after[1] not in "abcdefghijklmnopqrstuvwxyz0123456789_.-"):
            return False
        return True
    return False


def _decode_html_entity(m: re.Match[str]) -> str | None:
    """Giải mã thực thể HTML/XML an toàn (điều khiển dòng/khoảng trắng và ký tự in được)."""
    name = m.group("name")
    if name is not None:
        key = name.lower()
        if key in ("tab", "nbsp"):
            return _SPACE_SENTINEL
        return _NAMED_HTML_ENTITIES.get(key)
    dec = m.group("dec")
    hx = m.group("hex")
    try:
        cp = int(dec, 10) if dec is not None else int(hx, 16)
    except (TypeError, ValueError):
        return None
    if cp == 13:
        return "\r"
    if cp in (10, 0x2028, 0x2029):
        return "\n"
    if cp in (9, 160):
        return _SPACE_SENTINEL
    if 32 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF) and not (0x7F <= cp <= 0x9F):
        return chr(cp)
    return None


def _mask_protected_escapes(text: str, preserve_source: str | None = None) -> tuple[str, list[str]]:
    """Tạm ẩn đường dẫn Windows/UNC và các token thoát/thực thể HTML/thẻ <br> vốn có trong văn bản gốc."""
    protected: list[str] = []

    def _stash(val: str) -> str:
        idx = len(protected)
        protected.append(val)
        return f"\uf8ffTOMTAT_ESC_{idx}\uf8ff"

    masked = _WIN_PATH_RE.sub(lambda m: _stash(m.group(0)) if _is_real_windows_path(m.group(0)) else m.group(0), text)
    if preserve_source:
        src_n = nfc(preserve_source)
        if "\\" in src_n:
            src_u_tokens = {m.group(0).lower() for m in _UNICODE_CTRL_ESC_RE.finditer(src_n)}
            if src_u_tokens:
                masked = _UNICODE_CTRL_ESC_RE.sub(
                    lambda m: _stash(m.group(0)) if m.group(0).lower() in src_u_tokens else m.group(0),
                    masked,
                )
            src_without_u = _UNICODE_CTRL_ESC_RE.sub("", src_n)
            src_tokens = set(_SOURCE_BSLASH_TOK_RE.findall(src_without_u))
            if src_tokens:
                masked = _SOURCE_BSLASH_TOK_RE.sub(
                    lambda m: _stash(m.group(0)) if m.group(0) in src_tokens else m.group(0),
                    masked,
                )
        if "&" in src_n:
            src_entities = {m.group(0).lower() for m in _HTML_ENTITY_RE.finditer(src_n)}
            if src_entities:
                masked = _HTML_ENTITY_RE.sub(
                    lambda m: _stash(m.group(0)) if m.group(0).lower() in src_entities else m.group(0),
                    masked,
                )
        if "<" in src_n:
            src_brs = {re.sub(r"\s+", "", m.group(0).lower()) for m in _HTML_BR_RE.finditer(src_n)}
            if src_brs:
                masked = _HTML_BR_RE.sub(
                    lambda m: _stash(m.group(0)) if re.sub(r"\s+", "", m.group(0).lower()) in src_brs else m.group(0),
                    masked,
                )
    return masked, protected


def find_literal_escapes(text: str | None, *, preserve_source: str | None = None) -> list[str]:
    """Tìm các chuỗi thoát điều khiển (`\\n`, `\\r`, `\\t`, `\\u000a`), thực thể HTML/XML (`&#10;`, `&amp;`...)
    hoặc thẻ `<br>` viết thô còn sót trong văn bản."""
    s = nfc(text)
    if "\\" not in s and "&" not in s and "<" not in s:
        return []
    masked, _ = _mask_protected_escapes(s, preserve_source=preserve_source)
    found: list[str] = []

    def _add(tok: str) -> None:
        if tok not in found:
            found.append(tok)

    if "\\" in masked:
        for m in _ESCAPE_SEQ_RE.finditer(masked):
            _add(re.sub(r"\\+", r"\\", m.group(0)))
        for m in _UNICODE_CTRL_ESC_RE.finditer(masked):
            _add(re.sub(r"\\+", r"\\", m.group(0)))
    if "&" in masked:
        for m in _HTML_ENTITY_RE.finditer(masked):
            if _decode_html_entity(m) is not None:
                _add(m.group(0))
    if "<" in masked:
        for m in _HTML_BR_RE.finditer(masked):
            _add(m.group(0))
    return found


def unescape_escaped_newlines(text: str | None, *, preserve_source: str | None = None) -> str:
    """Chuyển chuỗi `\\n`/`\\r\\n`/`\\t`/`\\u000a`, thực thể HTML/XML (`&#10;`, `&#13;`, `&#x0A;`, `&nbsp;`, `&amp;`...)
    và thẻ `<br>` viết thô (do LLM encode trong JSON) thành ký tự/xuống dòng thực sự."""
    s = (
        nfc(text)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    if "\\" not in s and "&" not in s and "<" not in s:
        s = re.sub(r"[ \t]*\n[ \t]*", "\n", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
        return s.strip()

    masked, protected = _mask_protected_escapes(s, preserve_source=preserve_source)
    if "\\" in masked:
        masked = re.sub(r"\\+r\\+n|\\+n\\+r|\\+r|\\+n", "\n", masked)
        masked = re.sub(r"\\+u000[dD]\\+u000[aA]|\\+u000[aAdD]|\\+u202[89]", "\n", masked)
        masked = re.sub(r"[ ]*(?:\\+t|\\+u0009|\\+u00[aA]0)[ ]*", " ", masked)
    if "&" in masked:
        def _repl_entity(m: re.Match[str]) -> str:
            decoded = _decode_html_entity(m)
            return decoded if decoded is not None else m.group(0)

        for _ in range(2):
            if "&" not in masked:
                break
            nxt = _HTML_ENTITY_RE.sub(_repl_entity, masked)
            if nxt == masked:
                break
            masked = nxt
    if "<" in masked:
        masked = _HTML_BR_RE.sub("\n", masked)
    if _SPACE_SENTINEL in masked:
        masked = re.sub(rf"[ ]*{re.escape(_SPACE_SENTINEL)}[ ]*", " ", masked)
    masked = masked.replace("\r\n", "\n").replace("\r", "\n")
    for idx, orig in enumerate(protected):
        masked = masked.replace(f"\uf8ffTOMTAT_ESC_{idx}\uf8ff", orig)
    masked = re.sub(r"[ \t]*\n[ \t]*", "\n", masked)
    masked = re.sub(r"\n{3,}", "\n\n", masked)
    return masked.strip()


def count_words(text: str | None, mode: str = "whitespace_alnum") -> int:
    """Đếm các token tách bằng khoảng trắng có chứa ít nhất một chữ/số.

    Emoji, '=))', gạch ngang đứng riêng không được tính.
    """
    if mode != "whitespace_alnum":
        raise ValueError(f"Chế độ đếm từ không hỗ trợ: {mode}")
    return sum(1 for t in nfc(text).split() if re.search(r"\w", t))


def lines_of(text: str | None) -> list[str]:
    return [ln for ln in nfc(text).split("\n") if ln.strip()]


def bigrams(text: str | None) -> list[tuple[str, str]]:
    toks = re.findall(r"\w+", nfc(text).lower())
    return list(zip(toks, toks[1:]))


def _is_number_marker(raw: str) -> bool:
    """'5', '12', 'II', 'a', '5a' - dùng cho số thứ tự / đề mục."""
    if re.fullmatch(r"\d{1,3}[a-zđ]?", raw, flags=re.I):
        return True
    if _ROMAN_RE.match(raw):
        return True
    return len(raw) == 1 and raw.isalpha()


def _no_split_after_dot(text: str, start: int, dot_pos: int, config: TextConfig | None = None) -> bool:
    """Quyết định dấu chấm (đơn) tại dot_pos có KHÔNG kết thúc câu hay không."""
    cfg = config or _active_config
    before = text[start:dot_pos].split()
    if not before:
        return False
    prior_raw = before[-1].strip(_QUOTES)
    prior = prior_raw.lower()
    # viết tắt, kể cả ghép: "TP", "PGS.TS", "Th.S"
    parts = [x for x in prior.split(".") if x]
    if parts and all(p in cfg.abbreviations for p in parts):
        return True
    # chữ cái viết tắt đứng riêng, ví dụ "Nguyễn Văn A."
    if len(prior) == 1 and prior.isalpha() and text[dot_pos - 1].isupper():
        return True
    # số thứ tự đầu câu: "1. ...", "II. ...", "a. ..."
    if len(before) == 1 and _is_number_marker(prior_raw):
        return True
    # đề mục: "Điều 5. ...", "Chương II. ...", "Phụ lục 1. ..."
    if 2 <= len(before) <= 3 and _is_number_marker(prior_raw):
        head = " ".join(before[:-1]).lower()
        if head in cfg.heading_words:
            return True
    return False


def _is_sentence_starter_prefix_char(ch: str) -> bool:
    """Ký tự ký hiệu/emoji/gạch đầu dòng có thể đứng trước chữ cái đầu câu mới."""
    if ch in _STARTER_PUNCT:
        return True
    cat = unicodedata.category(ch)
    return cat in ("So", "No", "Mn", "Cf")


def _starts_next_sentence(rest: str) -> bool:
    """Kiểm tra phần sau dấu kết câu có bắt đầu một câu mới không (hỗ trợ emoji/bullet/markdown)."""
    if not rest:
        return False
    ch0 = rest[0]
    if ch0.isupper() or ch0.isdigit() or ch0 in '"“‘([':
        return True
    if not _is_sentence_starter_prefix_char(ch0):
        return False
    i = 0
    n = min(len(rest), 20)
    seen_prefix = False
    while i < n:
        c = rest[i]
        if _is_sentence_starter_prefix_char(c):
            seen_prefix = True
            i += 1
        elif c.isspace() and seen_prefix:
            i += 1
        else:
            break
    if not seen_prefix or i >= len(rest):
        return False
    nxt = rest[i]
    return nxt.isupper() or nxt.isdigit() or nxt in '"“‘(['


def _no_space_split_allowed(text: str, start: int, m: re.Match[str], cfg: TextConfig) -> bool:
    """Cho phép tách khi thiếu khoảng trắng sau dấu kết câu (vd 'bạn.Môi nứt nẻ') nhưng tránh URL/viết tắt/CamelCase."""
    dot_pos = m.start()
    end_pos = m.end()
    if end_pos + 1 >= len(text) or not (text[end_pos].isupper() and text[end_pos + 1].islower()):
        return False
    # Kiểm tra token đứng trước dấu kết câu
    k = dot_pos - 1
    while k >= start and not text[k].isspace():
        k -= 1
    prior_tok = text[k + 1:dot_pos]
    prior_low = prior_tok.lower()
    if "://" in prior_low or "@" in prior_low or "www." in prior_low:
        return False
    prior_alpha = prior_tok.lstrip(_QUOTES)
    if not prior_alpha or not prior_alpha.islower():
        return False
    # Kiểm tra từ ngay sau dấu kết câu để tránh tên miền/đuôi file (vd '.Com', '.Net', '.Docx')
    rm = _ALPHA_WORD_RE.match(text, end_pos)
    if not rm:
        return False
    if rm.group(0).lower() in _DOMAIN_TLDS:
        return False
    punct = m.group(1).rstrip('"”’\')]')
    if punct == "." and _no_split_after_dot(text, start, dot_pos, cfg):
        return False
    return True


def split_sentences(text: str | None, config: TextConfig | None = None) -> list[str]:
    """Tách một đoạn thành các câu (gần đúng, thiên về KHÔNG tách khi mơ hồ)."""
    text = norm(text)
    if not text:
        return []
    cfg = config or _active_config
    # Thu thập ứng viên tách: có khoảng trắng sau dấu kết câu, hoặc thiếu khoảng trắng (chữ thường.Chữ hoa)
    candidates: list[tuple[int, int, str, bool]] = []
    for m in _SPLIT_RE.finditer(text):
        candidates.append((m.start(), m.end(), m.group(1), True))
    for m in _NO_SPACE_SPLIT_RE.finditer(text):
        candidates.append((m.start(), m.end(), m.group(1), False))
    candidates.sort(key=lambda x: (x[0], 0 if x[3] else 1))

    out: list[str] = []
    start = 0
    for c_start, c_end, raw_punct, has_space in candidates:
        if c_start < start:
            continue
        if has_space:
            if not _starts_next_sentence(text[c_end:]):
                continue
            punct = raw_punct.rstrip('"”’\')]')
            if punct == "." and _no_split_after_dot(text, start, c_start, cfg):
                continue
        else:
            m_ns = _NO_SPACE_SPLIT_RE.match(text, c_start)
            if not m_ns or not _no_space_split_allowed(text, start, m_ns, cfg):
                continue
        seg = text[start:c_end].strip()
        if seg:
            out.append(seg)
        start = c_end
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out
