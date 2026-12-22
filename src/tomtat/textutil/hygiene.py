"""Kiểm tra vệ sinh văn bản: ký tự escape/HTML thô, chữ viết ngoại lai, từ tiếng Anh và viết tắt phi chuẩn."""
from __future__ import annotations

import re
import unicodedata

from .core import _ROMAN_RE, _next_all_caps_word, _no_split_after_dot, is_word_boundary_at, nfc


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
_CJK_FULLWIDTH_PUNCT = frozenset("。、，「」『』《》〈〉【】，：；！？（）\u3000")
_MICRO_EQUIV = frozenset("\u00b5\u03bc")

# Bảng âm vị tiếng Việt dùng để phân biệt chắc chắn từ tiếng Anh / ngoại ngữ Latin rò rỉ
# (như `brain/não`, `brain (não)`, `trong brain`) với tiếng Việt hợp lệ (kể cả không dấu).
_VI_ONSETS = frozenset({
    "", "b", "c", "ch", "d", "đ", "g", "gh", "gi", "h", "k", "kh", "l",
    "m", "n", "ng", "ngh", "nh", "p", "ph", "q", "qu", "r", "s", "t",
    "th", "tr", "v", "x",
})
_VI_CODAS = frozenset({"", "c", "ch", "m", "n", "ng", "nh", "p", "t"})
_VI_VOWELS = frozenset(
    "aàáảãạăằắẳẵặâầấẩẫậeèéẻẽẹêềếểễệiìíỉĩị"
    "oòóỏõọôồốổỗộơờớởỡợuùúủũụưừứửữựyỳýỷỹỵ"
)
_VI_BAD_NUCLEI = frozenset({"ee", "ea", "ae", "ei", "ou", "aa", "ii", "uu"})
_UNIT_SLASH_TOKENS = frozenset({
    "mg", "ml", "kg", "cm", "mm", "km", "dm", "hm", "mcg", "ug", "ng", "pg",
    "dl", "cl", "kl", "kcal", "cal", "kj", "rpm", "fps", "bpm", "hz", "khz",
    "mhz", "ghz", "kb", "mb", "gb", "tb", "pb", "bps", "kbps", "mbps", "gbps",
    "usd", "vnd", "eur", "jpy", "gbp", "cny", "iu", "mmol", "umol", "mmhg",
    "kpa", "mpa", "bar", "psi", "mol", "eq", "meq", "ppm", "ppb", "cfu", "pfu",
    "min", "sec", "hr", "hrs", "wk", "wks", "mo", "mos", "yr", "yrs", "pct",
    "std", "max", "avg", "var", "vol", "wt", "ht", "px", "dpi", "ppi",
})
_COMMON_VI_LOANWORDS = frozenset({
    "vitamin", "protein", "virus", "vaccine", "acid", "axit", "oxy", "stress",
    "calorie", "calo", "omega", "insulin", "hormone", "enzyme", "glucose",
    "cholesterol", "collagen", "calcium", "magnesium", "zinc", "internet",
    "email", "video", "camera", "radio", "laser", "radar", "robot", "micro",
    "nano", "taxi", "hotel", "cafe", "pizza", "menu", "tour", "yoga", "gym",
    "spa", "massage", "serum", "gel", "toner", "lotion", "detox", "podcast",
    "livestream", "app", "web", "file", "link", "data", "code", "server",
    "cloud", "wifi", "bluetooth", "smartphone", "laptop", "tablet", "chip",
    "pixel", "digital", "marketing", "startup", "voucher", "combo", "mini",
    "super", "ultra", "pro", "plus", "auto", "studio", "show", "trend",
    "review", "blog", "clip", "game", "team", "test", "check", "online",
})
# Các từ tiếng Anh phổ thông (đặc biệt giải phẫu/y khoa & hư từ học thuật) KHÔNG phải âm tiết tiếng Việt
# và KHÔNG phải từ mượn tiếng Việt — chỉ bị chặn khi hoàn toàn vắng mặt trong văn bản gốc.
_COMMON_ENGLISH_LEAK_WORDS = frozenset({
    "brain", "brains", "blood", "heart", "hearts", "liver", "kidney", "kidneys",
    "lungs", "stomach", "intestine", "intestines", "bowel", "colon",
    "bone", "bones", "muscle", "muscles", "nerve", "nerves", "neuron", "neurons",
    "skin", "head", "neck", "chest", "back", "hand", "hands", "foot", "feet",
    "leg", "legs", "arm", "arms", "eyes", "ear", "ears", "nose", "mouth",
    "tooth", "teeth", "tongue", "throat", "hair", "nail", "nails", "spine",
    "skull", "joint", "joints", "vessel", "vessels", "artery", "arteries",
    "vein", "veins", "cell", "cells", "tissue", "tissues", "organ", "organs",
    "body", "weight", "height", "pressure", "sugar", "salt", "water", "sleep",
    "fever", "cough", "headache", "stroke", "cancer", "diabetes",
    "disease", "diseases", "illness", "symptom", "symptoms", "patient", "patients",
    "doctor", "doctors", "hospital", "medicine", "drug", "drugs", "treatment",
    "therapy", "surgery", "health", "healthy", "meal", "meals",
    "drink", "drinks", "alcohol", "smoke", "smoking", "exercise", "memory",
    "cognitive", "dementia", "iron", "deficiency", "damage", "injury",
    "infection", "inflammation", "swelling", "bleeding", "fatigue", "weakness",
    "dizziness", "nausea", "vomiting", "diarrhea", "constipation", "allergy",
    "asthma", "hypertension", "obesity", "depression", "anxiety", "insomnia",
    "immunity", "immune", "metabolism", "digestion", "circulation", "respiratory",
    "cardiovascular", "neurological", "mental", "physical", "chronic", "acute",
    "severe", "mild", "normal", "abnormal", "pregnant", "pregnancy", "elderly",
    "because", "however", "therefore", "although", "though", "instead",
    "between", "through", "without", "during", "before", "after", "should",
    "would", "could", "which", "where", "while", "their", "these", "those",
    "about", "other", "others", "using", "based", "including", "according",
    "research", "researcher", "researchers", "study", "studies", "result",
    "results", "evidence", "hypothesis", "method", "methods", "effect", "effects",
    "cause", "causes", "risk", "risks", "level", "levels", "increase", "increases",
    "decrease", "decreases", "reduce", "reduces", "prevent", "prevents",
    "improve", "improves", "people", "person", "human", "humans", "child",
    "children", "adult", "adults", "woman", "women", "country", "countries",
    "government", "process", "problem", "problems", "solution", "question",
    "answer", "example", "examples", "reason", "reasons", "change", "changes",
    "growth", "development", "environment", "economy", "society", "education",
    "history", "culture", "policy", "years", "month", "months", "week", "weeks",
    "days", "hour", "hours", "minute", "minutes", "second", "seconds",
    "dangerous", "important", "necessary", "possible", "different", "similar",
    "common", "rare", "primary", "secondary", "major", "minor", "previous",
    "strong", "weak", "dirty", "earth",
})
_LATIN_WORD_RE = re.compile(r"[A-Za-zÀ-ỹđĐ]+")
_BILINGUAL_SLASH_RE = re.compile(r"([A-Za-zÀ-ỹđĐ]{2,})\s*/\s*([A-Za-zÀ-ỹđĐ]{2,})")
_BILINGUAL_PAREN_EN_VI_RE = re.compile(r"(?<![A-Za-zÀ-ỹđĐ])([A-Za-z]{3,})\s*\(\s*([^()\n]{1,40})\s*\)")
_BILINGUAL_PAREN_VI_EN_RE = re.compile(r"([A-Za-zÀ-ỹđĐ]*[À-ỹđĐ][A-Za-zÀ-ỹđĐ]*)\s*\(\s*([A-Za-z]{3,})\s*\)")
_URL_SPAN_RE = re.compile(r"(?:https?://|www\.)\S+|(?:\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)", re.IGNORECASE)

