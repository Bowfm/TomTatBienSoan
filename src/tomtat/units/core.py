"""Xây dựng đơn vị câu/đề mục, tính ngân sách từ, ghép trích chọn và chú thích văn bản gốc."""
from __future__ import annotations

from collections import Counter
import hashlib
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING

from ..docx_io import DocxError, check_filename_convention, detect_layout, filename_kind, load_table, row_text
from ..textutil import (
    _no_split_after_dot,
    bigrams,
    count_words,
    find_ocr_glued_noise,
    is_word_boundary_match,
    nfc,
    norm,
    split_sentences,
)

if TYPE_CHECKING:
    from ..models import DocSegment, DocumentBudget, UnitItem, UnitsData

EXTRACT_MARK_OPEN = "【"
EXTRACT_MARK_CLOSE = "】"
_TOKEN_RE = re.compile(r"[0-9A-Za-zÀ-ỹđĐ]+", re.UNICODE)
_OCR_TERMINAL_PUNCT_RE = re.compile(r'[.!?…:]["”’\')\]]*\d*$')
_OCR_NEW_ITEM_RE = re.compile(
    r"^(?:[-–—+•·▪▫●○◆◇■□►▸*]\s*\S|"
    r"(?:chương|phần|mục|điều|khoản|bài|tiết|phụ\s+lục)\s+(?:\d+|[IVXLCDM]+)\b|"
    r"(?:\d{1,2}|[IVXLCDM]{1,5})[.)]\s+\S)",
    re.IGNORECASE,
)
_OCR_PAGE_NUM_RE = re.compile(r"^\d{1,4}$")
_OCR_TRAILING_PAGE_NUM_RE = re.compile(r'^(?P<body>.+?[.!?…]["”’\')\]]*)\s+(?P<page>\d{1,4})$')
_OCR_ALPHA_ITEM_RE = re.compile(r"^[a-zđ]\)\s+\S")
_ATTACH_PUNCT_HEAD = frozenset(".,;:!?)]}”’")
_EXCERPT_HEADING_PREFIX_RE = re.compile(
    r"^(?:(?:\d{1,2}|[IVXLCDM]{1,5}|[a-zđA-ZĐ])[.)]\s+|"
    r"(?:chương|phần|mục|điều|khoản|bài|tiết|phụ\s+lục)\s+(?:\d+|[IVXLCDM]+)\b)",
    re.IGNORECASE,
)
_EXCERPT_BULLET_PREFIX_RE = re.compile(r"^[-–—+•·▪▫●○◆◇■□►▸*\uf0b7]\s*")
_TRAILING_FOOTNOTE_BAR_RE = re.compile(r"\s*_{3,}.*$")
_PUA_CHAR_RE = re.compile(r"[\ue000-\uf8ff]")
_PUA_BULLET_ALT_RE = re.compile(r"[•·▪▫●○◆◇■□►▸]")
_PUA_BULLET_ALT_SPLIT_RE = re.compile(r"\s*[•·▪▫●○◆◇■□►▸]+\s*")


def join_excerpt_spans(spans: list[str] | tuple[str, ...]) -> str:
    """Ghép các `spans` trong cùng một đơn vị trích chọn mà không chèn dấu cách thừa trước dấu câu đóng/ngắt.

    Ví dụ:
    - `["... tiêu diệt 24 đại đội địch", "."]` -> `"... tiêu diệt 24 đại đội địch."`
    - `["... Cờ giải phóng", ", cơ quan ngôn luận"]` -> `"... Cờ giải phóng, cơ quan ngôn luận"`
    - `["... không đánh", "\"."]` -> `"... không đánh\"."` (nhưng `["... chỉ đạo", "\"Phương châm..."]` vẫn cách 1 dấu cách).
    """
    out = ""
    for raw_sp in spans:
        sp = str(raw_sp or "").strip()
        if not sp:
            continue
        if not out:
            out = sp
        elif sp[0] in _ATTACH_PUNCT_HEAD or (sp[0] == '"' and not any(ch.isalnum() for ch in sp)):
            out += sp
        else:
            out += " " + sp
    return out


def _is_ocr_all_caps_heading(line: str) -> bool:
    """Tiêu đề ngắn viết HOA toàn bộ (không kết thúc bằng dấu phẩy/chấm phẩy/gạch nối)."""
    t = line.strip()
    if not t or t[-1] in ",;-–—(":
        return False
    w = count_words(t)
    if w == 0 or w > 18:
        return False
    letters = [ch for ch in t if ch.isalpha()]
    return len(letters) >= 4 and all(ch.isupper() for ch in letters)


