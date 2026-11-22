"""Chia văn bản gốc thành đơn vị câu/đề mục và ghép bản trích chọn từ id.

Tái cấu trúc từ skill_ref/.../scripts/common.py (build_units), inspect_docx.py, build_extract.py.
"""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING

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


def normalize_selections(data: dict, selections) -> tuple[dict[int, list[int]], list[str]]:
    """Chuẩn hóa lựa chọn {doc_n: [ids]} hoặc [{doc, ids}], trả về (lựa chọn hợp lệ, lỗi)."""
    if isinstance(selections, list):
        sel: dict[int, set[int]] = {}
        for item in selections:
            sel.setdefault(int(item["doc"]), set()).update(int(i) for i in item.get("ids", []))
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


def assemble_extract(data: dict, selections) -> tuple[str, dict]:
    """Ghép nguyên văn các đơn vị đã chọn theo đúng thứ tự gốc.

    Các câu cùng đoạn được nối trên một dòng; đoạn khác/văn bản khác xuống dòng.
    """
    sel, _ = normalize_selections(data, selections)
    out_lines: list[str] = []
    per_doc: dict[int, int] = {}
    for d in data["docs"]:
        ids = sel.get(d["n"]) or []
        if not ids:
            continue
        units = {u["id"]: u for u in d["units"]}
        cur_para, cur, words = None, [], 0
        for i in ids:
            u = units[i]
            words += u["words"]
            if cur_para is not None and u["para"] != cur_para:
                out_lines.append(" ".join(cur))
                cur = []
            cur_para = u["para"]
            cur.append(u["text"])
        if cur:
            out_lines.append(" ".join(cur))
        per_doc[d["n"]] = words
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


def annotated_source_text(data: dict, selections, extract_text: str | None = None) -> str:
    """Gộp văn bản gốc và bản trích chọn thành 1 khối duy nhất bằng cặp dấu `【...】`.

    Trả về chuỗi rỗng nếu `selections` rỗng, không khớp nguyên văn `extract_text`
    (ví dụ người duyệt đã sửa tay bản trích chọn), hoặc văn bản gốc đã sẵn có dấu `【`/`】`.
    """
    if not selections:
        return ""
    sel, _ = normalize_selections(data, selections)
    if not any(sel.values()):
        return ""
    if extract_text is not None:
        assembled, _ = assemble_extract(data, sel)
        if nfc(assembled).strip() != nfc(extract_text).strip():
            return ""

    for d in data.get("docs") or []:
        for u in d.get("units") or []:
            t = u.get("text") or ""
            if EXTRACT_MARK_OPEN in t or EXTRACT_MARK_CLOSE in t:
                return ""

    parts: list[str] = []
    for d in data.get("docs") or []:
        chosen = set(sel.get(d["n"]) or [])
        paras: dict[int, list[dict]] = {}
        for u in d.get("units") or []:
            paras.setdefault(u["para"], []).append(u)
        para_lines: list[str] = []
        for para_units in paras.values():
            segs: list[str] = []
            run_chosen: bool | None = None
            run_texts: list[str] = []
            for u in para_units:
                is_c = u["id"] in chosen
                if run_chosen is None:
                    run_chosen = is_c
                    run_texts = [u["text"]]
                elif is_c == run_chosen:
                    run_texts.append(u["text"])
                else:
                    chunk = " ".join(run_texts)
                    segs.append(f"{EXTRACT_MARK_OPEN}{chunk}{EXTRACT_MARK_CLOSE}" if run_chosen else chunk)
                    run_chosen = is_c
                    run_texts = [u["text"]]
            if run_texts:
                chunk = " ".join(run_texts)
                segs.append(f"{EXTRACT_MARK_OPEN}{chunk}{EXTRACT_MARK_CLOSE}" if run_chosen else chunk)
            para_lines.append(" ".join(segs))
        body = "\n".join(para_lines)
        parts.append(f"=== VĂN BẢN {d['n']} ===\n{body}")
    return "\n\n".join(parts)


def trim_extract_selections(
    data: dict,
    selections,
    max_words: int,
    *,
    target_words: int | None = None,
    min_words: int = 0,
) -> tuple[dict[int, list[int]], bool]:
    """Tự động cắt tỉa cục bộ danh sách câu trích chọn khi vượt trần `max_words` (không tốn RPD).

    Ưu tiên giữ lại các câu có độ trọng tâm cao (bigram tần suất cao, vị trí đầu bài,
    khớp truy vấn `query`, và bám sát gợi ý `ai_extract`), đồng thời bảo toàn tối thiểu
    1 câu đại diện cho mỗi văn bản ở file đa văn bản và giữ đúng thứ tự gốc.
    """
    sel, _ = normalize_selections(data, selections)
    if not any(sel.values()) or max_words <= 0:
        return sel, False

    cur_text, _ = assemble_extract(data, sel)
    cur_words = count_words(cur_text)
    if cur_words <= max_words:
        return sel, False

    goal = min(max_words, target_words) if (target_words and target_words > 0) else max_words
    if min_words > 0 and min_words <= max_words:
        goal = max(goal, min_words)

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
        for idx, u in enumerate(d.get("units") or []):
            uid = u["id"]
            if uid not in chosen:
                continue
            w = int(u.get("words") or count_words(u["text"]))
            unit_words[(dn, uid)] = w
            u_bi = bigrams(u["text"])
            if u_bi:
                centrality = sum(freq[b] for b in u_bi) / (len(u_bi) ** 0.85)
            else:
                centrality = 0.0
            if idx < 3:
                centrality *= 1.25
            if q_toks and (q_toks & set(_lower_tokens(u["text"]))):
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

    def _try_drop_pass(*, allow_under_min: bool, allow_empty_doc: bool, stop_at: int) -> None:
        nonlocal est_words, changed
        for _, _, _, dn, uid in scored:
            if est_words <= stop_at:
                break
            ids_set = active.get(dn)
            if not ids_set or uid not in ids_set:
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

    # Pass 1: hạ về mức mục tiêu (vd 45%) mà vẫn bảo vệ >= min_words và đại diện đa văn bản
    _try_drop_pass(allow_under_min=False, allow_empty_doc=False, stop_at=goal)
    # Pass 2: nếu vẫn > max_words (50%), nới điều kiện để đảm bảo không vượt trần cứng
    if est_words > max_words:
        _try_drop_pass(allow_under_min=True, allow_empty_doc=False, stop_at=max_words)
    if est_words > max_words:
        _try_drop_pass(allow_under_min=True, allow_empty_doc=True, stop_at=max_words)

    trimmed = {dn: sorted(ids) for dn, ids in active.items() if ids}
    # Đối chiếu lại bằng count_words thực tế sau khi ghép; cắt thêm nếu còn dư vài từ do nối câu
    if changed:
        actual_text, _ = assemble_extract(data, trimmed)
        actual_words = count_words(actual_text)
        if actual_words > max_words:
            est_words = actual_words
            _try_drop_pass(allow_under_min=True, allow_empty_doc=False, stop_at=max_words)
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