# Phát hiện từ viết tắt tiếng Việt tùy tiện/không chuẩn mực trong bản biên soạn (BUG-085).
_DOC_CODE_SPAN_RE = re.compile(
    r"\S*(?:\d+[/-][A-Za-zÀ-ỹđĐ0-9/-]+|[A-Za-zÀ-ỹđĐ]+[/-]\d+[A-Za-zÀ-ỹđĐ0-9/-]*)\S*"
)
_DEFINED_ABBREV_PAREN_RE = re.compile(
    r"([A-Za-zÀ-ỹđĐ]{2,}(?:\s+[A-Za-zÀ-ỹđĐ-]{1,}){1,9})\s*\(\s*([A-ZĐÂĂÊÔƠƯ][A-ZĐÂĂÊÔƠƯ0-9&-]{1,10})\s*\)"
)
_UPPER_ABBREV_TOKEN_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ0-9])([A-ZĐÂĂÊÔƠƯ]{2,10}(?:[&-][A-ZĐÂĂÊÔƠƯ]{1,6})?)(?![A-Za-zÀ-ỹđĐ0-9])"
)
# Viết tắt tiếng Việt phi chuẩn KHÔNG được miễn (kể cả khi xuất hiện trong bản gốc)
_STRICT_IMPROPER_VI_ABBREVS: dict[str, str] = {
    "VN": "Việt Nam",
    "TQ": "Trung Quốc",
    "CS": "Cộng sản",
    "CSVN": "Cộng sản Việt Nam",
    "CHXHCNVN": "Cộng hòa xã hội chủ nghĩa Việt Nam",
    "TPHCM": "Thành phố Hồ Chí Minh",
    "NXB": "Nhà xuất bản",
    "CTCP": "Công ty Cổ phần",
    "GD&TĐ": "Giáo dục và Thời đại",
}
# Viết tắt tổ chức/chính trị/hành chính tiếng Việt: bắt lỗi nếu chưa giải nghĩa đầy đủ lần đầu dạng `Tên đầy đủ (VIẾT TẮT)`
_CONTEXT_IMPROPER_VI_ABBREVS: dict[str, str] = {
    "ĐCSVN": "Đảng Cộng sản Việt Nam",
    "DCSVN": "Đảng Cộng sản Việt Nam",
    "ĐCSTQ": "Đảng Cộng sản Trung Quốc",
    "DCSTQ": "Đảng Cộng sản Trung Quốc",
    "XHCN": "xã hội chủ nghĩa",
    "TW": "Trung ương",
    "BCH": "Ban Chấp hành",
    "BCT": "Bộ Chính trị",
    "TBT": "Tổng Bí thư",
    "ĐBQH": "Đại biểu Quốc hội",
    "HĐQT": "Hội đồng quản trị",
    "HĐND": "Hội đồng nhân dân",
    "MTTQ": "Mặt trận Tổ quốc",
    "UBKT": "Ủy ban Kiểm tra",
    "CQĐT": "Cơ quan điều tra",
    "VKSND": "Viện Kiểm sát nhân dân",
    "VKS": "Viện Kiểm sát",
    "TAND": "Tòa án nhân dân",
    "CAND": "Công an nhân dân",
    "QĐND": "Quân đội nhân dân",
    "HTX": "Hợp tác xã",
    "XSKT": "Xổ số kiến thiết",
    "TNTP": "Thiếu niên Tiền phong",
    "GD&ĐT": "Giáo dục và Đào tạo",
    "GD-ĐT": "Giáo dục và Đào tạo",
    "GDĐT": "Giáo dục và Đào tạo",
    "KH&CN": "Khoa học và Công nghệ",
    "KH-CN": "Khoa học và Công nghệ",
    "KHCN": "Khoa học và Công nghệ",
    "LĐTB&XH": "Lao động - Thương binh và Xã hội",
    "LĐ-TB&XH": "Lao động - Thương binh và Xã hội",
    "LĐTBXH": "Lao động - Thương binh và Xã hội",
    "TN&MT": "Tài nguyên và Môi trường",
    "TN-MT": "Tài nguyên và Môi trường",
    "TNMT": "Tài nguyên và Môi trường",
    "NN&PTNT": "Nông nghiệp và Phát triển nông thôn",
    "NN-PTNT": "Nông nghiệp và Phát triển nông thôn",
    "NNPTNT": "Nông nghiệp và Phát triển nông thôn",
    "GTVT": "Giao thông vận tải",
    "VHTTDL": "Văn hóa, Thể thao và Du lịch",
    "BĐS": "bất động sản",
    "ATGT": "an toàn giao thông",
    "PCCC": "phòng cháy chữa cháy",
    "QLTT": "quản lý thị trường",
    "XNK": "xuất nhập khẩu",
    "TNCN": "thu nhập cá nhân",
    "TNDN": "thu nhập doanh nghiệp",
}
_SLANG_VI_ABBREVS: dict[str, str] = {
    "ko": "không",
    "k0": "không",
    "khg": "không",
    "khôg": "không",
    "kô": "không",
    "đc": "được",
    "đk": "được/đăng ký",
    "cty": "công ty",
    "sđt": "số điện thoại",
    "sdt": "số điện thoại",
    "mng": "mọi người",
    "ngta": "người ta",
    "nta": "người ta",
    "hqua": "hôm qua",
    "hnay": "hôm nay",
    "tnao": "thế nào",
    "ntn": "như thế nào",
    "bth": "bình thường",
    "bthg": "bình thường",
    "nhg": "nhưng",
    "nhưg": "nhưng",
    "đag": "đang",
    "cx": "cũng",
    "sđd": "sách đã dẫn",
    "tlđd": "tài liệu đã dẫn",
}
_SLANG_LOWER_ONLY_ABBREVS: dict[str, str] = {
    "dc": "được",
    "mn": "mọi người",
}
_SLANG_SLASH_ABBREV_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ])(?:đ/c|đ/v|n/c|đ/t|k/g|t/g)(?![A-Za-zÀ-ỹđĐ])",
    re.IGNORECASE,
)
_SN_YEAR_ABBREV_RE = re.compile(r"(?<![A-Za-zÀ-ỹđĐ])SN\.?\s+(?:19|20)\d{2}\b")
_CONG_TY_CP_ABBREV_RE = re.compile(r"(?<![A-Za-zÀ-ỹđĐ])Công\s+ty\s+CP(?![A-Za-zÀ-ỹđĐ])", re.IGNORECASE)
_ADMIN_PREFIX_ABBREV_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ.])(?:"
    r"(?P<tx>TX|TT)\.\s*(?P<tx_name>[A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+)"
    r"|(?P<hq>H|Q|P)\.(?P<hq_sp>\s*)(?P<hq_target>(?:[A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+(?:\s+[A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+)+)|\d{1,2}\b)"
    r"|(?P<tp>Tp\.?|TP\.)\s*(?!(?:HCM|Hồ\s+Chí\s+Minh)\b)(?P<tp_name>[A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+)"
    r")"
)
_TITLE_DOT_ABBREV_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ.])(?:PGS\.?\s*TS\.?|BS\.?\s*CKI{1,2}\.?|(?:PGS|GS|TS|ThS|Th\.S|BS|KS|NCS)\.)(?=\s+[A-ZĐÂĂÊÔƠƯ])"
)
_TITLE_BARE_ABBREV_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ])(PGS|GS|TS|ThS|BS|KS)\s+([A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+\s+[A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+)"
)
_ORG_PREFIX_ABBREV_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹđĐ])(ĐH|BV)\s+([A-ZĐÂĂÊÔƠƯ][a-zà-ỹđ]+)"
)
# Riêng `TƯ` vừa là âm tiết tiếng Việt (`TƯ VẤN`, `ĐẦU TƯ`, `TƯ NHÂN` khi viết IN HOA) vừa là viết tắt `Trung ương`:
# chỉ coi là viết tắt khi đứng cạnh từ khóa tổ chức/chính trị hoặc xen giữa chữ thường (không nằm trong cụm toàn chữ IN HOA).
_TU_TRUNG_UONG_RE = re.compile(r"(?<![A-Za-zÀ-ỹđĐ0-9])TƯ(?![A-Za-zÀ-ỹđĐ0-9])")
_VD_ABBREV_RE = re.compile(r"(?<![A-Za-zÀ-ỹđĐ])(?:vd|Vd|VD)[.:](?=\s|$)")
_ALLOWED_UNIVERSAL_UPPER_ABBREVS = frozenset({
    "USD", "VND", "EUR", "GBP", "JPY", "CNY", "GDP", "GNP", "FDI", "ODA", "CPI",
    "WTO", "WHO", "UN", "EU", "ASEAN", "APEC", "NATO", "UNESCO", "UNICEF", "IMF",
    "WB", "ADB", "OECD", "OPEC", "FBI", "CIA", "NASA", "FDA", "CDC", "AI", "IT",
    "ICT", "CEO", "CFO", "CTO", "COO", "HR", "PR", "KPI", "OKR", "ROI", "SWOT",
    "SEO", "R&D", "F&B", "DNA", "RNA", "ADN", "ARN", "HIV", "AIDS", "HPV", "MRI",
    "CT", "ICU", "PCR", "UV", "CO", "PH", "TV", "GPS", "SIM", "SMS", "WIFI", "USB",
    "PDF", "HTML", "HTTP", "API", "URL", "IP", "CPU", "GPU", "RAM", "SSD", "LED",
    "LCD", "ATM", "QR", "VIP", "OK", "ID", "IQ", "EQ", "MC", "DJ", "MV", "CD",
    "DVD", "BOT", "PPP", "NGO", "SME", "IPO", "ESG", "VR", "AR", "IOT", "LLM",
    "US", "UK", "USA", "USSR", "TP", "HCM",
})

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

