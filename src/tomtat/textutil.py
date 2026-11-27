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
