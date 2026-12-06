"""Xử lý văn bản tiếng Việt cốt lõi: chuẩn hóa NFC, đếm từ, tách câu."""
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
_METRIC_UNIT_ALNUM_TOKENS = frozenset({
    "m2", "m3", "km2", "km3", "cm2", "cm3", "mm2", "mm3", "dm2", "dm3",
})
_VI_VOWELS_LOWER = frozenset(
    "aàáảãạăằắẳẵặâầấẩẫậeèéẻẽẹêềếểễệiìíỉĩị"
    "oòóỏõọôồốổỗộơờớởỡợuùúủũụưừứửữựyỳýỷỹỵ"
)
_OCR_GLUED_TITLE_KEYWORDS = frozenset({
    "chương", "phần", "mục", "bài", "tiết", "điều", "khoản", "phụ",
    "chuong", "phan", "muc", "bai", "tiet", "dieu", "khoan", "phu",
})


def _next_all_caps_word(text: str, pos: int) -> str:
    """Trả về từ chữ IN HOA nguyên khối (>= 2 chữ cái) đứng ngay sau khoảng trắng từ `pos`, hoặc chuỗi rỗng."""
    n = len(text)
    i = pos
    while i < n and text[i].isspace():
        i += 1
    if i == pos or i >= n or not text[i].isalpha():
        return ""
    start = i
    while i < n and text[i].isalpha():
        i += 1
    word = text[start:i]
    if len(word) >= 2 and all(ch.isupper() for ch in word) and (i == n or not text[i].isalnum()):
        return word
    return ""


def is_word_boundary_at(text: str, pos: int) -> bool:
    """Kiểm tra vị trí `pos` giữa `text[pos - 1]` và `text[pos]` có phải ranh giới từ hợp lệ.

    Ngoài khoảng trắng/dấu câu/ký hiệu (`BUG-112`), nhận diện thêm 3 ranh giới dính nhiễu OCR/sách in (`BUG-129`):
    1. Chữ cái -> 1..4 chữ số ở cuối cụm chữ-số (`đã|69`, `đạo|71`, `địch|1.`, `cho|63`, `Bộ|1`, `TUẤN|716`),
       nhưng giữ nguyên mã viết tắt ASCII IN HOA (`UBTVQH13`, `B52`, `COVID19`, `QH15`), đơn vị đo
       (`m2`, `km2`, `cm3`), công thức hóa học (`H2O`), chuỗi trộn (`a1b2`) và `@handle`/`#hashtag`.
    2. 1..4 chữ số ở đầu cụm chữ-số -> từ >= 2 chữ cái viết HOA hoặc có dấu tiếng Việt
       (`239|KỶ`, `69|họp`, `71|Trải`), nhưng giữ nguyên `32a`, `26b`, `17ha`, `13km`, `4G`, `5G`.
    3. Chữ thường -> cụm >= 2 chữ IN HOA nguyên khối kiểu tiêu đề đầu trang OCR dính liền
       (`tác|KỶ YẾU`, `xây|KỶ YẾU`), nhưng giữ nguyên `ThS`, `iPhone`, `MacBook`, `iOS`, `macOS`.
    """
    n = len(text)
    if pos <= 0 or pos >= n:
        return True
    left = text[pos - 1]
    right = text[pos]
    if not left.isalnum() or not right.isalnum():
        return True

    # 1. Chữ cái -> 1..4 chữ số cuối token (vd. đã|69, đạo|71, địch|1., cho|63, TUẤN|716)
    if left.isalpha() and right.isdecimal():
        d_end = pos
        while d_end < n and text[d_end].isdecimal():
            d_end += 1
        d_len = d_end - pos
        if 1 <= d_len <= 4 and (d_end == n or not text[d_end].isalnum()):
            a_start = pos - 1
            while a_start > 0 and text[a_start - 1].isalpha():
                a_start -= 1
            if a_start > 0 and (text[a_start - 1] in "@#" or text[a_start - 1].isalnum()):
                return False
            if text[a_start:d_end].lower() in _METRIC_UNIT_ALNUM_TOKENS:
                return False
            a_part = text[a_start:pos]
            if left.islower() and (len(a_part) >= 2 or ord(left) > 127):
                return True
            if left.isupper() and len(a_part) >= 2 and any(ord(c) > 127 for c in a_part):
                return True
        return False

    # 2. 1..4 chữ số đầu token -> chữ cái (vd. 239|KỶ, 69|họp, 71|Trải)
    if left.isdecimal() and right.isalpha():
        d_start = pos - 1
        while d_start > 0 and text[d_start - 1].isdecimal():
            d_start -= 1
        d_len = pos - d_start
        if 1 <= d_len <= 4 and (d_start == 0 or not text[d_start - 1].isalnum()):
            a_end = pos
            while a_end < n and text[a_end].isalpha():
                a_end += 1
            if a_end < n and text[a_end].isalnum():
                return False
            a_part = text[pos:a_end]
            if len(a_part) >= 2 and (right.isupper() or any(ord(c) > 127 for c in a_part)):
                return True
        return False

    # 3. Chữ thường -> chữ HOA dính liền OCR/sách in (BUG-129 & BUG-137)
    if left.islower() and right.isupper():
        u_end = pos
        while u_end < n and text[u_end].isupper():
            u_end += 1
        u_len = u_end - pos
        # 3a. Cụm >= 2 chữ IN HOA tiêu đề đầu trang (vd. tác|KỶ YẾU, trong|TĂNG CƯỜNG)
        if u_len >= 2 and (u_end == n or not text[u_end].islower()):
            u_part = text[pos:u_end]
            if (
                u_len >= 3
                or any(ord(c) > 127 for c in u_part)
                or bool(_next_all_caps_word(text, u_end))
            ):
                return True
            return False
        # 3b. Từ Title-Case tiếng Việt dính sau từ chữ thường/Title-Case (vd. sự|Chương 2: NGHIÊN CỨU...,
        #     cụ|Chương 2..., mối|Chương 1..., Đảng|Chương 2..., Nam|Chương 1...), tuyệt đối giữ nguyên
        #     học vị/thương hiệu ASCII CamelCase (ThS, iPhone, MacBook, macOS, YouTube, JavaScript, McCain...)
        #     và lỗi OCR viết hoa 1 chữ giữa âm tiết (hỢp, đỘng, sỢ, vỊ, quỐc, giÁo).
        if u_len == 1 and u_end < n and text[u_end].islower():
            a_start = pos - 1
            while a_start > 0 and text[a_start - 1].islower():
                a_start -= 1
            if a_start > 0 and text[a_start - 1].isupper():
                a_start -= 1
            if a_start > 0 and (text[a_start - 1].isalnum() or text[a_start - 1] in "@#/"):
                return False
            w_end = u_end
            while w_end < n and text[w_end].islower():
                w_end += 1
            if w_end < n and text[w_end].isalnum():
                return False
            left_part = text[a_start:pos]
            title_word = text[pos:w_end]
            left_low = left_part.lower()
            if left_low in ("qu", "gi"):
                return False
            if not any(c in _VI_VOWELS_LOWER for c in left_low):
                return False
            if not any(c.lower() in _VI_VOWELS_LOWER for c in title_word):
                return False
            if len(left_part) < 2 and ord(left_part[0]) <= 127:
                return False
            has_vi_diacritic = any(ord(c) > 127 for c in left_part) or any(ord(c) > 127 for c in title_word)
            if has_vi_diacritic:
                return True
            if title_word.lower() in _OCR_GLUED_TITLE_KEYWORDS:
                k = w_end
                while k < n and text[k] in " \t":
                    k += 1
                if k < n and (text[k].isdecimal() or text[k] == ":" or text[k] in "IVXLCDM"):
                    return True
        return False

    return False