def _foreign_script_label(ch: str) -> str | None:
    """Trả về nhãn hệ chữ nếu ký tự không phải chữ Latin/tiếng Việt (hoặc là dấu câu CJK), ngược lại trả None."""
    if ord(ch) < 128:
        return None
    if ch in _CJK_FULLWIDTH_PUNCT:
        return "dấu câu CJK"
    if not unicodedata.category(ch).startswith("L"):
        return None
    name = unicodedata.name(ch, "")
    if "LATIN" in name:
        return None
    if "CJK" in name or "IDEOGRAPH" in name or "BOPOMOFO" in name:
        return "chữ Hán/Trung"
    if "HANGUL" in name:
        return "chữ Hàn"
    if "HIRAGANA" in name or "KATAKANA" in name:
        return "chữ Nhật"
    if "CYRILLIC" in name:
        return "chữ Cyrillic/Nga"
    if "THAI" in name:
        return "chữ Thái"
    if "ARABIC" in name:
        return "chữ Ả Rập"
    if "GREEK" in name:
        return "chữ Hy Lạp"
    return "chữ ngoại lai"

def find_foreign_script_chars(
    text: str | None,
    *,
    preserve_source: str | None = None,
    max_items: int = 8,
) -> list[str]:
    """Phát hiện ký tự ngoại lai không thuộc chữ Latin/tiếng Việt (chữ Hán/Trung, Hàn, Nhật,
    Cyrillic/Nga, dấu câu CJK...) xuất hiện trong văn bản nhưng KHÔNG có trong văn bản gốc.

    Trả về danh sách mô tả ngắn kèm ngữ cảnh để báo lỗi cơ học và gửi phản hồi sửa lỗi cho AI.
    """
    s = nfc(text)
    if not s:
        return []
    allowed: set[str] = set(nfc(preserve_source)) if preserve_source else set()
    if allowed & _MICRO_EQUIV:
        allowed |= _MICRO_EQUIV

    hits: list[str] = []
    seen: set[tuple[str, str]] = set()
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        label = None if ch in allowed else _foreign_script_label(ch)
        if label is None:
            i += 1
            continue
        start = i
        j = i + 1
        while j < n:
            nxt = s[j]
            nxt_label = None if nxt in allowed else _foreign_script_label(nxt)
            if nxt_label != label:
                break
            j += 1
        run = s[start:j]
        key = (run, label)
        if key not in seen:
            seen.add(key)
            ctx_left = max(0, start - 14)
            ctx_right = min(n, j + 14)
            snippet = re.sub(r"\s+", " ", s[ctx_left:ctx_right]).strip()
            hits.append(f"'{run}' ({label}, trong «{snippet}»)")
            if len(hits) >= max_items:
                break
        i = j
    return hits

def _is_vietnamese_syllable(word: str) -> bool:
    """Kiểm tra cấu trúc âm vị cơ bản của một âm tiết tiếng Việt (kể cả không dấu)."""
    wl = word.lower()
    if not wl.isalpha():
        return True
    if any(ch in "fjwz" for ch in wl):
        return False
    i, n = 0, len(wl)
    if wl.startswith("qu") and n > 2 and wl[2] in _VI_VOWELS:
        onset, i = "qu", 2
    elif wl.startswith("gi") and n > 2 and wl[2] in _VI_VOWELS:
        onset, i = "gi", 2
    else:
        while i < n and wl[i] not in _VI_VOWELS:
            i += 1
        onset = wl[:i]
    if onset not in _VI_ONSETS:
        return False
    j = i
    while j < n and wl[j] in _VI_VOWELS:
        j += 1
    nucleus = wl[i:j]
    if not nucleus or len(nucleus) > 3 or nucleus in _VI_BAD_NUCLEI:
        return False
    coda = wl[j:]
    return coda in _VI_CODAS

def _has_vietnamese_diacritic(text: str) -> bool:
    return any(ord(ch) >= 128 and unicodedata.category(ch).startswith("L") for ch in text)

def _is_sentence_start(text: str, pos: int) -> bool:
    """Trả True nếu vị trí `pos` nằm ở đầu câu/đầu dòng (để phân biệt từ đầu câu với tên riêng giữa câu)."""
    k = pos - 1
    while k >= 0 and text[k] in " \t\"'“‘([«-–—•*":
        k -= 1
    return k < 0 or text[k] in "\n.!?:;"