def unwrap_ocr_line_breaks(paras: list[str]) -> list[str]:
    """Tự động nối các dòng bị ngắt cứng kiểu PDF/OCR ngay giữa câu/từ (vd `lực lượng vũ\\ntrang`).

    Chỉ kích hoạt khi văn bản có dấu hiệu rõ ràng của ngắt dòng cứng OCR (nhiều dòng liên tiếp
    không kết thúc bằng dấu kết câu và dòng ngay sau mở đầu bằng chữ thường không phải mục liệt kê),
    tuyệt đối KHÔNG tác động lên văn bản bình thường và KHÔNG sửa đổi bất kỳ ký tự/từ nào ngoài
    việc thay xuống dòng giữa câu bằng 1 dấu cách để giữ nguyên văn 100%.
    """
    non_empty = [nfc(p).strip() for p in paras if nfc(p).strip()]
    if len(non_empty) < 4:
        return non_empty

    hard_lower_wraps = 0
    total_breaks = len(non_empty) - 1
    for i in range(total_breaks):
        prev = non_empty[i]
        nxt = non_empty[i + 1]
        if _OCR_PAGE_NUM_RE.fullmatch(prev) or _OCR_PAGE_NUM_RE.fullmatch(nxt):
            continue
        if _OCR_NEW_ITEM_RE.match(nxt):
            continue
        if _OCR_TERMINAL_PUNCT_RE.search(prev):
            continue
        if nxt[0].islower() or prev.endswith((",", ";", "-", "–", "—")):
            hard_lower_wraps += 1

    is_ocr_wrapped = (
        (hard_lower_wraps >= 3 and (hard_lower_wraps / total_breaks) >= 0.20)
        or (hard_lower_wraps >= 2 and (hard_lower_wraps / total_breaks) >= 0.30)
    )
    if not is_ocr_wrapped:
        return non_empty

    merged: list[str] = [non_empty[0]]
    for nxt in non_empty[1:]:
        prev = merged[-1]
        m_trail_pg = _OCR_TRAILING_PAGE_NUM_RE.match(prev)
        if m_trail_pg:
            body = m_trail_pg.group("body")
            page = m_trail_pg.group("page")
            is_year = len(page) == 4 and 1800 <= int(page) <= 2199
            abbr_dot = body.endswith(".") and not body.endswith("..") and _no_split_after_dot(body, 0, len(body) - 1)
            nxt_starts_new_block = (
                nxt[0].isupper()
                or not nxt[0].isalnum()
                or bool(_OCR_NEW_ITEM_RE.match(nxt))
                or bool(_OCR_ALPHA_ITEM_RE.match(nxt))
            )
            if not is_year and not abbr_dot and nxt_starts_new_block:
                merged[-1] = body
                merged.append(page)
                merged.append(nxt)
                continue
        keep_break = (
            bool(_OCR_PAGE_NUM_RE.fullmatch(prev))
            or bool(_OCR_PAGE_NUM_RE.fullmatch(nxt))
            or bool(_OCR_NEW_ITEM_RE.match(nxt))
            or _is_ocr_all_caps_heading(prev)
            or (prev.endswith(":") and (nxt[0].isupper() or bool(_OCR_NEW_ITEM_RE.match(nxt))))
        )
        if keep_break:
            merged.append(nxt)
        else:
            merged[-1] = f"{prev} {nxt}"
    return merged


def units_content_digest(units_data: dict) -> bytes:
    """Băm nội dung `docs`/`units` để làm khóa cache nhất quán giữa checks/suspicious và memory."""
    parts: list[str] = []
    for d in units_data.get("docs") or ():
        parts.append("\x1e")
        for u in d.get("units") or ():
            parts.append(f"{u.get('words', 0)}\x1f{u.get('text', '')}")
    return hashlib.blake2b("\x1d".join(parts).encode("utf-8"), digest_size=16).digest()


def build_units(paras: list[str]) -> list[UnitItem]:
    """Chia các đoạn của một văn bản thành đơn vị đánh số từ 1 (tự nối dòng ngắt cứng OCR giữa câu nếu có)."""
    clean_paras = unwrap_ocr_line_breaks(paras)
    units, uid, para_no = [], 0, 0
    for p in clean_paras:
        if not p.strip():
            continue
        para_no += 1
        for s in split_sentences(p):
            uid += 1
            units.append({"id": uid, "para": para_no, "text": s, "words": count_words(s)})
    return units

