"""Chia văn bản gốc thành đơn vị câu/đề mục và ghép bản trích chọn từ id.

Tái cấu trúc từ skill_ref/.../scripts/common.py (build_units), inspect_docx.py, build_extract.py.
"""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING
import unicodedata

from .docx_io import DocxError, check_filename_convention, detect_layout, filename_kind, load_table, row_text
from .textutil import bigrams, count_words, nfc, norm, split_sentences

if TYPE_CHECKING:
    from .models import DocSegment, DocumentBudget, UnitItem, UnitsData


def build_units(paras: list[str]) -> list[UnitItem]:
    """Chia các đoạn của một văn bản thành đơn vị đánh số từ 1."""
    units, uid, para_no = [], 0, 0
    for p in paras:
        if not p.strip():
            continue
        para_no += 1
        for s in split_sentences(p):
            uid += 1
            units.append({"id": uid, "para": para_no, "text": s, "words": count_words(s)})
    return units


def compute_budget(total: int, cfg: dict) -> DocumentBudget:
    g, e = cfg["grading"], cfg["extract"]
    return {
        "total_words": total,
        "extract_min": math.ceil(total * g["compress_min"]),
        "extract_max": math.floor(total * g["compress_max"]),
        "extract_target_low": round(total * e["target_low"]),
        "extract_target_high": round(total * e["target_high"]),
        "extract_target_mid": round(total * e["target"]),
        "target_low_pct": int(round(e["target_low"] * 100)),
        "target_high_pct": int(round(e["target_high"] * 100)),
        "target_mid_pct": int(round(e["target"] * 100)),
    }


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
            return None
        end = idx + sp_len
        left_ok = (idx == 0) or (not u_text[idx - 1].isalnum()) or (not span[0].isalnum())
        right_ok = (end == u_len) or (not u_text[end].isalnum()) or (not span[-1].isalnum())
        if left_ok and right_ok:
            return (idx, end)
        search_from = idx + 1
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
                piece = " ".join(doc_exc[i])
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