def _overlaps_spans(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(not (end <= a or start >= b) for a, b in spans)

def find_foreign_latin_words(
    text: str | None,
    *,
    preserve_source: str | None = None,
    max_items: int = 8,
) -> list[str]:
    """Phát hiện từ tiếng Anh/ngoại ngữ dùng chữ cái Latin bị LLM rò rỉ vào bản biên soạn tiếng Việt
    mà KHÔNG có trong văn bản gốc, gồm 3 mẫu phổ biến (đặc biệt trên `gemini-3.6-flash`):

    1. Song ngữ gạch chéo `Anh/Việt` hoặc `Việt/Anh` (vd `brain/não`, `não/brain`, `brain/trọng lượng não`).
    2. Chú thích song ngữ trong ngoặc `Anh (Việt)` hoặc `Việt (Anh)` (vd `brain (não)`).
    3. Từ tiếng Anh phổ thông đứng riêng (vd `tụ dịch trong brain`) thuộc tập từ giải phẫu/y khoa/học thuật
       không bao giờ là âm tiết hay từ mượn tiếng Việt khi vắng mặt trong bản gốc.

    Luôn đối chiếu `preserve_source` để bỏ qua 100% thuật ngữ, tên riêng, từ viết tắt IN HOA,
    đơn vị đo (`ml/ngày`, `cm/năm`), URL/email và từ mượn tiếng Việt thông dụng (`virus`, `vaccine`, `vitamin`...).
    """
    s = nfc(text)
    if not s:
        return []
    src_n = nfc(preserve_source) if preserve_source else ""
    src_tokens = {m.group(0).lower() for m in _LATIN_WORD_RE.finditer(src_n)}
    url_spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(s)]

    hits: list[str] = []
    seen: set[tuple[str, str]] = set()
    flagged_words: set[str] = set()

    def _is_novel_ascii(tok: str, *, strict_dict: bool, allow_titlecase_any: bool = False) -> bool:
        if not tok.isascii() or not tok.isalpha() or len(tok) < 3:
            return False
        if tok.isupper():  # Từ viết tắt quốc tế: WHO, AUD, ARD, BBB, BIO, MRI, CT...
            return False
        low = tok.lower()
        if low in src_tokens or low in _UNIT_SLASH_TOKENS or low in _COMMON_VI_LOANWORDS:
            return False
        if _is_vietnamese_syllable(low):
            return False
        if strict_dict:
            return low in _COMMON_ENGLISH_LEAK_WORDS
        if tok[0].isupper() and not allow_titlecase_any and low not in _COMMON_ENGLISH_LEAK_WORDS:
            return False
        return True

    def _add(tok: str, label: str, start: int, end: int, core_word: str) -> None:
        if len(hits) >= max_items:
            return
        key = (tok.lower(), label)
        if key in seen:
            return
        seen.add(key)
        flagged_words.add(core_word.lower())
        ctx_left = max(0, start - 16)
        ctx_right = min(len(s), end + 16)
        snippet = re.sub(r"\s+", " ", s[ctx_left:ctx_right]).strip()
        hits.append(f"'{tok}' ({label}, trong «{snippet}»)")

    # 1. Song ngữ gạch chéo: `brain/não`, `não/brain`, `brain/trọng`...
    for m in _BILINGUAL_SLASH_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), url_spans):
            continue
        left, right = m.group(1), m.group(2)
        if _is_novel_ascii(left, strict_dict=False) and _has_vietnamese_diacritic(right):
            _add(m.group(0), "song ngữ gạch chéo Anh/Việt", m.start(), m.end(), left)
        elif _is_novel_ascii(right, strict_dict=False) and _has_vietnamese_diacritic(left):
            _add(m.group(0), "song ngữ gạch chéo Việt/Anh", m.start(), m.end(), right)
        if len(hits) >= max_items:
            return hits

    # 2. Chú thích song ngữ trong ngoặc: `brain (não)` hoặc `não (brain)`
    for m in _BILINGUAL_PAREN_EN_VI_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), url_spans):
            continue
        en, inner = m.group(1), m.group(2)
        if _is_novel_ascii(en, strict_dict=False) and _has_vietnamese_diacritic(inner):
            n_inner = len(inner.split())
            if (n_inner <= 2 and not en[0].isupper()) or (
                en.lower() in _COMMON_ENGLISH_LEAK_WORDS and n_inner <= 4
            ):
                _add(m.group(0), "song ngữ ngoặc Anh (Việt)", m.start(), m.end(), en)
        if len(hits) >= max_items:
            return hits

    for m in _BILINGUAL_PAREN_VI_EN_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), url_spans):
            continue
        en = m.group(2)
        if _is_novel_ascii(en, strict_dict=True):
            _add(m.group(0), "song ngữ ngoặc Việt (Anh)", m.start(), m.end(), en)
        if len(hits) >= max_items:
            return hits

    # 3. Từ tiếng Anh phổ thông đứng riêng không có trong văn bản gốc (vd `tụ dịch trong brain`)
    for m in _LATIN_WORD_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), url_spans):
            continue
        w = m.group(0)
        if w.lower() in flagged_words:
            continue
        # Nếu viết hoa chữ đầu ở giữa câu (vd tên riêng "Dr. Heart") thì bỏ qua để tránh báo nhầm
        if w[0].isupper() and not _is_sentence_start(s, m.start()):
            continue
        if _is_novel_ascii(w, strict_dict=True):
            _add(w, "từ tiếng Anh ngoài bản gốc", m.start(), m.end(), w)
        if len(hits) >= max_items:
            return hits

    return hits

def _preceded_by_capitalized_word(text: str, pos: int) -> bool:
    """Kiểm tra ngay trước vị trí `pos` có một từ viết hoa dạng tên riêng (vd `Tibor P. Nagy`) không."""
    k = pos - 1
    while k >= 0 and text[k] in " \t":
        k -= 1
    if k < 0 or not text[k].isalpha():
        return False
    end = k + 1
    while k >= 0 and text[k].isalpha():
        k -= 1
    prev_word = text[k + 1:end]
    return bool(prev_word) and prev_word[0].isupper()

def _adjacent_to_all_caps_word(text: str, start: int, end: int) -> bool:
    """Trả True nếu ngay trước hoặc ngay sau đoạn `[start:end]` là một từ viết IN HOA hoàn toàn (>= 2 chữ)."""
    # Kiểm tra từ liền trước
    k = start - 1
    while k >= 0 and text[k] in " \t":
        k -= 1
    if k >= 0 and text[k].isalpha():
        w_end = k + 1
        while k >= 0 and text[k].isalpha():
            k -= 1
        prev_w = text[k + 1:w_end]
        if len(prev_w) >= 2 and prev_w.isupper():
            return True
    # Kiểm tra từ liền sau
    j = end
    n = len(text)
    while j < n and text[j] in " \t":
        j += 1
    if j < n and text[j].isalpha():
        w_start = j
        while j < n and text[j].isalpha():
            j += 1
        next_w = text[w_start:j]
        if len(next_w) >= 2 and next_w.isupper():
            return True
    return False

def _line_is_all_caps_heading(text: str, pos: int) -> bool:
    """Trả True nếu vị trí `pos` nằm trên một dòng tiêu đề viết IN HOA toàn bộ (>= 3 từ hoa)."""
    ls = text.rfind("\n", 0, pos) + 1
    le = text.find("\n", pos)
    if le == -1:
        le = len(text)
    line = text[ls:le].strip()
    words = _LATIN_WORD_RE.findall(line)
    if len(words) < 3:
        return False
    upper_words = sum(1 for w in words if w.isupper())
    return upper_words == len(words)