def compute_budget(
    total: int,
    cfg: dict,
    *,
    style: str | None = None,
    has_query: bool | None = None,
    n_docs: int = 1,
    work_dir: str | Path | None = None,
) -> DocumentBudget:
    """Tính ngân sách trích chọn thích ứng theo độ dài văn bản (tối ưu ROUGE-2 F1 cho cả bài ngắn và bài dài).

    - Ngưỡng cứng luôn giữ nguyên `[compress_min, compress_max]` (`10%–50%`).
    - Với bài ngắn (`< 1.000` từ): bám sát khoảng tỷ lệ `[target_low, target_high]` quanh `target` (mặc định `16%–45%`, lý tưởng `26%`).
    - Với bài vừa/dài (`>= ~1.200` từ): tự động kẹp trần số từ mục tiêu quanh `target_words_cap` / `target_high_words_cap`
      (mặc định `~360` / `420` từ) để tránh bản trích chọn phình 500–2.000+ từ làm tụt mạnh Precision của ROUGE-2 F1,
      đồng thời luôn giữ sàn an toàn `>= long_doc_floor_ratio` (`12%`, chừa đệm `>= 2%` trên sàn cứng `10%`).
    - Nếu truyền `work_dir` và có hồ sơ hiệu chỉnh đang bật tại `work/eval_calibration.json`, tự động điều chỉnh
      mượt theo phân khúc `(style, length_bucket)` (Empirical Bayes) trong khi luôn khóa cứng mọi bất biến trên.
    """
    g, e = cfg["grading"], cfg["extract"]
    total_i = max(0, int(total or 0))
    c_min = float(g.get("compress_min", 0.10))
    c_max = float(g.get("compress_max", 0.50))
    extract_min = math.ceil(total_i * c_min)
    extract_max = math.floor(total_i * c_max)

    t_low_r = float(e.get("target_low", 0.16))
    t_mid_r = float(e.get("target", 0.26))
    t_high_r = float(e.get("target_high", 0.35))

    raw_low = round(total_i * t_low_r)
    raw_mid = round(total_i * t_mid_r)
    raw_high = round(total_i * t_high_r)

    mid_cap_cfg = int(e.get("target_words_cap") or 0)
    high_cap_cfg = int(e.get("target_high_words_cap") or 0)

    if total_i > 0 and (mid_cap_cfg > 0 or high_cap_cfg > 0):
        floor_ratio = max(c_min + 0.02, float(e.get("long_doc_floor_ratio", 0.12)))
        safe_floor = max(extract_min, math.ceil(total_i * floor_ratio))

        if high_cap_cfg > 0:
            high_floor = min(extract_max, safe_floor + max(15, round(total_i * 0.03)))
            high_w = min(extract_max, raw_high, max(high_floor, high_cap_cfg))
        else:
            high_w = min(extract_max, raw_high)

        if mid_cap_cfg > 0:
            mid_floor = min(high_w, safe_floor + max(8, round(total_i * 0.015)))
            mid_w = min(high_w, raw_mid, max(mid_floor, mid_cap_cfg))
        else:
            mid_w = min(high_w, raw_mid)

        low_cap = max(safe_floor, round(mid_w * 0.80))
        low_w = min(mid_w, raw_low, low_cap)
    else:
        low_w, mid_w, high_w = raw_low, raw_mid, raw_high

    if total_i > 0 and extract_max >= extract_min:
        high_w = max(extract_min, min(extract_max, high_w))
        mid_w = max(extract_min, min(high_w, mid_w))
        low_w = max(extract_min, min(mid_w, low_w))
        low_pct = int(round(low_w / total_i * 100))
        mid_pct = int(round(mid_w / total_i * 100))
        high_pct = int(round(high_w / total_i * 100))
    else:
        low_w = mid_w = high_w = 0
        low_pct = int(round(t_low_r * 100))
        mid_pct = int(round(t_mid_r * 100))
        high_pct = int(round(t_high_r * 100))

    budget_out: DocumentBudget = {
        "total_words": total_i,
        "extract_min": extract_min,
        "extract_max": extract_max,
        "extract_target_low": low_w,
        "extract_target_high": high_w,
        "extract_target_mid": mid_w,
        "target_low_pct": low_pct,
        "target_high_pct": high_pct,
        "target_mid_pct": mid_pct,
    }
    if work_dir is not None and total_i > 0:
        from ..eval_opt.calibrator import apply_calibrated_budget

        budget_out = apply_calibrated_budget(
            budget_out,
            total_i,
            cfg,
            style=style,
            has_query=has_query,
            n_docs=n_docs,
            work_dir=work_dir,
        )
    return budget_out

def abstract_targets(n_extract: int, cfg: dict) -> dict:
    """Khoảng số từ mục tiêu cho bản biên soạn, tính từ số từ bản trích chọn (luôn B/T <= ratio_limit)."""
    a = cfg["abstract"]
    lim = a["ratio_limit"]
    short_max = math.floor(n_extract * lim + 1e-9)
    return {
        "direction": "shorter",
        "allow_longer": False,
        "short_max": short_max,
        "short_low": round(n_extract * a["short_target_low"]),
        "short_high": min(short_max, round(n_extract * a["short_target_high"])),
    }

def inspect_docx(path: str | Path, cfg: dict) -> UnitsData:
    """Đọc file, nhận diện bố cục, chia đơn vị. Trả về dữ liệu 'units' của file."""
    path = Path(path)
    _, _, rows = load_table(path)
    layout = detect_layout(rows)
    if "error" in layout:
        raise DocxError(layout["error"])
    query = row_text(rows[0]) if layout["has_query"] else ""
    docs: list[DocSegment] = []
    for k, ri in enumerate(layout["doc_idx"], start=1):
        units = build_units(rows[ri])
        docs.append({"n": k, "row": ri, "words": sum(u["words"] for u in units), "units": units})
    total = sum(d["words"] for d in docs)
    mismatch = None
    if cfg.get("layout", {}).get("check_filename_convention", True):
        mismatch = check_filename_convention(path.name, len(docs))
    existing_labels = [row_text(rows[i]) for i in layout["label_idx"]]
    return {
        "file": path.name,
        "kind": filename_kind(path.name),
        "query": query,
        "layout": layout,
        "docs": docs,
        "ai_extract": row_text(rows[layout["ai_extract_idx"]]),
        "ai_abstract": row_text(rows[layout["ai_abstract_idx"]]),
        "existing_labels": existing_labels,
        "budget": compute_budget(total, cfg),
        "filename_mismatch": mismatch,
    }