def is_word_boundary_match(text: str, start: int, end: int) -> bool:
    """Kiểm tra đoạn `[start:end]` trong `text` nằm đúng ranh giới từ ở cả hai đầu."""
    if start < 0 or end <= start or end > len(text):
        return False
    return is_word_boundary_at(text, start) and is_word_boundary_at(text, end)


def index_subtokens(text: str) -> list[str]:
    """Tách chuỗi thành mọi subtoken `isalnum()` liên tiếp đồng bộ 100% với `is_word_boundary_at`."""
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        while i < n and not text[i].isalnum():
            i += 1
        if i >= n:
            break
        start = i
        i += 1
        while i < n and text[i].isalnum() and not is_word_boundary_at(text, i):
            i += 1
        tokens.append(text[start:i])
    return tokens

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
    # số thứ tự đầu câu: "1. ...", "II. ...", "a. ...", kể cả kèm emoji/ký hiệu mở đầu như "🌼1. ..." hay "✅ 1. ..."
    if len(before) == 1:
        if _is_number_marker(prior_raw):
            return True
        stripped_prefix = prior_raw
        while stripped_prefix and _is_sentence_starter_prefix_char(stripped_prefix[0]):
            stripped_prefix = stripped_prefix[1:]
        if stripped_prefix and stripped_prefix != prior_raw and _is_number_marker(stripped_prefix):
            return True
    if (
        len(before) == 2
        and before[0]
        and all(_is_sentence_starter_prefix_char(c) for c in before[0])
        and _is_number_marker(prior_raw)
    ):
        return True
    # đề mục: "Điều 5. ...", "- Điều 14. ...", "Chương II. ...", "Phụ lục 1. ..."
    head_tokens = list(before[:-1])
    while head_tokens and all(_is_sentence_starter_prefix_char(c) for c in head_tokens[0]):
        head_tokens = head_tokens[1:]
    if 1 <= len(head_tokens) <= 2 and _is_number_marker(prior_raw):
        head = " ".join(head_tokens).lower()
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