def find_improper_abbreviations(
    text: str | None,
    *,
    preserve_source: str | None = None,
    max_items: int = 8,
) -> list[str]:
    """Phát hiện các từ viết tắt tùy tiện/không chuẩn mực trong bản biên soạn tiếng Việt (BUG-085).

    Bao gồm 4 lớp:
    1. Mẫu viết tắt báo chí/hành chính/chức danh rút gọn: `SN 1980`, `Công ty CP`,
       `H.Long Thành`/`Q.1`/`P.Bến Nghé`/`Tp Hà Nội`, `GS`/`PGS`/`TS`/`ThS`/`BS`/`KS` trước tên riêng,
       `ĐH ...`/`BV ...`, `vd:`.
    2. Viết tắt chính trị/quốc gia/tổ chức tiếng Việt phi chuẩn (kể cả khi bản gốc viết tắt):
       `VN`, `TQ`, `CS`, `CSVN`, `ĐCSVN`, `ĐCSTQ`, `XHCN`, `CHXHCNVN`, `TW`, `TƯ`, `BCH`, `BCT`, `TBT`,
       `ĐBQH`, `HĐQT`, `HĐND`, `MTTQ`, `UBKT`, `CQĐT`, `VKSND`, `TAND`, `CAND`, `QĐND`, `NXB`, `HTX`,
       `XSKT`, `TNTP`, `CTCP`, `GD&TĐ`, `GD&ĐT`, `KH&CN`, `BĐS`, `ATGT`, `PCCC`, `TPHCM`...
       (Nhóm tổ chức/chính trị dài như `ĐCSTQ`, `HĐQT`, `BCH`... được miễn nếu đã giải nghĩa đầy đủ
       lần đầu ngay trong bản biên soạn dạng `Tên đầy đủ (VIẾT TẮT)`.)
    3. Viết tắt khẩu ngữ/tin nhắn: `ko`, `đc`, `dc`, `cty`, `sđt`, `mng`, `mn`, `ngta`, `đ/c`, `đ/v`...
    4. Từ viết tắt IN HOA mới do AI tự tạo ra mà KHÔNG có trong văn bản gốc (`preserve_source`)
       và không được giải nghĩa trong bản biên soạn (tránh AI tự viết tắt để nén dưới 70%).

    Bỏ qua URL/email, số hiệu văn bản (`238/2019/EIB/NQ-HĐQT`), số La Mã, tên đệm nước ngoài
    (`Tibor P. Nagy Jr.`, `Washington, D.C.`), và viết tắt quốc tế/chuẩn thông dụng (`USD`, `GDP`,
    `EU`, `FBI`, `WHO`, `CEO`, `MRI`, `CT`, `TP.HCM`, `Công ty TNHH`...).
    """
    s = nfc(text)
    if not s:
        return []

    skip_spans: list[tuple[int, int]] = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(s)]
    skip_spans.extend((m.start(), m.end()) for m in _DOC_CODE_SPAN_RE.finditer(s))

    defined_abbrs: set[str] = set()
    for m in _DEFINED_ABBREV_PAREN_RE.finditer(s):
        defined_abbrs.add(m.group(2))

    hits: list[str] = []
    seen: set[str] = set()

    def _add(tok: str, hint: str, start: int, end: int) -> None:
        if len(hits) >= max_items:
            return
        key = tok.lower()
        if key in seen:
            return
        seen.add(key)
        ctx_left = max(0, start - 16)
        ctx_right = min(len(s), end + 16)
        snippet = re.sub(r"\s+", " ", s[ctx_left:ctx_right]).strip()
        hits.append(f"'{tok}' ({hint}, trong «{snippet}»)")

    # 1. Các mẫu viết tắt báo chí / hành chính / chức danh rút gọn
    for m in _SN_YEAR_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(0), "viết đầy đủ 'sinh năm ...'", m.start(), m.end())
    for m in _CONG_TY_CP_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(0), "viết đầy đủ 'Công ty Cổ phần'", m.start(), m.end())
    for m in _ADMIN_PREFIX_ABBREV_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), skip_spans):
            continue
        if m.group("hq") is not None:
            target = m.group("hq_target") or ""
            # Chống báo nhầm tên đệm người nước ngoài kiểu `Tibor P. Nagy Jr.`
            if not target.isdigit():
                if m.group("hq_sp") and _preceded_by_capitalized_word(s, m.start()):
                    continue
                target_words = target.split()
                if not any(_has_vietnamese_diacritic(w) for w in target_words) and not all(
                    _is_vietnamese_syllable(w) for w in target_words
                ):
                    continue
        _add(m.group(0), "viết đầy đủ đơn vị hành chính (huyện/quận/phường/thành phố...)", m.start(), m.end())
    for m in _TITLE_DOT_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(0), "viết đầy đủ học hàm/học vị/chức danh", m.start(), m.end())
    for m in _TITLE_BARE_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(1), "viết đầy đủ học hàm/học vị/chức danh", m.start(), m.end())
    for m in _ORG_PREFIX_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            full_org = "Đại học" if m.group(1) == "ĐH" else "Bệnh viện"
            _add(m.group(0), f"viết đầy đủ '{full_org} ...'", m.start(), m.end())
    for m in _TU_TRUNG_UONG_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), skip_spans):
            continue
        if "TƯ" in defined_abbrs:
            continue
        # Bỏ qua nếu `TƯ` nằm trong cụm/tiêu đề viết IN HOA tiếng Việt (vd `TƯ VẤN VIÊN`, `ĐẦU TƯ CÔNG`, `KINH TẾ TƯ NHÂN`)
        if _line_is_all_caps_heading(s, m.start()) or _adjacent_to_all_caps_word(s, m.start(), m.end()):
            continue
        _add("TƯ", "viết đầy đủ 'Trung ương'", m.start(), m.end())
    for m in _VD_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(0), "viết đầy đủ 'ví dụ'", m.start(), m.end())

    if len(hits) >= max_items:
        return hits

    # 2. Viết tắt chính trị / quốc gia / tổ chức tiếng Việt & viết tắt IN HOA mới AI tự tạo
    src_n = nfc(preserve_source) if preserve_source else ""
    src_tokens_lower = {m.group(0).lower() for m in _LATIN_WORD_RE.finditer(src_n)} if src_n else set()
    for m in _UPPER_ABBREV_TOKEN_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), skip_spans):
            continue
        tok = m.group(1)
        if tok in _STRICT_IMPROPER_VI_ABBREVS:
            if tok == "CS":
                # Tránh báo nhầm `Computer Science (CS)` hoặc `CS:GO`
                if re.search(r"Computer\s+Science\s*\(\s*CS\s*\)", s, re.IGNORECASE):
                    continue
                if s[m.end():m.end() + 3].upper() == ":GO":
                    continue
            _add(tok, f"viết đầy đủ '{_STRICT_IMPROPER_VI_ABBREVS[tok]}'", m.start(), m.end())
        elif tok in _CONTEXT_IMPROPER_VI_ABBREVS:
            if tok not in defined_abbrs:
                _add(tok, f"viết đầy đủ '{_CONTEXT_IMPROPER_VI_ABBREVS[tok]}'", m.start(), m.end())
        elif src_n:
            # Lớp 4: Từ viết tắt IN HOA mới hoàn toàn không có trong văn bản gốc và chưa giải nghĩa
            if _ROMAN_RE.match(tok) or tok in _ALLOWED_UNIVERSAL_UPPER_ABBREVS or tok in defined_abbrs:
                continue
            if tok.lower() in src_tokens_lower or tok in src_n:
                continue
            if _is_vietnamese_syllable(tok) and (_has_vietnamese_diacritic(tok) or _line_is_all_caps_heading(s, m.start())):
                continue
            if _line_is_all_caps_heading(s, m.start()):
                continue
            _add(tok, "tự ý viết tắt không có trong văn bản gốc, cần viết đầy đủ", m.start(), m.end())
        if len(hits) >= max_items:
            return hits

    # 3. Viết tắt khẩu ngữ / tin nhắn / gạch chéo phi chuẩn
    for m in _SLANG_SLASH_ABBREV_RE.finditer(s):
        if not _overlaps_spans(m.start(), m.end(), skip_spans):
            _add(m.group(0), "không viết tắt tùy tiện", m.start(), m.end())
            if len(hits) >= max_items:
                return hits

    for m in _LATIN_WORD_RE.finditer(s):
        if _overlaps_spans(m.start(), m.end(), skip_spans):
            continue
        w = m.group(0)
        wl = w.lower()
        if wl in _SLANG_VI_ABBREVS and not w.isupper():
            _add(w, f"viết đầy đủ '{_SLANG_VI_ABBREVS[wl]}'", m.start(), m.end())
        elif w in _SLANG_LOWER_ONLY_ABBREVS:
            _add(w, f"viết đầy đủ '{_SLANG_LOWER_ONLY_ABBREVS[w]}'", m.start(), m.end())
        if len(hits) >= max_items:
            return hits

    return hits