def _strip_pua_with_map(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Loại bỏ ký tự Private Use Area (vd. bullet font Symbol `\\uf0b7`) và gộp khoảng trắng liền kề thành 1 dấu cách,
    đồng thời lưu bảng ánh xạ `(orig_start, orig_end)` của từng ký tự đầu ra trên chuỗi `text` gốc."""
    chars: list[str] = []
    pos_map: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace() or ("\ue000" <= ch <= "\uf8ff"):
            g_start = i
            while i < n and (text[i].isspace() or ("\ue000" <= text[i] <= "\uf8ff")):
                i += 1
            if chars and i < n:
                chars.append(" ")
                pos_map.append((g_start, i))
            continue
        chars.append(ch)
        pos_map.append((i, i + 1))
        i += 1
    return "".join(chars), pos_map


def _matches_pua_bullet_alt(orig_slice: str, span: str) -> bool:
    """Xác minh mọi ký tự bullet Unicode thay thế (`•`, `·`, `▪`...) trong `span` đều rơi đúng vào vị trí
    ký tự PUA (`\\ue000`–`\\uf8ff`) của `orig_slice`, không bịa/lệch bất kỳ chữ, số hay dấu câu nào."""
    parts = _PUA_BULLET_ALT_SPLIT_RE.split(span)
    lead_bullet = bool(_PUA_BULLET_ALT_RE.match(span))
    trail_bullet = bool(_PUA_BULLET_ALT_RE.search(span[-1])) if span else False
    body_parts = [p for p in parts if p]
    if not body_parts:
        return False
    pua_gap = r"\s*[\ue000-\uf8ff]+(?:\s*[\ue000-\uf8ff]+)*\s*"
    space_or_pua = r"(?:\s+|\s*[\ue000-\uf8ff]+(?:\s*[\ue000-\uf8ff]+)*\s*)"

    def _encode_part(part: str) -> str:
        toks = part.split()
        return space_or_pua.join(re.escape(t) for t in toks)

    pattern = pua_gap.join(_encode_part(p) for p in body_parts)
    if lead_bullet:
        pattern = pua_gap + pattern
    if trail_bullet:
        pattern = pattern + pua_gap
    return bool(re.fullmatch(pattern, orig_slice))


def _find_pua_tolerant_span_in_unit(u_text: str, span: str, start_pos: int = 0) -> tuple[int, int] | None:
    """Khớp chịu lỗi duy nhất đối với ký tự Private Use Area (vd. bullet font Symbol `\\uf0b7` của Word) bị LLM
    bỏ thành khoảng trắng hoặc thay bằng ký tự bullet Unicode (`•`, `·`, `▪`...) trong `excerpts.spans`.

    Trả về khoảng `(orig_start, orig_end)` trên `u_text` gốc (bao gồm nguyên văn ký tự PUA trong `u_text`).
    Tuyệt đối KHÔNG khớp lỏng trên đoạn không chứa PUA hoặc lệch bất kỳ chữ cái, chữ số, dấu câu thật nào.
    """
    if not u_text or not span or not _PUA_CHAR_RE.search(u_text):
        return None
    stripped_u, pos_map = _strip_pua_with_map(u_text)
    if not stripped_u:
        return None

    def _search(needle: str, *, expand_lead_pua: bool = False, verify_alt_span: str | None = None) -> tuple[int, int] | None:
        if not needle:
            return None
        s_len = len(stripped_u)
        n_len = len(needle)
        c_from = 0
        while c_from <= s_len - n_len:
            c_idx = stripped_u.find(needle, c_from)
            if c_idx < 0:
                return None
            orig_s = pos_map[c_idx][0]
            orig_e = pos_map[c_idx + n_len - 1][1]
            if expand_lead_pua and orig_s > start_pos:
                k = orig_s
                while k > start_pos and u_text[k - 1].isspace():
                    k -= 1
                pua_k = k
                while pua_k > start_pos and ("\ue000" <= u_text[pua_k - 1] <= "\uf8ff"):
                    pua_k -= 1
                if pua_k < k:
                    orig_s = pua_k
            if orig_s >= start_pos and is_word_boundary_match(u_text, orig_s, orig_e):
                orig_slice = u_text[orig_s:orig_e]
                if _PUA_CHAR_RE.search(orig_slice) and _strip_pua_with_map(orig_slice)[0] == needle:
                    if verify_alt_span is None or _matches_pua_bullet_alt(orig_slice, verify_alt_span):
                        return (orig_s, orig_e)
            c_from = c_idx + 1
        return None

    hit = _search(span)
    if hit is not None:
        return hit

    if _PUA_BULLET_ALT_RE.search(span):
        alt_needle = _PUA_BULLET_ALT_SPLIT_RE.sub(" ", span).strip()
        if alt_needle:
            lead_alt = bool(_PUA_BULLET_ALT_RE.match(span))
            return _search(alt_needle, expand_lead_pua=lead_alt, verify_alt_span=span)
    return None


def _find_verbatim_span_in_unit(u_text: str, span: str, start_pos: int = 0) -> tuple[int, int] | None:
    """Tìm vị trí xuất hiện nguyên văn đúng ranh giới từ của `span` trong `u_text` kể từ `start_pos`."""
    if not span or not u_text:
        return None
    u_len = len(u_text)
    sp_len = len(span)
    search_from = max(0, start_pos)
    while search_from <= u_len - sp_len:
        idx = u_text.find(span, search_from)
        if idx < 0:
            break
        end = idx + sp_len
        if is_word_boundary_match(u_text, idx, end):
            return (idx, end)
        search_from = idx + 1
    if _PUA_CHAR_RE.search(u_text):
        return _find_pua_tolerant_span_in_unit(u_text, span, max(0, start_pos))
    return None

def normalize_selections(data: dict, selections) -> tuple[dict[int, list[int]], list[str]]:
    """Chuẩn hóa lựa chọn {doc_n: [ids]} hoặc [{doc, ids, excerpts?}], trả về (lựa chọn hợp lệ, lỗi)."""
    if isinstance(selections, list):
        sel: dict[int, set[int]] = {}
        for item in selections:
            if not isinstance(item, dict) or "doc" not in item:
                continue
            dn = int(item["doc"])
            bucket = sel.setdefault(dn, set())
            for raw_id in item.get("ids") or []:
                bucket.add(int(raw_id))
            for exc in item.get("excerpts") or []:
                if isinstance(exc, dict) and exc.get("id") is not None:
                    try:
                        bucket.add(int(exc["id"]))
                    except (TypeError, ValueError):
                        pass
    else:
        sel = {int(k): set(int(i) for i in v) for k, v in (selections or {}).items()}
    docs = {d["n"]: d for d in data["docs"]}
    errors, out = [], {}
    for n, ids in sel.items():
        if n not in docs:
            errors.append(f"Không có văn bản số {n} (chỉ có {sorted(docs)}).")
            continue
        valid = {u["id"] for u in docs[n]["units"]}
        bad = sorted(i for i in ids if i not in valid)
        if bad:
            errors.append(f"Văn bản {n} không có đơn vị số {bad} (chỉ có 1..{len(valid)}).")
        out[n] = sorted(i for i in ids if i in valid)
    return out, errors

def normalize_excerpts(
    data: dict,
    selections=None,
    excerpts=None,
) -> tuple[dict[int, dict[int, list[str]]], list[str]]:
    """Chuẩn hóa & xác minh nguyên văn các trích đoạn phần ý chính trong từng đơn vị (`excerpts`).

    Mỗi mục hợp lệ có dạng `{doc_n: {unit_id: [span_1, span_2, ...]}}`, trong đó mọi `span`
    đều được xác minh xuất hiện nguyên văn 100%, đúng ranh giới từ và đúng thứ tự gốc trong đơn vị `unit_id`.
    Nếu bất kỳ `span` nào của một đơn vị không khớp nguyên văn, đơn vị đó bị loại khỏi `excerpts`
    để `assemble_extract` tự động lùi an toàn về chọn trọn đơn vị gốc (không bao giờ phát sinh `not_verbatim`).
    """
    raw: dict[int, dict[int, list[str]]] = {}

    def _put_raw(dn_raw, uid_raw, spans_raw) -> None:
        try:
            dn = int(dn_raw)
            uid = int(uid_raw)
        except (TypeError, ValueError):
            return
        if isinstance(spans_raw, str):
            sp_list = [spans_raw]
        elif isinstance(spans_raw, (list, tuple)):
            sp_list = [str(x) for x in spans_raw if x is not None]
        else:
            return
        if sp_list:
            raw.setdefault(dn, {})[uid] = sp_list

    if isinstance(selections, list):
        for item in selections:
            if not isinstance(item, dict) or "doc" not in item:
                continue
            for exc in item.get("excerpts") or []:
                if isinstance(exc, dict) and exc.get("id") is not None:
                    _put_raw(item["doc"], exc.get("id"), exc.get("spans"))

    if isinstance(excerpts, dict):
        for dn_k, u_map in excerpts.items():
            if not isinstance(u_map, dict):
                continue
            for uid_k, sp_vals in u_map.items():
                _put_raw(dn_k, uid_k, sp_vals)
    elif isinstance(excerpts, list):
        for item in excerpts:
            if not isinstance(item, dict):
                continue
            if "id" in item and "spans" in item:
                _put_raw(item.get("doc", 1), item.get("id"), item.get("spans"))
            elif "doc" in item and isinstance(item.get("excerpts"), list):
                for exc in item["excerpts"]:
                    if isinstance(exc, dict) and exc.get("id") is not None:
                        _put_raw(item["doc"], exc.get("id"), exc.get("spans"))

    docs = {int(d["n"]): {int(u["id"]): norm(u["text"]) for u in d.get("units") or []} for d in data.get("docs") or []}
    clean_out: dict[int, dict[int, list[str]]] = {}
    warnings: list[str] = []

    for dn, u_map in raw.items():
        units_map = docs.get(dn)
        if not units_map:
            continue
        for uid, sp_list in u_map.items():
            u_text = units_map.get(uid)
            if not u_text:
                continue
            cur_pos = 0
            ranges: list[tuple[int, int]] = []
            ok = True
            for sp_raw in sp_list:
                sp = norm(sp_raw)
                if not sp:
                    continue
                found = _find_verbatim_span_in_unit(u_text, sp, cur_pos)
                if found is None:
                    ok = False
                    warnings.append(
                        f"VB {dn} đơn vị [{uid}]: trích đoạn không khớp nguyên văn/thứ tự ({sp[:50]!r}), lùi về giữ trọn câu."
                    )
                    break
                s_i, e_i = found
                if ranges and u_text[ranges[-1][1]:s_i].strip() == "":
                    ranges[-1] = (ranges[-1][0], e_i)
                else:
                    ranges.append((s_i, e_i))
                cur_pos = e_i
            if not ok or not ranges:
                continue
            clean_spans = [u_text[s_i:e_i] for s_i, e_i in ranges]
            if len(clean_spans) == 1 and clean_spans[0] == u_text:
                continue  # Trùng nguyên cả câu -> không cần lưu vào excerpts
            clean_out.setdefault(dn, {})[uid] = clean_spans

    return clean_out, warnings


def _is_excerpt_heading_like(joined: str, rest: str) -> bool:
    """Nhận diện đoạn trích là đề mục/tiêu đề ngắn hoặc mục gạch đầu dòng không cần ghép dấu chấm cuối câu."""
    t = joined.strip()
    if not t:
        return True
    w = count_words(t)
    if w < 6:
        return True
    letters = [ch for ch in t if ch.isalpha()]
    if len(letters) >= 4 and all(ch.isupper() for ch in letters):
        return True
    rest_starts_upper_sent = bool(rest and rest[0] == " " and len(rest) > 1 and rest[1].isupper())
    if _EXCERPT_HEADING_PREFIX_RE.match(t) and w <= 24 and rest_starts_upper_sent:
        return True
    if w <= 16 and rest_starts_upper_sent:
        return True
    if _EXCERPT_BULLET_PREFIX_RE.match(t) and w <= 18 and not re.search(r"[.!?…]", t):
        return True
    return False


def ensure_excerpt_terminal_punctuation(
    data: dict,
    selections,
    excerpts=None,
) -> dict[int, dict[int, list[str]]]:
    """Tự động bảo toàn dấu kết câu nguyên văn (`.`, `!`, `?`) cho các câu trích lọc 1 phần (`excerpts`) cắt bỏ vế phụ cuối câu.

    - Chỉ bổ sung khi câu gốc kết thúc bằng `.`/`!`/`?` (bỏ qua gạch chân chú thích `___`), đoạn trích là câu trần thuật
      hoàn chỉnh (>= 6 từ, không phải tiêu đề/đề mục/gạch đầu dòng ngắn) và chưa có dấu kết câu ở cuối.
    - Nếu cắt ở dấu phẩy cuối span (vd. `"... cách mạng,"`), gọn dấu phẩy đó trước khi ghép `"."`.
    - Nếu thiếu dấu đóng ngoặc `)` hoặc ngoặc kép `”` ngay liền sau span trong câu gốc (vd. `")."` hoặc `”4.`),
      tự giữ kèm dấu đóng nguyên văn trước `"."`.
    - Mọi span sau khi bổ sung đều được xác minh lại qua `normalize_excerpts` để đảm bảo nguyên văn 100%.
    """
    sel, _ = normalize_selections(data, selections)
    exc_map, _ = normalize_excerpts(data, selections, excerpts=excerpts)
    if not exc_map:
        return exc_map

    docs_map = {
        int(d["n"]): {int(u["id"]): norm(u["text"]) for u in (d.get("units") or ())}
        for d in (data.get("docs") or ())
    }
    updated: dict[int, dict[int, list[str]]] = {}
    for dn, u_map in exc_map.items():
        units_map = docs_map.get(dn) or {}
        sel_ids = set(sel.get(dn) or ())
        for uid, orig_spans in u_map.items():
            spans = list(orig_spans)
            if uid not in sel_ids or not spans:
                updated.setdefault(dn, {})[uid] = spans
                continue
            u_text = units_map.get(uid, "")
            orig_clean = _TRAILING_FOOTNOTE_BAR_RE.sub("", u_text).strip()
            if not orig_clean or orig_clean[-1] not in ".!?" or orig_clean.endswith(".."):
                updated.setdefault(dn, {})[uid] = spans
                continue
            term = orig_clean[-1]
            joined = join_excerpt_spans(spans)
            if not joined:
                updated.setdefault(dn, {})[uid] = spans
                continue
            last_ch = joined[-1]
            if last_ch in ".!?…:;":
                updated.setdefault(dn, {})[uid] = spans
                continue
            if len(joined) >= 2 and last_ch in '”’"' and joined[-2] in ".!?…":
                updated.setdefault(dn, {})[uid] = spans
                continue

            # Xác định phần đuôi ngay sau span cuối trong câu gốc
            cur_pos = 0
            last_end = -1
            for sp in spans:
                found = _find_verbatim_span_in_unit(u_text, norm(sp), cur_pos)
                if found is None:
                    last_end = -1
                    break
                cur_pos = found[1]
                last_end = found[1]
            if last_end < 0:
                updated.setdefault(dn, {})[uid] = spans
                continue
            rest = u_text[last_end:]
            if _is_excerpt_heading_like(joined, rest):
                updated.setdefault(dn, {})[uid] = spans
                continue

            cand_spans = list(spans)
            if cand_spans[-1].endswith(","):
                trimmed_last = cand_spans[-1].rstrip(",").rstrip()
                if trimmed_last:
                    cand_spans[-1] = trimmed_last

            joined_now = join_excerpt_spans(cand_spans)
            rest_after = u_text[last_end:]
            if joined_now.count("(") > joined_now.count(")") and rest_after.startswith(f"){term}"):
                cand_spans.append(f"){term}")
            elif joined_now.count("“") > joined_now.count("”") and re.match(rf'^”\d{{0,4}}{re.escape(term)}', rest_after):
                cand_spans.extend(["”", term])
            else:
                cand_spans.append(term)

            # Xác minh nguyên văn 100% trước khi chấp nhận
            verified, warns = normalize_excerpts(data, {dn: [uid]}, excerpts={dn: {uid: cand_spans}})
            if not warns and dn in verified and uid in verified[dn]:
                updated.setdefault(dn, {})[uid] = verified[dn][uid]
            else:
                updated.setdefault(dn, {})[uid] = spans

    return updated

def assemble_extract(data: dict, selections, *, excerpts=None) -> tuple[str, dict]:
    """Ghép nguyên văn các đơn vị (hoặc các phần ý chính `excerpts` trong đơn vị) theo đúng thứ tự gốc.

    Các đơn vị/đoạn cùng đoạn văn (`para`) được nối trên một dòng; đoạn khác/văn bản khác xuống dòng.
    """
    sel, _ = normalize_selections(data, selections)
    exc_map, _ = normalize_excerpts(data, selections, excerpts=excerpts)
    out_lines: list[str] = []
    per_doc: dict[int, int] = {}
    for d in data["docs"]:
        dn = d["n"]
        ids = sel.get(dn) or []
        if not ids:
            continue
        units = {u["id"]: u for u in d["units"]}
        doc_exc = exc_map.get(dn) or {}
        cur_para, cur, words = None, [], 0
        for i in ids:
            u = units[i]
            if i in doc_exc:
                piece = join_excerpt_spans(doc_exc[i])
                w_add = count_words(piece)
            else:
                piece = u["text"]
                w_add = u["words"]
            words += w_add
            if cur_para is not None and u["para"] != cur_para:
                out_lines.append(" ".join(cur))
                cur = []
            cur_para = u["para"]
            cur.append(piece)
        if cur:
            out_lines.append(" ".join(cur))
        per_doc[dn] = words
    return "\n".join(out_lines), per_doc


def find_extract_ocr_glued_noise(
    data: dict,
    selections,
    *,
    excerpts=None,
    max_items: int = 10,
) -> list[dict]:
    """Liệt kê các đơn vị đã chọn trong bản trích chọn còn dính nhiễu sách in/OCR gắn liền từ gốc."""
    sel, _ = normalize_selections(data, selections)
    exc_map, _ = normalize_excerpts(data, selections, excerpts=excerpts)
    out: list[dict] = []
    for d in data.get("docs") or ():
        dn = int(d["n"])
        ids = sel.get(dn) or []
        if not ids:
            continue
        units = {int(u["id"]): u["text"] for u in (d.get("units") or ())}
        doc_exc = exc_map.get(dn) or {}
        for uid in ids:
            piece = join_excerpt_spans(doc_exc[uid]) if uid in doc_exc else units.get(uid, "")
            toks = find_ocr_glued_noise(piece, max_items=max_items - len(out))
            for tok in toks:
                out.append({"doc": dn, "id": uid, "token": tok})
                if len(out) >= max_items:
                    return out
    return out

def parse_spec(spec: str) -> dict[int, list[int]]:
    """'1: 1-3, 6\\n2: 4' -> {1: [1,2,3,6], 2: [4]} (định dạng spec của skill)."""
    out: dict[int, set[int]] = {}
    for ln in spec.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        m = re.fullmatch(r"(\d+)\s*:\s*(.+)", ln)
        if not m:
            raise ValueError(f"Dòng spec sai định dạng: '{ln}'")
        ids = out.setdefault(int(m.group(1)), set())
        for part in re.split(r"[,\s]+", m.group(2).strip()):
            if not part:
                continue
            r = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
            if r:
                a, b = sorted((int(r.group(1)), int(r.group(2))))
                ids.update(range(a, b + 1))
            elif part.isdigit():
                ids.add(int(part))
            else:
                raise ValueError(f"Không hiểu '{part}' trong spec.")
    return {k: sorted(v) for k, v in out.items()}

def units_listing(data: dict, with_words: bool = True) -> str:
    """Văn bản gốc dạng '[id] (n từ) câu', dùng trong prompt."""
    lines = []
    for d in data["docs"]:
        lines.append(f"=== VĂN BẢN {d['n']} ({d['words']} từ, {len(d['units'])} đơn vị) ===")
        last = None
        for u in d["units"]:
            if last is not None and u["para"] != last:
                lines.append("")
            last = u["para"]
            w = f" ({u['words']} từ)" if with_words else ""
            lines.append(f"[{u['id']}]{w} {u['text']}")
        lines.append("")
    return "\n".join(lines).strip()

def source_text(data: dict, doc_n: int | None = None) -> str:
    """Văn bản gốc (đoạn cách nhau bằng xuống dòng)."""
    parts = []
    for d in data["docs"]:
        if doc_n is not None and d["n"] != doc_n:
            continue
        paras: dict[int, list[str]] = {}
        for u in d["units"]:
            paras.setdefault(u["para"], []).append(u["text"])
        body = "\n".join(" ".join(v) for v in paras.values())
        parts.append(body if doc_n is not None else f"=== VĂN BẢN {d['n']} ===\n{body}")
    return "\n\n".join(parts)

def _lower_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(nfc(text or "").lower())

def source_text_for_label(data: dict, max_words_per_doc: int = 1200) -> str:
    """Văn bản gốc rút gọn (đầu + giữa + cuối) cho bước gán nhãn phong cách khi bài quá dài.

    Văn bản có số từ <= max_words_per_doc được giữ nguyên 100%.
    """
    parts = []
    for d in data.get("docs") or []:
        units = d.get("units") or []
        total_w = int(d.get("words") or sum(u.get("words", 0) for u in units))
        if max_words_per_doc <= 0 or total_w <= max_words_per_doc or len(units) <= 6:
            paras: dict[int, list[str]] = {}
            for u in units:
                paras.setdefault(u["para"], []).append(u["text"])
            body = "\n".join(" ".join(v) for v in paras.values())
            parts.append(f"=== VĂN BẢN {d['n']} ===\n{body}")
            continue

        head_budget = max(100, int(max_words_per_doc * 0.50))
        mid_budget = max(80, int(max_words_per_doc * 0.25))
        tail_budget = max(80, max_words_per_doc - head_budget - mid_budget)

        # Lấy phần đầu
        head_idx: list[int] = []
        acc = 0
        for idx, u in enumerate(units):
            if head_idx and acc + u["words"] > head_budget:
                break
            head_idx.append(idx)
            acc += u["words"]

        # Lấy phần cuối (không trùng phần đầu)
        head_end = head_idx[-1] if head_idx else -1
        tail_idx: list[int] = []
        acc = 0
        for idx in range(len(units) - 1, head_end, -1):
            u = units[idx]
            if tail_idx and acc + u["words"] > tail_budget:
                break
            tail_idx.append(idx)
            acc += u["words"]
        tail_idx.reverse()
        tail_start = tail_idx[0] if tail_idx else len(units)

        # Lấy phần giữa (nằm giữa head_end và tail_start)
        mid_idx: list[int] = []
        if tail_start - head_end > 1:
            center = (head_end + 1 + tail_start - 1) // 2
            left = center
            right = center + 1
            acc = 0
            while left > head_end or right < tail_start:
                progressed = False
                if left > head_end:
                    w = units[left]["words"]
                    if not mid_idx or acc + w <= mid_budget:
                        mid_idx.append(left)
                        acc += w
                        progressed = True
                    left -= 1
                if right < tail_start:
                    w = units[right]["words"]
                    if not mid_idx or acc + w <= mid_budget:
                        mid_idx.append(right)
                        acc += w
                        progressed = True
                    right += 1
                if not progressed:
                    break
            mid_idx.sort()

        chosen_sorted = sorted(set(head_idx + mid_idx + tail_idx))
        sampled_w = sum(units[i]["words"] for i in chosen_sorted)

        # Ghép lại theo đúng đoạn, chèn dấu lược bỏ chỗ nhảy quãng
        lines: list[str] = []
        cur_para = None
        cur_buf: list[str] = []
        prev_idx: int | None = None
        for idx in chosen_sorted:
            u = units[idx]
            if prev_idx is not None and idx > prev_idx + 1:
                if cur_buf:
                    lines.append(" ".join(cur_buf))
                    cur_buf = []
                lines.append("[... lược bớt phần lặp giữa văn bản để rút gọn độ dài ...]")
                cur_para = None
            if cur_para is not None and u["para"] != cur_para:
                lines.append(" ".join(cur_buf))
                cur_buf = []
            cur_para = u["para"]
            cur_buf.append(u["text"])
            prev_idx = idx
        if cur_buf:
            lines.append(" ".join(cur_buf))
        body = "\n".join(lines)
        parts.append(
            f"=== VĂN BẢN {d['n']} (trích mẫu ~{sampled_w}/{total_w} từ: đầu, giữa, cuối) ===\n{body}"
        )
    return "\n\n".join(parts)

def _annotate_partial_unit(u_text: str, spans: list[str]) -> str:
    """Đánh dấu riêng từng đoạn ý chính được chọn bên trong một đơn vị bằng cặp dấu `【...】`.

    Các span thuần dấu câu kết/ngắt (vd. `"."`, `"!"`, `"?"`, `","`, `";"`, `"”"`) đứng tách rời sau phần
    không được chọn (dùng để `join_excerpt_spans` nối sát cuối câu trích chọn) sẽ KHÔNG được bọc riêng
    thành `【.】` trơ trọi trên bản hiển thị gửi cho LLM biên soạn / G-Eval (`BUG-137`).
    """
    u_norm = norm(u_text)
    if not u_norm or not spans:
        return u_text
    out: list[str] = []
    cur = 0
    for sp in spans:
        found = _find_verbatim_span_in_unit(u_norm, norm(sp), cur)
        if found is None:
            return f"{EXTRACT_MARK_OPEN}{u_text}{EXTRACT_MARK_CLOSE}"
        s_i, e_i = found
        piece = u_norm[s_i:e_i]
        is_detached_punct = s_i > cur and len(piece) <= 4 and not any(ch.isalnum() for ch in piece)
        if s_i > cur:
            out.append(u_norm[cur:s_i])
        if is_detached_punct:
            out.append(piece)
        else:
            out.append(f"{EXTRACT_MARK_OPEN}{piece}{EXTRACT_MARK_CLOSE}")
        cur = e_i
    if cur < len(u_norm):
        out.append(u_norm[cur:])
    return "".join(out)

def annotated_source_text(
    data: dict,
    selections,
    extract_text: str | None = None,
    *,
    excerpts=None,
) -> str:
    """Gộp văn bản gốc và bản trích chọn thành 1 khối duy nhất bằng cặp dấu `【...】`.

    Trả về chuỗi rỗng nếu `selections` rỗng, không khớp nguyên văn `extract_text`
    (ví dụ người duyệt đã sửa tay bản trích chọn), hoặc văn bản gốc đã sẵn có dấu `【`/`】`.
    """
    if not selections:
        return ""
    sel, _ = normalize_selections(data, selections)
    if not any(sel.values()):
        return ""
    exc_map, _ = normalize_excerpts(data, selections, excerpts=excerpts)
    if extract_text is not None:
        assembled, _ = assemble_extract(data, sel, excerpts=exc_map)
        if nfc(assembled).strip() != nfc(extract_text).strip():
            return ""

    for d in data.get("docs") or []:
        for u in d.get("units") or []:
            t = u.get("text") or ""
            if EXTRACT_MARK_OPEN in t or EXTRACT_MARK_CLOSE in t:
                return ""

    parts: list[str] = []
    for d in data.get("docs") or []:
        dn = d["n"]
        chosen = set(sel.get(dn) or [])
        doc_exc = exc_map.get(dn) or {}
        paras: dict[int, list[dict]] = {}
        for u in d.get("units") or []:
            paras.setdefault(u["para"], []).append(u)
        para_lines: list[str] = []
        for para_units in paras.values():
            segs: list[str] = []
            run_chosen: bool | None = None
            run_texts: list[str] = []

            def _flush_run() -> None:
                nonlocal run_chosen, run_texts
                if run_texts:
                    chunk = " ".join(run_texts)
                    segs.append(
                        f"{EXTRACT_MARK_OPEN}{chunk}{EXTRACT_MARK_CLOSE}" if run_chosen else chunk
                    )
                run_chosen = None
                run_texts = []

            for u in para_units:
                uid = u["id"]
                is_c = uid in chosen
                if is_c and uid in doc_exc:
                    _flush_run()
                    segs.append(_annotate_partial_unit(u["text"], doc_exc[uid]))
                    continue
                if run_chosen is None:
                    run_chosen = is_c
                    run_texts = [u["text"]]
                elif is_c == run_chosen:
                    run_texts.append(u["text"])
                else:
                    _flush_run()
                    run_chosen = is_c
                    run_texts = [u["text"]]
            _flush_run()
            para_lines.append(" ".join(segs))
        body = "\n".join(para_lines)
        parts.append(f"=== VĂN BẢN {dn} ===\n{body}")
    return "\n\n".join(parts)
