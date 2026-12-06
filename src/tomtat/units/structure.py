"""Nhận diện đề mục phần, chuỗi đánh số có thứ tự và bổ sung đề mục cha cho bản trích chọn."""
from __future__ import annotations

from collections import Counter
import re
import unicodedata

from ..textutil import count_words, nfc
from .core import normalize_selections


_HEADING_KEYWORD_RE = re.compile(
    r"^(chương|phần|mục|điều|khoản|bước|bài|tiết|phụ\s+lục)\s+(\d+(?:\.\d+)*|[IVXLCDM]+)\b",
    re.IGNORECASE,
)
_HEADING_ROMAN_RE = re.compile(r"^([IVXLCDM]{1,6})([\.\)\:])\s+\S")
_HEADING_ARABIC_RE = re.compile(r"^(\d+)((?:\.\d+)*)([\.\)\:])(?:\s+\S|(?=[A-ZÀ-ỸĐ]))")
_HEADING_ALPHA_RE = re.compile(r"^[a-zA-Z][\.\)]\s+\S")
_HEADING_MAX_WORDS = 25

_INLINE_ARABIC_RE = re.compile(r"^(\d{1,2})(?!\.\d)([\.\)\:])(?:\s+\S|(?=[A-ZÀ-ỸĐ])|$)")
_INLINE_ROMAN_RE = re.compile(r"^([IVXLCDM]{1,5})([\.\)\:])(?:\s+\S|$)")
_INLINE_KEYWORD_RE = re.compile(
    r"^(?:[-–—+•·]\s*)?(chương|phần|mục|điều|khoản|bước|bài|tiết|phụ\s+lục)\s+(\d{1,2}|[IVXLCDM]{1,5})\b(?:\s*[\.\:\)\-–—]|\s+\S|$)",
    re.IGNORECASE,
)
_KEYWORD_LEVEL_MAP = {
    "chương": 1,
    "phần": 1,
    "mục": 1,
    "điều": 1,
    "bài": 1,
    "phụ lục": 1,
    "khoản": 2,
    "tiết": 2,
    "bước": 2,
}
_SUB_BULLET_RE = re.compile(r"^\s*[-–—•·+▪▫●○◆◇■□►▸*]\s*\S")
_DECO_STARTER_CHARS = frozenset("*#▪▫●○◆◇■□►▸»«✓✔➤➜➢")
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
_FOOTNOTE_NUM_PREFIX_RE = re.compile(r"^\d{1,2}(?:\s*,\s*\d{1,2})*\.\s*(?:\S|$)")
_FOOTNOTE_BAR_TRAIL_RE = re.compile(r"_{3,}\s*$")
_FOOTNOTE_CITATION_SIGNAL_RE = re.compile(
    r"(?:\b(?:Sđd|Tlđd)\b|"
    r"\bNxb\.?\s+[A-ZÀ-ỸĐ]|"
    r"(?:,\s*|\s+)tr\.\s*\d+|"
    r",\s*t\.\s*(?:\d+|[IVXLCDM]+)\b)",
    re.IGNORECASE,
)
_FOOTNOTE_XEM_PREFIX_RE = re.compile(r"^\d{1,2}(?:\s*,\s*\d{1,2})*\.\s+Xem\s+[A-ZÀ-ỸĐ]")
_FOOTNOTE_BIBLIO_COLON_RE = re.compile(
    r"^\d{1,2}(?:\s*,\s*\d{1,2})*\.\s+[^:]{2,70}:\s+.{2,120},\s*(?:số\s+\d+|năm\s+\d{4}|\d{4}\s*[,.])",
    re.IGNORECASE,
)