_OCR_NUMBER_INTRO_WORDS = frozenset({
    "điều", "khoản", "mục", "phần", "chương", "bài", "tiết", "tập", "quyển",
    "lớp", "quận", "phường", "tầng", "phòng", "tổ", "đội", "cấp", "bước",
    "hình", "bảng", "biểu", "mẫu", "loại", "hạng", "giờ", "phút", "giây",
})
_OCR_COUNTABLE_LEAD_WORDS = frozenset({
    # Tiêu đề danh sách / đơn vị đếm phổ biến có thể viết hoa ở đầu câu/tiêu đề ("5 Bước...", "10 Điều...", "24 Đại đội...")
    "cách", "bước", "điều", "lý", "nguyên", "thói", "giải", "nhiệm", "mục", "bài",
    "nội", "nhóm", "loại", "yếu", "quy", "tiêu", "vấn", "lời", "mẹo", "bí",
    "chiến", "phương", "hình", "đặc", "dấu", "tác", "lợi", "hậu", "nguy", "điểm",
    "câu", "từ", "chữ", "sự", "kỹ", "thủ", "kinh", "phép", "luật", "quyền",
    "nghĩa", "trách", "tính", "nhân", "người", "nước", "quốc", "tỉnh", "thành",
    "huyện", "xã", "bộ", "sở", "ban", "ngành", "cục", "vụ", "viện", "trung",
    "ủy", "đảng", "công", "tập", "ngân", "bệnh", "trường", "đại", "tiểu", "sư",
    "quân", "nghị", "thông", "quyết", "chỉ", "pháp", "hiến", "khoản", "phần",
    "chương", "tháng", "ngày", "năm", "giờ", "phút", "giây", "lần", "triệu",
    "tỷ", "tỉ", "nghìn", "ngàn", "trăm", "chục", "tấn", "tạ", "yến", "lít",
    "mét", "usd", "vnd", "eur", "gbp", "jpy", "cny",
})
_OCR_LEADING_PAGE_RE = re.compile(
    r'(?P<sep>^|\n|[.!?…]["”’\')\]]*\s+)(?P<num>\d{1,3})[ \t]+(?P<nxt>[A-ZÀ-ỸĐ][^\s.,;:!?()\[\]"\'“”‘’]*|[a-zđ]\))',
    re.UNICODE,
)
_OCR_DOT_PAGE_RE = re.compile(
    r'(?<!\d)(?:(?P<pre>\d{3,4})\.|(?P<ell>\.{3}|…))(?P<pg>\d{1,4})(?=\s|$|[.,;:!?])'
)
_OCR_PUNCT_DIGIT_RE = re.compile(
    r'(?P<pre>[^\d\s])(?P<p>[”’",;])(?P<d>\d{1,3})(?=\s|$|[.,;:!?])'
)
_VI_UPPER_CLASS = (
    "A-ZÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬĐÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊ"
    "ÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴ"
)
_VI_LOWER_CLASS = (
    "a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩị"
    "òóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ"
)
_OCR_DIGIT_LOWER_UNIT_WORDS = frozenset({
    "tỷ", "tỉ", "triệu", "nghìn", "ngàn", "trăm", "tấn", "tạ", "yến", "mét",
    "lít", "giờ", "phút", "giây", "ngày", "tháng", "năm", "đồng", "tuổi",
    "lần", "bộ", "độ", "tầng", "lớp", "mẫu", "sào", "héc", "điểm", "mục",
})
# Nhóm 7 (BUG-137): Tiêu đề đầu trang sách in OCR chen vào câu (cả dính chữ lẫn sau dấu cách)
# Dùng đúng lớp ký tự IN HOA / chữ thường tiếng Việt tường minh (tránh dải `À-Ỹ` chứa lẫn cả chữ thường).
# 7a: Dạng cấu trúc `Chương/Phần/Mục/Bài/Tiết/Phụ lục + số/La Mã : <>=2 từ IN HOA>` kết thúc bằng `...`/`…`
#     HOẶC dính liền không khoảng trắng sau chữ thường/chữ số/dấu `,`/`;`/`”`/`’`/`"`/`)`/`]` (`sựChương 2: NGHIÊN CỨU...`)
_OCR_STRUCT_RUNNING_HEADER_RE = re.compile(
    rf'(?P<glued>[{_VI_LOWER_CLASS}0-9,;”’")\]]+)?'
    rf'(?P<hdr>(?:Chương|CHƯƠNG|Phần|PHẦN|Mục|MỤC|Bài|BÀI|Tiết|TIẾT|Phụ[ \t]+lục|PHỤ[ \t]+LỤC)'
    rf'[ \t]+(?:\d{{1,3}}|[IVXLCDM]{{1,6}})[ \t]*:[ \t]*'
    rf'[{_VI_UPPER_CLASS}]{{2,}}(?:[ \t,;\-–—/()""“”]+(?:[{_VI_UPPER_CLASS}]{{1,}}|\d{{1,4}})){{1,}}'
    rf'(?:[ \t]*(?:\.{{3}}|…))?)',
    re.UNICODE,
)
# 7b: Cụm >= 4 từ viết IN HOA hoàn toàn liên tiếp trên cùng 1 dòng kết thúc bằng `...`/`…`
#     (`TĂNG CƯỜNG CÔNG TÁC XÂY DỰNG ĐẢNG TRONG CÔNG AN NHÂN DÂN...`, `NÂNG CAO TÍNH LÝ LUẬN, ...`)
_OCR_CAPS_ELLIPSIS_HEADER_RE = re.compile(
    rf'(?P<hdr>[{_VI_UPPER_CLASS}]{{2,}}(?:[ \t,;\-–—/()""“”]+(?:[{_VI_UPPER_CLASS}]{{1,}}|\d{{1,4}})){{3,}}'
    rf'[ \t]*(?:\.{{3}}|…))',
    re.UNICODE,
)