EXTRACT_MARK_OPEN = "【"
EXTRACT_MARK_CLOSE = "】"
_TOKEN_RE = re.compile(r"[0-9A-Za-zÀ-ỹđĐ]+", re.UNICODE)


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
    """Đánh dấu riêng từng đoạn ý chính được chọn bên trong một đơn vị bằng cặp dấu `【...】`."""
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
        if s_i > cur:
            out.append(u_norm[cur:s_i])
        out.append(f"{EXTRACT_MARK_OPEN}{u_norm[s_i:e_i]}{EXTRACT_MARK_CLOSE}")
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
    r"^(chương|phần|mục|điều|khoản|bước|bài|tiết|phụ\s+lục)\s+(\d{1,2}|[IVXLCDM]{1,5})\b(?:\s*[\.\:\)\-–—]|$)",
    re.IGNORECASE,
)
_SUB_BULLET_RE = re.compile(r"^\s*[-–—•·+▪▫●○◆◇■□►▸*]\s*\S")
_DECO_STARTER_CHARS = frozenset("*#▪▫●○◆◇■□►▸»«✓✔➤➜➢")
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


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
                rest = t[mk.end():].strip()
                return {
                    "family": "keyword",
                    "group_key": ("keyword", kw),
                    "level": 1,
                    "num": num,
                    "delim": kw,
                    "label": f"{mk.group(1).strip()} {raw_num}",
                    "bare": not rest,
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
    for u in units:
        if para_counts[u.get("para")] != 1:
            raw_info.append(None)
            continue
        w = int(u.get("words") or count_words(u.get("text") or ""))
        raw_info.append(_classify_heading_unit(u.get("text") or "", w))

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

    # Phân tích marker đánh số cho từng đơn vị (bỏ qua khối TOC phẳng)
    parsed: list[dict | None] = [None] * n
    for idx, u in enumerate(units):
        if idx in toc_indices:
            continue
        txt = u.get("text") or ""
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
            if not missing_opening and not missing_internal:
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
            if not opening_broken and not internal_broken:
                continue

            opening_words = sum(
                int(it.get("lead_words") or it.get("words") or 0) for it in missing_opening
            )
            opening_fits = (max_words is None) or (opening_words <= max_words)
            severe = bool(
                not has_query
                and (
                    (opening_broken and opening_fits)
                    or (
                        fits_budget
                        and internal_broken
                        and (len(sel_nums) >= 3 or len(sel_nums) * 2 >= len(seq))
                    )
                )
            )
            gaps.append({
                "doc": dn,
                "first_src": first_src,
                "first_selected": first_sel,
                "first_selected_label": sel_items[0]["label"],
                "src_nums": src_nums,
                "selected_nums": sel_nums,
                "missing_opening": [it["label"] for it in missing_opening] if opening_broken else [],
                "missing_opening_uids": [int(it["uid"]) for it in missing_opening] if opening_broken else [],
                "missing_internal": [it["label"] for it in missing_internal] if internal_broken else [],
                "missing_internal_uids": [int(it["uid"]) for it in missing_internal] if internal_broken else [],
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


def trim_extract_selections(
    data: dict,
    selections,
    max_words: int,
    *,
    target_words: int | None = None,
    min_words: int = 0,
    excerpts=None,
) -> tuple[dict[int, list[int]], bool]:
    """Tự động cắt tỉa cục bộ danh sách câu trích chọn khi vượt trần `max_words` (không tốn RPD).

    Ưu tiên giữ lại các câu có độ trọng tâm cao (bigram tần suất cao, vị trí đầu bài,
    khớp truy vấn `query`, và bám sát gợi ý `ai_extract`), bảo vệ đề mục đánh số của các
    mục còn câu nội dung được chọn VÀ bảo vệ toàn vẹn mạch các câu mở đầu mục đánh số (`1., 2., ...`)
    bằng cách tỉa các câu giải thích/chi tiết phụ trước, đồng thời bảo toàn tối thiểu 1 câu đại diện
    cho mỗi văn bản ở file đa văn bản và giữ đúng thứ tự gốc.
    """
    sel, _ = normalize_selections(data, selections)
    if not any(sel.values()) or max_words <= 0:
        return sel, False
    exc_map, _ = normalize_excerpts(data, selections, excerpts=excerpts)

    cur_text, _ = assemble_extract(data, sel, excerpts=exc_map)
    cur_words = count_words(cur_text)
    if cur_words <= max_words:
        return sel, False

    goal = min(max_words, target_words) if (target_words and target_words > 0) else max_words
    if min_words > 0 and min_words <= max_words:
        goal = max(goal, min_words)

    # Nhận diện đề mục cấu trúc và chuỗi mục đánh số theo từng văn bản
    doc_heading_descendants: dict[int, dict[int, set[int]]] = {}
    doc_seq_leads: dict[int, set[int]] = {}
    doc_seq_opening_leads: dict[int, set[int]] = {}
    doc_standalone_seq_bodies: dict[int, dict[int, set[int]]] = {}
    doc_standalone_init_has_body: dict[int, set[int]] = {}

    for d in data.get("docs") or []:
        dn = d["n"]
        units = d.get("units") or []
        chosen_init = set(sel.get(dn) or [])
        _, _, h_desc = detect_doc_section_headings(units)
        if h_desc:
            doc_heading_descendants[dn] = h_desc
        seqs = detect_doc_numbered_sequences(units)
        if seqs:
            leads: set[int] = set()
            openings: set[int] = set()
            sa_bodies: dict[int, set[int]] = {}
            sa_has_body: set[int] = set()
            for seq in seqs:
                for it in seq:
                    uid = int(it["uid"])
                    if uid not in chosen_init:
                        continue
                    leads.add(uid)
                    paired = it.get("paired_title_uid")
                    if paired is not None and int(paired) in chosen_init:
                        leads.add(int(paired))
                    if int(it["num"]) in (1, 2):
                        openings.add(uid)
                        if paired is not None and int(paired) in chosen_init:
                            openings.add(int(paired))
                    if it.get("standalone"):
                        bset = set(int(b) for b in (it.get("body_uids") or []))
                        sa_bodies[uid] = bset
                        if bset & chosen_init:
                            sa_has_body.add(uid)
            if leads:
                doc_seq_leads[dn] = leads
            if openings:
                doc_seq_opening_leads[dn] = openings
            if sa_bodies:
                doc_standalone_seq_bodies[dn] = sa_bodies
            if sa_has_body:
                doc_standalone_init_has_body[dn] = sa_has_body

    # Tính điểm trọng tâm (salience) tương đồng heuristic ROUGE-2
    all_src_bi: list[tuple[str, str]] = []
    for d in data.get("docs") or []:
        for u in d.get("units") or []:
            all_src_bi.extend(bigrams(u["text"]))
    freq = Counter(all_src_bi)
    q_toks = set(_lower_tokens(data.get("query") or ""))
    ai_ext = (data.get("ai_extract") or "").strip()
    ai_bi_set = set(bigrams(ai_ext)) if (ai_ext and count_words(ai_ext) >= 15) else set()

    scored: list[tuple[float, int, int, int, int]] = []
    # (score, -words, -idx, doc_n, uid) -> tăng dần: thấp điểm nhất bị loại trước
    unit_words: dict[tuple[int, int], int] = {}
    for d in data.get("docs") or []:
        dn = d["n"]
        chosen = set(sel.get(dn) or [])
        if not chosen:
            continue
        doc_exc = exc_map.get(dn) or {}
        for idx, u in enumerate(d.get("units") or []):
            uid = u["id"]
            if uid not in chosen:
                continue
            eff_text = " ".join(doc_exc[uid]) if uid in doc_exc else u["text"]
            w = count_words(eff_text) if uid in doc_exc else int(u.get("words") or count_words(eff_text))
            unit_words[(dn, uid)] = w
            u_bi = bigrams(eff_text)
            if u_bi:
                centrality = sum(freq[b] for b in u_bi) / (len(u_bi) ** 0.85)
            else:
                centrality = 0.0
            if idx < 3:
                centrality *= 1.25
            if q_toks and (q_toks & set(_lower_tokens(eff_text))):
                centrality *= 1.35
            if ai_bi_set and u_bi:
                overlap_ratio = sum(1 for b in u_bi if b in ai_bi_set) / len(u_bi)
                centrality *= (1.0 + 1.5 * overlap_ratio)
            scored.append((centrality, -w, -idx, dn, uid))

    scored.sort()
    active: dict[int, set[int]] = {dn: set(ids) for dn, ids in sel.items() if ids}
    n_docs_with_sel = len(active)
    est_words = cur_words
    changed = False

    def _is_active_heading(dn: int, uid: int) -> bool:
        h_desc = doc_heading_descendants.get(dn)
        if not h_desc or uid not in h_desc:
            return False
        ids_set = active.get(dn)
        if not ids_set:
            return False
        return bool(h_desc[uid] & ids_set)

    def _is_seq_lead(dn: int, uid: int) -> bool:
        return uid in (doc_seq_leads.get(dn) or ())

    def _is_seq_opening(dn: int, uid: int) -> bool:
        return uid in (doc_seq_opening_leads.get(dn) or ())

    def _is_last_body_of_standalone_seq(dn: int, uid: int) -> bool:
        sa_map = doc_standalone_seq_bodies.get(dn)
        ids_set = active.get(dn)
        if not sa_map or not ids_set:
            return False
        for h_uid, bset in sa_map.items():
            if h_uid in ids_set and uid in bset:
                if len(bset & ids_set) <= 1:
                    return True
        return False

    def _try_drop_pass(
        *,
        allow_under_min: bool,
        allow_empty_doc: bool,
        allow_drop_active_heading: bool,
        allow_drop_seq_lead: bool,
        allow_drop_seq_opening: bool,
        allow_drop_last_sa_body: bool,
        stop_at: int,
    ) -> None:
        nonlocal est_words, changed
        for _, _, _, dn, uid in scored:
            if est_words <= stop_at:
                break
            ids_set = active.get(dn)
            if not ids_set or uid not in ids_set:
                continue
            if not allow_drop_active_heading and _is_active_heading(dn, uid):
                continue
            if not allow_drop_seq_opening and _is_seq_opening(dn, uid):
                continue
            if not allow_drop_seq_lead and _is_seq_lead(dn, uid):
                continue
            if not allow_drop_last_sa_body and _is_last_body_of_standalone_seq(dn, uid):
                continue
            if not allow_empty_doc and n_docs_with_sel > 1 and len(ids_set) <= 1:
                continue
            if len(ids_set) <= 1 and sum(len(v) for v in active.values()) <= 1:
                continue
            w = unit_words.get((dn, uid), 0)
            if not allow_under_min and min_words > 0 and (est_words - w) < min_words:
                continue
            ids_set.remove(uid)
            est_words -= w
            changed = True

    # Pass 1: hạ về mức mục tiêu (vd 45%) — tỉa các câu phụ/giải thích trước, bảo vệ nguyên vẹn
    # đề mục có nội dung, toàn bộ mạch đầu mục đánh số (1., 2., ...) và tối thiểu 1 câu thân bài cho mỗi đề mục độc lập
    _try_drop_pass(
        allow_under_min=False,
        allow_empty_doc=False,
        allow_drop_active_heading=False,
        allow_drop_seq_lead=False,
        allow_drop_seq_opening=False,
        allow_drop_last_sa_body=False,
        stop_at=goal,
    )
    # Pass 2: nếu vẫn > max_words (50%), nới min_words/empty_doc nhưng vẫn giữ đề mục & đầu mục đánh số
    if est_words > max_words:
        _try_drop_pass(
            allow_under_min=True,
            allow_empty_doc=False,
            allow_drop_active_heading=False,
            allow_drop_seq_lead=False,
            allow_drop_seq_opening=False,
            allow_drop_last_sa_body=False,
            stop_at=max_words,
        )
    if est_words > max_words:
        _try_drop_pass(
            allow_under_min=True,
            allow_empty_doc=True,
            allow_drop_active_heading=False,
            allow_drop_seq_lead=False,
            allow_drop_seq_opening=False,
            allow_drop_last_sa_body=False,
            stop_at=max_words,
        )
    # Pass 2b: cho phép giảm câu thân bài cuối của đề mục độc lập nếu buộc phải nén thêm
    if est_words > max_words:
        _try_drop_pass(
            allow_under_min=True,
            allow_empty_doc=True,
            allow_drop_active_heading=False,
            allow_drop_seq_lead=False,
            allow_drop_seq_opening=False,
            allow_drop_last_sa_body=True,
            stop_at=max_words,
        )
    # Pass 3: nếu ngay cả các đầu mục đánh số cũng vượt 50%, ưu tiên giữ mục mở đầu (1., 2.) và tỉa các mục sau ít trọng tâm
    if est_words > max_words:
        _try_drop_pass(
            allow_under_min=True,
            allow_empty_doc=True,
            allow_drop_active_heading=False,
            allow_drop_seq_lead=True,
            allow_drop_seq_opening=False,
            allow_drop_last_sa_body=True,
            stop_at=max_words,
        )
    # Pass 4 (bất đắc dĩ): chỉ chạm vào mục mở đầu / đề mục đang có nội dung nếu mọi cách khác đều không hạ được <= max_words
    if est_words > max_words:
        _try_drop_pass(
            allow_under_min=True,
            allow_empty_doc=True,
            allow_drop_active_heading=True,
            allow_drop_seq_lead=True,
            allow_drop_seq_opening=True,
            allow_drop_last_sa_body=True,
            stop_at=max_words,
        )

    # Dọn tiêu đề độc lập rỗng (ban đầu có câu thân bài nhưng bị cắt sạch hết thân bài ở Pass 2b–4)
    if changed:
        for dn, sa_has in doc_standalone_init_has_body.items():
            ids_set = active.get(dn)
            sa_map = doc_standalone_seq_bodies.get(dn) or {}
            if not ids_set:
                continue
            for h_uid in sorted(sa_has):
                if h_uid in ids_set and not (sa_map.get(h_uid, set()) & ids_set):
                    w = unit_words.get((dn, h_uid), 0)
                    if len(ids_set) > 1 and (min_words <= 0 or est_words - w >= min_words):
                        ids_set.remove(h_uid)
                        est_words -= w

    trimmed = {dn: sorted(ids) for dn, ids in active.items() if ids}
    # Đối chiếu lại bằng count_words thực tế sau khi ghép; cắt thêm nếu còn dư vài từ do nối câu
    if changed:
        actual_text, _ = assemble_extract(data, trimmed, excerpts=exc_map)
        actual_words = count_words(actual_text)
        if actual_words > max_words:
            est_words = actual_words
            _try_drop_pass(
                allow_under_min=True,
                allow_empty_doc=False,
                allow_drop_active_heading=False,
                allow_drop_seq_lead=False,
                allow_drop_seq_opening=False,
                allow_drop_last_sa_body=True,
                stop_at=max_words,
            )
            if est_words > max_words:
                _try_drop_pass(
                    allow_under_min=True,
                    allow_empty_doc=True,
                    allow_drop_active_heading=False,
                    allow_drop_seq_lead=True,
                    allow_drop_seq_opening=False,
                    allow_drop_last_sa_body=True,
                    stop_at=max_words,
                )
            if est_words > max_words:
                _try_drop_pass(
                    allow_under_min=True,
                    allow_empty_doc=True,
                    allow_drop_active_heading=True,
                    allow_drop_seq_lead=True,
                    allow_drop_seq_opening=True,
                    allow_drop_last_sa_body=True,
                    stop_at=max_words,
                )
            trimmed = {dn: sorted(ids) for dn, ids in active.items() if ids}
    return trimmed, changed


def split_unit_in_data(
    data: dict,
    doc_n: int,
    unit_id: int,
    split_pos: int,
    cfg: dict,
) -> tuple[dict, tuple[int, int]]:
    """Tách 1 đơn vị câu trong `units_data` thành 2 đơn vị liên tiếp cùng đoạn và đánh số lại.

    Trả về `(new_data, (unit_id, unit_id + 1))`. Không làm thay đổi trực tiếp `data` đầu vào.
    """
    import copy

    new_data = copy.deepcopy(data)
    target_doc = None
    for d in new_data.get("docs") or []:
        if int(d.get("n", 0)) == int(doc_n):
            target_doc = d
            break
    if target_doc is None:
        raise ValueError(f"Không tìm thấy văn bản số {doc_n}.")

    units = target_doc.get("units") or []
    idx = None
    for i, u in enumerate(units):
        if int(u.get("id", 0)) == int(unit_id):
            idx = i
            break
    if idx is None:
        raise ValueError(f"Văn bản {doc_n} không có đơn vị số {unit_id}.")

    orig = units[idx]
    raw_text = str(orig.get("text") or "")
    pos = int(split_pos)
    if pos <= 0 or pos >= len(raw_text):
        raise ValueError(f"Vị trí tách ({pos}) phải nằm trong khoảng 1..{max(1, len(raw_text) - 1)}.")

    left = norm(raw_text[:pos])
    right = norm(raw_text[pos:])
    if not left or not right:
        raise ValueError("Cả hai nửa sau khi tách đều phải có nội dung.")

    para_no = int(orig.get("para", 1))
    u1 = {"id": 0, "para": para_no, "text": left, "words": count_words(left)}
    u2 = {"id": 0, "para": para_no, "text": right, "words": count_words(right)}
    new_units = units[:idx] + [u1, u2] + units[idx + 1:]
    for new_id, u in enumerate(new_units, start=1):
        u["id"] = new_id
    target_doc["units"] = new_units
    target_doc["words"] = sum(int(u.get("words", 0)) for u in new_units)

    total = sum(int(d.get("words", 0)) for d in (new_data.get("docs") or []))
    new_data["budget"] = compute_budget(total, cfg)
    return new_data, (idx + 1, idx + 2)


def shift_selections_after_split(selections: dict | None, doc_n: int, unit_id: int) -> dict[str, list[int]]:
    """Dịch chuyển danh sách `selections` sau khi tách `unit_id` của `doc_n` thành `(unit_id, unit_id + 1)`.

    Nếu `unit_id` đang được chọn thì giữ chọn cả 2 nửa mới để không làm mất nội dung bản trích chọn.
    """
    out: dict[str, list[int]] = {}
    for k, vals in (selections or {}).items():
        try:
            dn = int(k)
        except (TypeError, ValueError):
            continue
        clean: list[int] = []
        for raw_id in (vals or []):
            try:
                uid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if dn == int(doc_n):
                if uid < int(unit_id):
                    clean.append(uid)
                elif uid == int(unit_id):
                    clean.append(uid)
                    clean.append(uid + 1)
                else:
                    clean.append(uid + 1)
            else:
                clean.append(uid)
        out[str(dn)] = sorted(set(clean))
    return out