def _is_footnote_citation_unit(text: str, prev_text: str = "") -> bool:
    """Nhận diện đơn vị chú thích cuối trang đánh số (`1. Viện Ngôn ngữ học..., Nxb. ..., tr. 501`,
    `2. Hồ Chí Minh: Toàn tập, Sđd, t.15, tr. 471`, `1. Xem ...`, hoặc đứng ngay sau thanh `____`)
    để tuyệt đối không nhận nhầm thành đề mục đánh số (`1.`, `2.`) trong `detect_doc_section_headings`."""
    t = _strip_leading_decorative(text)
    if not t or not _FOOTNOTE_NUM_PREFIX_RE.match(t):
        return False
    if prev_text and _FOOTNOTE_BAR_TRAIL_RE.search(prev_text):
        return True
    if _FOOTNOTE_CITATION_SIGNAL_RE.search(t):
        return True
    if _FOOTNOTE_XEM_PREFIX_RE.match(t):
        return True
    if _FOOTNOTE_BIBLIO_COLON_RE.match(t):
        return True
    return False


def _strip_leading_decorative(text: str) -> str:
    """Bỏ các emoji/ký hiệu trang trí mở đầu (vd '🌼', '📌 ', '✅ '), giữ nguyên gạch đầu dòng '-'."""
    t = nfc(text or "").strip()
    i = 0
    n = len(t)
    while i < n:
        ch = t[i]
        if ch in ("-", "–", "—", "+", "•", "·"):
            break
        cat = unicodedata.category(ch)
        if cat in ("So", "Mn", "Cf") or ch in _DECO_STARTER_CHARS:
            i += 1
            while i < n and t[i].isspace():
                i += 1
        else:
            break
    return t[i:]