def find_ocr_glued_noise(text: str | None, *, max_items: int = 10) -> list[str]:
    """Phát hiện các cụm nhiễu sách in/OCR độ tin cậy cao trong văn bản trích chọn.

    Gồm 7 nhóm (giữ tỷ lệ báo nhầm ~0% với mã kỹ thuật/tiêu đề đếm số như `Covid19`, `UBTVQH13`, `m2`, `32a`,
    `17ha`, `ThS`, `100.000`, `5 Bước...`, `10 Điều...`, `28 năm...`):
    1. Từ tiếng Việt có dấu (`à-ỹ`, `đĐ`) dính liền 1..4 chữ số ở cuối (`đã69`, `đạo71`, `địch1`, `TUẤN716`),
       hoặc số trang `2..999` dính liền đầu từ thường tiếng Việt có dấu (`150đã`, `195đấu`, `238một`, `213chúng`),
       loại trừ handle/URL (`@hùng99`, `#việt2025`), mã có `/` hoặc `-` (`số15/2020`, `ngày12/5`),
       số thập phân (`mức12.5`), đơn vị đo/đếm (`50tỷ`, `100triệu`) và danh từ dẫn số thông dụng (`điều14`, `năm1953`...).
    2. Từ kết thúc chữ thường hoặc 1..4 chữ số dính liền cụm IN HOA đầu trang sách in có >= 2 từ IN HOA liên tiếp
       (`tácKỶ YẾU`, `239KỶ YẾU`, `2021MỘT SỐ`).
    3. Dòng chỉ chứa duy nhất 1..4 chữ số trang đứng lẻ (`87`, `117`, `300`; bỏ qua năm 4 chữ số `1800..2199`).
    4. Số trang đứng lẻ `2..999` ngay đầu dòng hoặc ngay sau dấu kết câu trước từ viết Hoa / mục `a)`..`z)`
       (`87 Trải`, `85 Chúng`, `143 b)`, `706 NÂNG`), loại trừ danh từ đếm/tiêu đề (`5 Bước`, `10 Điều`, `200 USD`)
       và viết tắt trước dấu chấm (`tr. 501`).
    5. Số trang dính sát sau dấu chấm của năm/số 3–4 chữ số hoặc dấu ba chấm (`2013.79`, `501.55`, `...710`),
       bảo toàn số ngăn hàng nghìn (`100.000`, `1.000`) và địa chỉ IP/phiên bản (`192.168.1.1`).
    6. Số chú thích/số trang dính sát sau dấu ngoặc kép đóng (`”1`, `”2`, `’1`, `"1`) hoặc sau dấu phẩy/chấm phẩy
       giữa 2 từ thường (`chủ quan,7 luôn`, `công dân;11 giải thích`), bảo toàn số thập phân/liệt kê (`18,5`, `Điều 1,2`).
    7. Tiêu đề đầu trang sách in OCR chen vào câu (`BUG-137`): dạng cấu trúc `Chương/Phần/Mục/Bài/Tiết/Phụ lục + số/La Mã: <IN HOA>...`
       (khi dính liền từ trước hoặc kết thúc `...`/`…`) và cụm `>= 4` từ IN HOA hoàn toàn kết thúc `...`/`…`
       (`TĂNG CƯỜNG CÔNG TÁC XÂY DỰNG ĐẢNG...`, `NÂNG CAO TÍNH LÝ LUẬN...`), bảo toàn đề mục thật không dính và không có `...`.
    """
    s = nfc(text)
    if not s:
        return []
    n = len(s)
    hits: list[str] = []
    seen: set[str] = set()

    def _push(label: str) -> None:
        if label and label not in seen and len(hits) < max_items:
            seen.add(label)
            hits.append(label)

    # Nhóm 3: dòng chỉ chứa duy nhất số trang đứng lẻ ("87", "117", "300")
    for ln in s.splitlines():
        st_ln = ln.strip()
        if st_ln.isdecimal() and 1 <= len(st_ln) <= 4:
            if not (len(st_ln) == 4 and 1800 <= int(st_ln) <= 2199):
                _push(st_ln)
                if len(hits) >= max_items:
                    return hits

    # Nhóm 4: số trang đứng lẻ ngay đầu dòng / ngay sau dấu kết câu trước từ viết Hoa hoặc mục a)/b)
    for m in _OCR_LEADING_PAGE_RE.finditer(s):
        if len(hits) >= max_items:
            return hits
        num_s = m.group("num")
        num_v = int(num_s)
        if num_v < 2:
            continue
        sep = m.group("sep")
        if sep and sep[0] == ".":
            dot_idx = m.start()
            if dot_idx > 0 and s[dot_idx - 1] != "." and _no_split_after_dot(s, 0, dot_idx):
                continue
        nxt = m.group("nxt")
        nxt_key = nxt.rstrip(".").lower()
        if nxt_key in _OCR_COUNTABLE_LEAD_WORDS:
            continue
        _push(f"{num_s} {nxt}")

    # Nhóm 5: số trang dính sát sau dấu chấm của số 3..4 chữ số hoặc dấu ba chấm ("2013.79", "501.55", "...710")
    for m in _OCR_DOT_PAGE_RE.finditer(s):
        if len(hits) >= max_items:
            return hits
        pre = m.group("pre")
        pg = m.group("pg")
        if pre is not None:
            if len(pre) == 3 and len(pg) == 3:
                continue  # bảo toàn số hàng trăm nghìn như 100.000, 250.000
            if m.start() > 0 and s[m.start() - 1] == ".":
                continue  # bỏ qua chuỗi IP / số phiên bản
            if m.end() + 1 < n and s[m.end()] == "." and s[m.end() + 1].isdecimal():
                continue
        _push(m.group(0))

    # Nhóm 6: số chú thích/số trang dính ngay sau dấu ngoặc kép đóng (”1, ”2) hoặc dấu phẩy/chấm phẩy giữa câu (,7, ;11)
    for m in _OCR_PUNCT_DIGIT_RE.finditer(s):
        if len(hits) >= max_items:
            return hits
        pre = m.group("pre")
        p = m.group("p")
        d_str = m.group("d")
        if p in ("”", "’"):
            _push(f"{p}{d_str}")
        elif p == '"':
            if pre.isalpha() or pre in ".!?…":
                _push(f"{p}{d_str}")
        elif p in (",", ";"):
            tail = s[m.end():]
            if pre.islower() and re.match(r"^[ \t]+[a-zà-ỹđ]", tail):
                _push(f"{p}{d_str}")

    # Nhóm 7 (BUG-137): Tiêu đề đầu trang sách in OCR chen giữa câu (dạng `Chương 2: NGHIÊN CỨU...` hoặc >= 4 từ IN HOA kết thúc `...`)
    covered_header_spans: list[tuple[int, int]] = []
    for m in _OCR_STRUCT_RUNNING_HEADER_RE.finditer(s):
        if len(hits) >= max_items:
            return hits
        hdr = m.group("hdr")
        hdr_start = m.start("hdr")
        hdr_end = m.end("hdr")
        # Xác minh 100% các từ chữ cái sau dấu `:` đều viết IN HOA hoàn toàn và có >= 2 từ IN HOA
        after_colon = hdr.split(":", 1)[1]
        after_words = _LATIN_WORD_RE.findall(after_colon)
        if len(after_words) < 2 or not all(w.isupper() for w in after_words):
            continue
        if hdr_end < n and s[hdr_end].islower():
            continue
        glued_raw = m.group("glued") or ""
        glued_ch = glued_raw[-1] if glued_raw else ""
        is_glued = bool(glued_ch and (glued_ch.islower() or glued_ch.isdecimal() or glued_ch in ',;”’")]'))
        if not is_glued and hdr_start > 0 and s[hdr_start - 1].isalnum():
            continue
        if is_glued or hdr.endswith("...") or hdr.endswith("…"):
            # Lấy trọn từ dính liền phía trước (vd `sựChương 2: NGHIÊN CỨU...`) để thông báo dễ đọc
            lbl_start = hdr_start
            if is_glued and glued_ch.isalnum():
                k = hdr_start - 1
                while k >= 0 and s[k].isalnum():
                    k -= 1
                lbl_start = k + 1
            elif is_glued:
                lbl_start = hdr_start - 1
            covered_header_spans.append((lbl_start, hdr_end))
            snippet = s[lbl_start:hdr_end].strip()
            _push(snippet[:64] + ("…" if len(snippet) > 64 else ""))

    for m in _OCR_CAPS_ELLIPSIS_HEADER_RE.finditer(s):
        if len(hits) >= max_items:
            return hits
        if _overlaps_spans(m.start(), m.end(), covered_header_spans):
            continue
        if m.start() > 0 and s[m.start() - 1].isupper():
            continue
        hdr = m.group("hdr")
        hdr_words = _LATIN_WORD_RE.findall(hdr)
        if len(hdr_words) < 4 or not all(w.isupper() for w in hdr_words):
            continue
        lbl_start = m.start()
        if lbl_start > 0 and s[lbl_start - 1].isalnum():
            k = lbl_start - 1
            while k >= 0 and s[k].isalnum():
                k -= 1
            lbl_start = k + 1
        covered_header_spans.append((lbl_start, m.end()))
        snippet = s[lbl_start:m.end()].strip()
        _push(snippet[:64] + ("…" if len(snippet) > 64 else ""))

    i = 0
    while i < n and len(hits) < max_items:
        while i < n and not s[i].isalnum():
            i += 1
        if i >= n:
            break
        start = i
        while i < n and s[i].isalnum():
            i += 1
        end = i
        if _overlaps_spans(start, end, covered_header_spans):
            continue
        if start > 0 and s[start - 1] in "@#/":
            continue
        if end < n and s[end] == "@":
            continue
        tok = s[start:end]
        cuts = [p for p in range(start + 1, end) if is_word_boundary_at(s, p)]
        if not cuts:
            continue

        # Nhóm 1a: từ tiếng Việt có dấu + 1..4 chữ số cuối token
        if len(cuts) == 1:
            cut = cuts[0]
            a_part = s[start:cut]
            d_part = s[cut:end]
            if (
                a_part.isalpha()
                and d_part.isdecimal()
                and 1 <= len(d_part) <= 4
                and any(ord(c) > 127 for c in a_part)
            ):
                if end < n and s[end] in "/-":
                    continue
                if end + 1 < n and s[end] == "." and s[end + 1].isdecimal():
                    continue
                al = a_part.lower()
                d_val = int(d_part)
                if al in _OCR_NUMBER_INTRO_WORDS:
                    continue
                if al == "năm" and 1000 <= d_val <= 2199:
                    continue
                if al == "ngày" and 1 <= d_val <= 31:
                    continue
                if al == "tháng" and 1 <= d_val <= 12:
                    continue
                _push(tok)
                continue

            # Nhóm 1b: số trang 2..999 dính liền đầu từ chữ thường tiếng Việt có dấu (`150đã`, `195đấu`, `238một`, `213chúng`)
            d_head = s[start:cut]
            a_tail = s[cut:end]
            if (
                d_head.isdecimal()
                and 1 <= len(d_head) <= 3
                and 2 <= int(d_head) <= 999
                and a_tail.isalpha()
                and len(a_tail) >= 2
                and a_tail.islower()
                and any(ord(c) > 127 for c in a_tail)
                and a_tail not in _OCR_DIGIT_LOWER_UNIT_WORDS
            ):
                if start > 0 and s[start - 1] in "/-.":
                    continue
                _push(tok)
                continue

        # Nhóm 2: chữ thường hoặc 1..4 chữ số dính liền tiêu đề đầu trang IN HOA (>= 2 từ IN HOA liên tiếp)
        for cut in cuts:
            if (s[cut - 1].islower() or s[cut - 1].isdecimal()) and s[cut].isupper():
                nxt_caps = _next_all_caps_word(s, end)
                if nxt_caps:
                    _push(f"{tok} {nxt_caps}")
                    break

    return hits