def _roman_to_int(raw: str) -> int | None:
    s = (raw or "").strip().upper()
    if not s or any(ch not in _ROMAN_VALUES for ch in s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if 1 <= total <= 50 else None

def _classify_heading_unit(text: str, words: int) -> tuple[str, int] | None:
    """Phân loại 1 đơn vị câu có phải đề mục đánh số/cấu trúc độc lập hay không.

    Trả về `(family, level)` hoặc `None`.
    """
    t = _strip_leading_decorative(text)
    if not t or words <= 0 or words > _HEADING_MAX_WORDS:
        return None
    if t.endswith("."):
        return None
    if _HEADING_KEYWORD_RE.match(t):
        return ("keyword", 1)
    if _HEADING_ROMAN_RE.match(t):
        return ("roman", 1)
    m_ar = _HEADING_ARABIC_RE.match(t)
    if m_ar:
        first_num = int(m_ar.group(1))
        if 1 <= first_num <= 99:
            level = 3 if m_ar.group(2) else 2
            return ("arabic", level)
    if _HEADING_ALPHA_RE.match(t):
        return ("alpha", 4)
    return None

def _parse_numbered_item_marker(text: str, words: int) -> dict | None:
    """Nhận diện dấu đánh số đầu mục cho cả đề mục độc lập lẫn mục đánh số liền câu (vd '1. Giai đoạn sơ sinh - ...')."""
    t = _strip_leading_decorative(text)
    if not t:
        return None

    m_kw = _INLINE_KEYWORD_RE.match(t)
    if m_kw or (words <= _HEADING_MAX_WORDS and not t.endswith(".") and _HEADING_KEYWORD_RE.match(t)):
        mk = m_kw or _HEADING_KEYWORD_RE.match(t)
        assert mk is not None
        kw = re.sub(r"\s+", " ", mk.group(1).lower()).strip()
        raw_num = mk.group(2)
        if "." not in raw_num:
            num = int(raw_num) if raw_num.isdigit() else _roman_to_int(raw_num)
            if num is not None and 1 <= num <= 50:
                after_num = t[mk.end(2):].strip()
                after_punct = after_num.lstrip(".:)-–—").strip()
                return {
                    "family": "keyword",
                    "group_key": ("keyword", kw),
                    "level": _KEYWORD_LEVEL_MAP.get(kw, 1),
                    "num": num,
                    "delim": kw,
                    "label": f"{mk.group(1).strip()} {raw_num}",
                    "bare": not after_punct,
                }

    m_rm = _INLINE_ROMAN_RE.match(t)
    if m_rm:
        num = _roman_to_int(m_rm.group(1))
        if num is not None and 1 <= num <= 20:
            delim = m_rm.group(2)
            rest = t[m_rm.end():].strip()
            return {
                "family": "roman",
                "group_key": ("roman", delim),
                "level": 1,
                "num": num,
                "delim": delim,
                "label": f"{m_rm.group(1)}{delim}",
                "bare": not rest,
            }

    m_ar = _INLINE_ARABIC_RE.match(t)
    if m_ar:
        num = int(m_ar.group(1))
        if 1 <= num <= 50:
            delim = m_ar.group(2)
            rest = t[m_ar.end():].strip()
            # Cho phép '.' hoặc ')' ghép chung họ số thứ tự; tách riêng ':' nếu không dùng cùng '.'
            key_delim = "." if delim in (".", ")") else delim
            return {
                "family": "arabic",
                "group_key": ("arabic", key_delim),
                "level": 2,
                "num": num,
                "delim": delim,
                "label": f"{num}{delim}",
                "bare": not rest,
            }

    return None

def _compute_standalone_headings_and_toc(
    units: list[dict],
) -> tuple[list[tuple[str, int] | None], set[int]]:
    """Nhận diện đề mục ngắn độc lập (1 đoạn = 1 câu, <= 25 từ, không kết thúc bằng '.') và tập chỉ số TOC phẳng."""
    para_counts = Counter(u.get("para") for u in units)
    raw_info: list[tuple[str, int] | None] = []
    for idx, u in enumerate(units):
        if para_counts[u.get("para")] != 1:
            raw_info.append(None)
            continue
        txt = u.get("text") or ""
        prev_txt = (units[idx - 1].get("text") or "") if idx > 0 else ""
        if _is_footnote_citation_unit(txt, prev_txt):
            raw_info.append(None)
            continue
        w = int(u.get("words") or count_words(txt))
        raw_info.append(_classify_heading_unit(txt, w))

    # Loại trừ khối mục lục/liệt kê phẳng (>= 3 dòng đề mục cùng họ đứng liền nhau không có nội dung xen giữa)
    toc_indices: set[int] = set()
    i = 0
    n = len(raw_info)
    while i < n:
        if raw_info[i] is None:
            i += 1
            continue
        fam = raw_info[i][0]
        j = i + 1
        while j < n and raw_info[j] is not None and raw_info[j][0] == fam:
            j += 1
        if j - i >= 3:
            for k in range(i, j):
                raw_info[k] = None
                toc_indices.add(k)
        i = j

    return raw_info, toc_indices

def detect_doc_numbered_sequences(units: list[dict]) -> list[list[dict]]:
    """Nhận diện các chuỗi đề mục/mục đánh số tuần tự trong 1 văn bản (cả tiêu đề độc lập lẫn mục liền câu).

    Mỗi phần tử trả về là 1 chuỗi (nhóm) các mục có số thứ tự tăng dần (vd `1., 2., ..., 9.`),
    trong đó mỗi mục gồm:
    - `num`, `label`, `family`, `level`, `uid`, `idx`, `para`, `words`, `text`
    - `standalone`: True nếu là tiêu đề ngắn độc lập (1 đoạn = 1 đơn vị, không kết thúc bằng `.`)
    - `paired_title_uid`: id đơn vị đi liền trong cùng đoạn nếu `uid` chỉ là số trần (vd `🌼3.`)
    - `lead_words`: số từ của phần đầu mục (`uid` + `paired_title_uid` nếu có)
    - `body_uids`: danh sách `id` các đơn vị nội dung/gạch đầu dòng thuộc mục này
    """
    if not units:
        return []

    raw_standalone, toc_indices = _compute_standalone_headings_and_toc(units)
    n = len(units)

    # Phân tích marker đánh số cho từng đơn vị (bỏ qua khối TOC phẳng và chú thích cuối trang)
    parsed: list[dict | None] = [None] * n
    prev_was_footnote = False
    for idx, u in enumerate(units):
        txt = u.get("text") or ""
        prev_txt = (units[idx - 1].get("text") or "") if idx > 0 else ""
        is_fn = _is_footnote_citation_unit(txt, prev_txt) or (
            prev_was_footnote
            and units[idx - 1].get("para") == u.get("para")
            and bool(_FOOTNOTE_NUM_PREFIX_RE.match(_strip_leading_decorative(txt)))
        )
        prev_was_footnote = is_fn
        if idx in toc_indices or is_fn:
            continue
        w = int(u.get("words") or count_words(txt))
        mk = _parse_numbered_item_marker(txt, w)
        if mk is None:
            continue
        paired_uid: int | None = None
        if mk["bare"]:
            # Số thứ tự trần như "🌼3." chỉ hợp lệ khi có đơn vị nội dung ngay sau trong CÙNG đoạn
            if idx + 1 >= n or units[idx + 1].get("para") != u.get("para"):
                continue
            paired_uid = int(units[idx + 1]["id"])
        mk["idx"] = idx
        mk["uid"] = int(u["id"])
        mk["para"] = u.get("para")
        mk["words"] = w
        mk["text"] = txt
        mk["standalone"] = raw_standalone[idx] is not None
        mk["paired_title_uid"] = paired_uid
        mk["lead_words"] = w + (
            int(units[idx + 1].get("words") or count_words(units[idx + 1].get("text") or ""))
            if paired_uid is not None
            else 0
        )
        parsed[idx] = mk

    # Gộp các marker cùng group_key thành các chuỗi tăng dần liên tục (ngắt chuỗi khi reset số hoặc qua tiêu đề cấp cao hơn)
    open_groups: dict[tuple, list[dict]] = {}
    candidate_groups: list[list[dict]] = []

    for idx in range(n):
        # Tiêu đề độc lập cấp cao hơn (vd I., II., Chương 1) hoặc tiêu đề ngắn có biểu tượng chia phần -> đóng chuỗi cấp thấp hơn
        st_info = raw_standalone[idx]
        if st_info is not None:
            st_lvl = st_info[1]
            for gkey in list(open_groups.keys()):
                if open_groups[gkey] and open_groups[gkey][-1]["level"] > st_lvl:
                    candidate_groups.append(open_groups.pop(gkey))

        mk = parsed[idx]
        if mk is None:
            continue
        # Đề mục nội tuyến cấp cao hơn (vd `- Điều 14. ...` cấp 1) đóng mọi chuỗi cấp thấp hơn (vd `+ Khoản 1..6` cấp 2)
        for gkey in list(open_groups.keys()):
            if gkey != mk["group_key"] and open_groups[gkey] and open_groups[gkey][-1]["level"] > mk["level"]:
                candidate_groups.append(open_groups.pop(gkey))
        gkey = mk["group_key"]
        cur = open_groups.get(gkey)
        if cur and 1 <= (mk["num"] - cur[-1]["num"]) <= 2:
            cur.append(mk)
        else:
            if cur:
                candidate_groups.append(cur)
            open_groups[gkey] = [mk]

    for cur in open_groups.values():
        if cur:
            candidate_groups.append(cur)

    # Xác nhận chuỗi thật: >= 2 mục và (bắt đầu từ 1 hoặc có >= 3 mục tăng dần)
    confirmed_raw = [
        g for g in candidate_groups
        if len(g) >= 2 and (g[0]["num"] == 1 or len(g) >= 3)
    ]
    if not confirmed_raw:
        return []

    confirmed_raw.sort(key=lambda g: g[0]["idx"])

    # Tập các chỉ số bắt đầu mục/tiêu đề theo cấp để khoanh vùng thân bài (body_uids)
    boundary_level: dict[int, int] = {}
    for idx, st_info in enumerate(raw_standalone):
        if st_info is not None:
            boundary_level[idx] = min(boundary_level.get(idx, 99), st_info[1])
    for g in confirmed_raw:
        for it in g:
            boundary_level[it["idx"]] = min(boundary_level.get(it["idx"], 99), it["level"])

    sequences: list[list[dict]] = []
    for g in confirmed_raw:
        # Kiểm tra các mục không phải cuối trong chuỗi có thân bài nhiều đoạn hay không
        has_multi_para_inline = False
        for pos in range(len(g) - 1):
            it = g[pos]
            if it["standalone"]:
                continue
            nxt_idx = g[pos + 1]["idx"]
            for j in range(it["idx"] + 1, nxt_idx):
                if j in boundary_level and boundary_level[j] <= it["level"]:
                    break
                if units[j].get("para") != it["para"]:
                    has_multi_para_inline = True
                    break
            if has_multi_para_inline:
                break

        seq_items: list[dict] = []
        for pos, it in enumerate(g):
            start_idx = it["idx"]
            is_last = pos == len(g) - 1
            next_same_idx = g[pos + 1]["idx"] if not is_last else n
            body_uids: list[int] = []
            for j in range(start_idx + 1, next_same_idx):
                if j in boundary_level and boundary_level[j] <= it["level"]:
                    break
                u_j = units[j]
                uid_j = int(u_j["id"])
                if it["standalone"]:
                    body_uids.append(uid_j)
                else:
                    same_para = u_j.get("para") == it["para"]
                    if same_para:
                        body_uids.append(uid_j)
                    elif not is_last:
                        body_uids.append(uid_j)
                    else:
                        # Sau mục cuối của danh sách liền câu: chỉ nhận đoạn con dạng gạch đầu dòng
                        # (hoặc nếu cả chuỗi đều có thân bài đa đoạn) để tránh nuốt nhầm đoạn kết bài
                        txt_j = (u_j.get("text") or "").strip()
                        if _SUB_BULLET_RE.match(txt_j) or has_multi_para_inline:
                            body_uids.append(uid_j)
                        else:
                            break
            item_copy = dict(it)
            item_copy["body_uids"] = body_uids
            seq_items.append(item_copy)
        sequences.append(seq_items)

    return sequences

def detect_doc_section_headings(
    units: list[dict],
) -> tuple[set[int], dict[int, list[int]], dict[int, set[int]]]:
    """Nhận diện các đề mục cấu trúc (cả tiêu đề độc lập lẫn mục đánh số liền câu) và ánh xạ câu nội dung -> đề mục cha.

    Trả về `(heading_ids, unit_ancestors, heading_descendants)`:
    - `heading_ids`: tập `id` các đơn vị là đề mục/mở đầu mục thực sự có nội dung bên dưới (không tính TOC phẳng).
    - `unit_ancestors`: `{unit_id: [heading_id, ...]}` các đề mục cha bao bọc đơn vị đó.
    - `heading_descendants`: `{heading_id: {body_unit_id, ...}}` các câu nội dung thuộc đề mục đó.
    """
    if not units:
        return set(), {}, {}

    raw_info, _ = _compute_standalone_headings_and_toc(units)

    # Xác nhận theo họ cho đề mục độc lập: "keyword" đứng đơn lẻ vẫn hợp lệ; arabic/roman/alpha cần >= 2 đề mục cùng họ
    family_counts = Counter(info[0] for info in raw_info if info is not None)
    heading_levels: dict[int, int] = {}
    for u, info in zip(units, raw_info):
        if info is None:
            continue
        fam, level = info
        if fam == "keyword" or family_counts[fam] >= 2:
            heading_levels[int(u["id"])] = level

    heading_ids = set(heading_levels.keys())
    unit_ancestors: dict[int, list[int]] = {}
    heading_descendants: dict[int, set[int]] = {h: set() for h in heading_ids}
    stack: list[tuple[int, int]] = []  # [(level, heading_uid)]

    for u in units:
        uid = int(u["id"])
        if uid in heading_levels:
            lvl = heading_levels[uid]
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            if stack:
                unit_ancestors[uid] = [h for _, h in stack]
            stack.append((lvl, uid))
        elif stack:
            ancs = [h for _, h in stack]
            unit_ancestors[uid] = ancs
            for h in ancs:
                heading_descendants[h].add(uid)

    # Bổ sung ánh xạ cha-con cho các mục đánh số liền câu (vd '1. Giai đoạn sơ sinh - ...' -> '- Tiêm vắc-xin phòng bệnh Lao...')
    # và mục số trần kèm tiêu đề cùng đoạn (vd '🌼3.' + 'Hạn chế sử dụng muối...' -> '- Nên sử dụng dưới 5g muối/ngày.')
    for seq in detect_doc_numbered_sequences(units):
        for it in seq:
            if it["standalone"]:
                continue
            h_uid = int(it["uid"])
            paired_uid = it.get("paired_title_uid")
            bodies = [int(b) for b in (it.get("body_uids") or [])]
            if not bodies:
                continue
            heading_ids.add(h_uid)
            h_set = heading_descendants.setdefault(h_uid, set())
            for b_uid in bodies:
                h_set.add(b_uid)
                ancs = unit_ancestors.setdefault(b_uid, [])
                if h_uid not in ancs:
                    ancs.append(h_uid)
                if paired_uid is not None and b_uid != paired_uid:
                    heading_ids.add(paired_uid)
                    heading_descendants.setdefault(paired_uid, set()).add(b_uid)
                    if paired_uid not in ancs:
                        ancs.append(paired_uid)

    # Chỉ giữ lại các đề mục thực sự có nội dung phía dưới
    active_headings = {h for h, bodies in heading_descendants.items() if bodies}
    if len(active_headings) != len(heading_ids):
        unit_ancestors = {
            uid: [h for h in ancs if h in active_headings]
            for uid, ancs in unit_ancestors.items()
        }
        unit_ancestors = {uid: ancs for uid, ancs in unit_ancestors.items() if ancs}
        heading_descendants = {h: heading_descendants[h] for h in active_headings}
        heading_ids = active_headings

    return heading_ids, unit_ancestors, heading_descendants

def find_extract_numbered_sequence_gaps(
    data: dict,
    selections_or_matched,
    *,
    max_words: int | None = None,
) -> list[dict]:
    """Phát hiện các chuỗi đánh số (1., 2., 3., ...) bị bỏ sót mục mở đầu (vd bắt đầu từ 3.) hoặc nhảy cóc mục xen kẽ.

    `selections_or_matched` có thể là dict `{doc_n: [ids]}` (từ `normalize_selections`)
    hoặc tập hợp `{(doc_n, uid), ...}` (từ `check_extract`).
    """
    if isinstance(selections_or_matched, set):
        matched_by_doc: dict[int, set[int]] = {}
        for dn, uid in selections_or_matched:
            matched_by_doc.setdefault(int(dn), set()).add(int(uid))
    else:
        sel_norm, _ = normalize_selections(data, selections_or_matched)
        matched_by_doc = {int(dn): set(ids) for dn, ids in sel_norm.items()}

    has_query = bool((data.get("query") or "").strip())
    if max_words is None:
        max_words = int((data.get("budget") or {}).get("extract_max") or 0) or None

    gaps: list[dict] = []
    for d in data.get("docs") or []:
        dn = int(d["n"])
        doc_matched = matched_by_doc.get(dn) or set()
        if not doc_matched:
            continue
        for seq in detect_doc_numbered_sequences(d.get("units") or []):
            if len(seq) < 2:
                continue
            src_nums = [int(it["num"]) for it in seq]
            sel_items = [it for it in seq if int(it["uid"]) in doc_matched]
            if not sel_items:
                continue
            sel_nums = [int(it["num"]) for it in sel_items]
            first_src = src_nums[0]
            first_sel = sel_nums[0]
            last_sel = sel_nums[-1]

            missing_opening = [
                it for it in seq
                if int(it["num"]) < first_sel and int(it["uid"]) not in doc_matched
            ]
            missing_internal = [
                it for it in seq
                if first_sel < int(it["num"]) < last_sel and int(it["uid"]) not in doc_matched
            ]
            missing_trailing = [
                it for it in seq
                if int(it["num"]) > last_sel and int(it["uid"]) not in doc_matched
            ]
            if not missing_opening and not missing_internal and not missing_trailing:
                continue

            total_lead_words = sum(int(it.get("lead_words") or it.get("words") or 0) for it in seq)
            fits_budget = (max_words is None) or (total_lead_words <= max_words)

            opening_broken = bool(
                missing_opening
                and first_src == 1
                and (len(sel_nums) >= 2 or (not has_query and len(seq) >= 3))
            )
            internal_broken = bool(
                missing_internal
                and len(sel_nums) >= 2
                and (fits_budget or (len(sel_nums) >= 3 and len(missing_internal) <= len(sel_nums)))
            )
            is_legal_clause_seq = bool(
                seq[0].get("family") == "keyword"
                and seq[0].get("delim") in ("khoản", "điều", "mục", "phần", "chương")
            )
            trailing_broken = bool(
                not has_query
                and missing_trailing
                and (
                    (len(seq) >= 3 and len(missing_trailing) >= 2 and len(sel_nums) <= len(seq) // 2)
                    or (is_legal_clause_seq and len(seq) == 2 and len(sel_nums) == 1)
                )
            )
            if not opening_broken and not internal_broken and not trailing_broken:
                continue

            opening_words = sum(
                int(it.get("lead_words") or it.get("words") or 0) for it in missing_opening
            )
            opening_fits = (max_words is None) or (opening_words <= max_words)
            severe_trailing = bool(
                trailing_broken
                and is_legal_clause_seq
                and len(missing_trailing) >= 2
                and len(sel_nums) <= len(seq) // 2
            )
            severe = bool(
                not has_query
                and (
                    (opening_broken and opening_fits)
                    or (
                        fits_budget
                        and internal_broken
                        and (len(sel_nums) >= 3 or len(sel_nums) * 2 >= len(seq))
                    )
                    or severe_trailing
                )
            )
            gaps.append({
                "doc": dn,
                "first_src": first_src,
                "first_selected": first_sel,
                "first_selected_label": sel_items[0]["label"],
                "last_selected": last_sel,
                "last_selected_label": sel_items[-1]["label"],
                "src_nums": src_nums,
                "selected_nums": sel_nums,
                "missing_opening": [it["label"] for it in missing_opening] if opening_broken else [],
                "missing_opening_uids": [int(it["uid"]) for it in missing_opening] if opening_broken else [],
                "missing_internal": [it["label"] for it in missing_internal] if internal_broken else [],
                "missing_internal_uids": [int(it["uid"]) for it in missing_internal] if internal_broken else [],
                "missing_trailing": [it["label"] for it in missing_trailing] if trailing_broken else [],
                "missing_trailing_uids": [int(it["uid"]) for it in missing_trailing] if trailing_broken else [],
                "total_lead_words": total_lead_words,
                "fits_budget": fits_budget,
                "severe": severe,
            })
    return gaps

def ensure_extract_headings(data: dict, selections) -> tuple[dict[int, list[int]], bool]:
    """Tự động bổ sung đề mục đánh số/cấu trúc nếu bản trích chọn đã lấy nội dung bên dưới đề mục đó.

    Tránh tình trạng nhảy cóc số thứ tự (`1.` -> `3.`, `5.` -> `8.`), sót gạch đầu dòng mồ côi
    hoặc nội dung mục sau bị dính nhầm dưới tiêu đề mục trước khi AI bỏ sót dòng đề mục/câu mở đầu mục.
    """
    sel, _ = normalize_selections(data, selections)
    if not any(sel.values()):
        return sel, False

    changed = False
    out: dict[int, list[int]] = {}
    for d in data.get("docs") or []:
        dn = d["n"]
        ids = sel.get(dn) or []
        if not ids:
            continue
        _, unit_ancestors, _ = detect_doc_section_headings(d.get("units") or [])
        expanded = set(ids)
        for uid in ids:
            for anc in unit_ancestors.get(uid) or ():
                if anc not in expanded:
                    expanded.add(anc)
                    changed = True
        out[dn] = sorted(expanded)
    return out, changed