_CRITICAL_ONEWAY_PREFIX_EXCLUSION_RE = re.compile(
    r"(?<![0-9A-Za-zÀ-ỹđĐ])tuyên\s+truyền\s+$",
    re.IGNORECASE | re.UNICODE,
)

_NON_CRITICAL_ONEWAY_PREFIX_RE = re.compile(
    r"(?<![0-9A-Za-zÀ-ỹđĐ])(?:van|đường|dòng\s+điện|dòng|tín\s+hiệu|tương\s+tác|giao\s+thông|giao\s+tiếp|"
    r"thông\s+tin|tiếp\s+nhận|âm\s+thanh|sóng|cửa|kính|vé|chuyến|phản\s+ứng|truyền|"
    r"luồng|kênh|mạch|mối\s+quan\s+hệ)\s+$",
    re.IGNORECASE | re.UNICODE,
)

_CRITICAL_MODIFIER_PATTERN = (
    r"(?:một\s+chiều|phiến\s+diện|vô\s+căn\s+cứ|chủ\s+quan|ác\s+ý|lệch\s+lạc)"
)

_CRITICAL_FRAMING_RE = re.compile(
    r"(?<![0-9A-Za-zÀ-ỹđĐ])(?:"
    rf"luận\s+điệu(?:\s+(?:(?:xuyên\s+tạc|quy\s+chụp|quy\s+kết|gán\s+ghép|bóp\s+méo|bôi\s+nhọ)(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN}|kích\s+động|chống\s+chế\s+độ|chống\s+phá))?|"
    rf"xuyên\s+tạc(?:\s+{_CRITICAL_MODIFIER_PATTERN})?(?:\s+rằng)?|"
    rf"quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    rf"quy\s+kết(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    rf"cáo\s+buộc\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"gán\s+ghép(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    rf"phủ\s+nhận\s+{_CRITICAL_MODIFIER_PATTERN}|"
    rf"suy\s+diễn\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"lập\s+luận\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"góc\s+nhìn\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"bình\s+luận\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"bàn\s+luận\s+{_CRITICAL_MODIFIER_PATTERN}|"
    rf"(?:nhận\s+định|đánh\s+giá|nhận\s+xét|phán\s+xét)\s+(?:quy\s+chụp(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|{_CRITICAL_MODIFIER_PATTERN})|"
    rf"bóp\s+méo(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    rf"bôi\s+nhọ(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    rf"cổ\s+súy(?:\s+{_CRITICAL_MODIFIER_PATTERN})?|"
    r"kích\s+động|"
    r"vô\s+căn\s+cứ|"
    r"phiến\s+diện|"
    r"một\s+chiều|"
    r"lệch\s+lạc|"
    r"chống\s+chế\s+độ|"
    r"chống\s+phá"
    r")(?![0-9A-Za-zÀ-ỹđĐ])",
    re.IGNORECASE | re.UNICODE,
)

_CRITICAL_ROOT_KEYS: tuple[str, ...] = (
    "xuyên tạc",
    "quy chụp",
    "quy kết",
    "gán ghép",
    "bóp méo",
    "luận điệu",
    "cổ súy",
    "kích động",
    "vô căn cứ",
    "phiến diện",
    "một chiều",
    "bôi nhọ",
    "lệch lạc",
    "chủ quan",
    "ác ý",
    "chống chế độ",
    "chống phá",
)
_CRITICAL_ROOT_RES: dict[str, re.Pattern[str]] = {
    key: re.compile(
        r"(?<![0-9A-Za-zÀ-ỹđĐ])" + re.escape(key).replace(r"\ ", r"\s+") + r"(?![0-9A-Za-zÀ-ỹđĐ])",
        re.IGNORECASE | re.UNICODE,
    )
    for key in _CRITICAL_ROOT_KEYS
}


def _critical_framing_roots(phrase_low: str) -> list[str]:
    roots = [root for root in _CRITICAL_ROOT_KEYS if root in phrase_low]
    return roots or [phrase_low]


def _is_non_critical_oneway(full_text: str, start_idx: int, norm_hit: str) -> bool:
    if norm_hit != "một chiều":
        return False
    prefix = full_text[max(0, start_idx - 40):start_idx]
    if _CRITICAL_ONEWAY_PREFIX_EXCLUSION_RE.search(prefix):
        return False
    return bool(_NON_CRITICAL_ONEWAY_PREFIX_RE.search(prefix))


def find_excessive_critical_framing(
    text: str,
    *,
    preserve_source: str | None = None,
    max_allowed: int = 2,
) -> dict:
    """Phát hiện bản biên soạn lạm dụng/nhồi lặp dày đặc cụm từ phê phán ngoài văn bản gốc
    (`> max_allowed`, mặc định `>= 3` lần) hoặc đặt cụm từ phê phán nặng ngay ở dòng tiêu đề.

    Tự động trừ số lần cụm từ gốc vốn đã có mặt trong `preserve_source` để tuyệt đối KHÔNG
    báo nhầm trên các bài chính luận chính thống đấu tranh phản bác quan điểm sai trái (Nhóm 2),
    đồng thời loại trừ cụm vật lý/kỹ thuật (`van một chiều`, `tín hiệu một chiều`, `dòng điện một chiều`...)
    và dòng dẫn kết thúc bằng dấu hai chấm (`:`).
    """
    eff_max = max(0, int(max_allowed))
    s = nfc(str(text or "")).strip()
    if not s:
        return {
            "excessive": False,
            "total_added": 0,
            "max_allowed": eff_max,
            "added_hits": [],
            "title_hits": [],
        }

    src_low = nfc(str(preserve_source or "")).lower()
    src_root_counts: dict[str, int] = {}
    if src_low:
        for root, pat in _CRITICAL_ROOT_RES.items():
            if root == "một chiều":
                cnt = sum(
                    1
                    for m in pat.finditer(src_low)
                    if not _is_non_critical_oneway(src_low, m.start(), root)
                )
            else:
                cnt = len(pat.findall(src_low))
            if cnt > 0:
                src_root_counts[root] = cnt

    added_hits: list[str] = []
    used_root_counts: dict[str, int] = {}
    for m in _CRITICAL_FRAMING_RE.finditer(s):
        norm_hit = re.sub(r"\s+", " ", m.group(0).strip().lower())
        if _is_non_critical_oneway(s, m.start(), norm_hit):
            continue
        roots = _critical_framing_roots(norm_hit)
        is_added = False
        for root in roots:
            used_root_counts[root] = used_root_counts.get(root, 0) + 1
            if used_root_counts[root] > src_root_counts.get(root, 0):
                is_added = True
        if is_added:
            added_hits.append(norm_hit)

    # Kiểm tra riêng dòng tiêu đề độc lập (nếu có >= 2 dòng, dòng đầu ngắn không kết thúc bằng dấu kết câu hoặc `:`)
    title_hits: list[str] = []
    non_empty_lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(non_empty_lines) >= 2:
        first_ln = non_empty_lines[0]
        if (
            len(first_ln.split()) <= 25
            and not first_ln.rstrip().endswith((".", "!", "?", ";", ":"))
            and not first_ln.startswith(("-", "•", "*", "–", "—"))
        ):
            for m in _CRITICAL_FRAMING_RE.finditer(first_ln):
                norm_hit = re.sub(r"\s+", " ", m.group(0).strip().lower())
                if _is_non_critical_oneway(first_ln, m.start(), norm_hit):
                    continue
                roots = _critical_framing_roots(norm_hit)
                if any(src_root_counts.get(root, 0) == 0 for root in roots):
                    title_hits.append(norm_hit)

    total_added = len(added_hits)
    excessive = (total_added > eff_max) or bool(title_hits)
    return {
        "excessive": excessive,
        "total_added": total_added,
        "max_allowed": eff_max,
        "added_hits": added_hits,
        "title_hits": title_hits,
    }
