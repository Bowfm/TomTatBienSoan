"""Xây dựng đơn vị câu/đề mục, tính ngân sách từ, ghép trích chọn và chú thích văn bản gốc."""
from __future__ import annotations

from collections import Counter
import hashlib
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING

from ..docx_io import DocxError, check_filename_convention, detect_layout, filename_kind, load_table, row_text
from ..textutil import bigrams, count_words, nfc, norm, split_sentences

if TYPE_CHECKING:
    from ..models import DocSegment, DocumentBudget, UnitItem, UnitsData

EXTRACT_MARK_OPEN = "【"
EXTRACT_MARK_CLOSE = "】"
_TOKEN_RE = re.compile(r"[0-9A-Za-zÀ-ỹđĐ]+", re.UNICODE)


def units_content_digest(units_data: dict) -> bytes:
    """Băm nội dung `docs`/`units` để làm khóa cache nhất quán giữa checks/suspicious và memory."""
    parts: list[str] = []
    for d in units_data.get("docs") or ():
        parts.append("\x1e")
        for u in d.get("units") or ():
            parts.append(f"{u.get('words', 0)}\x1f{u.get('text', '')}")
    return hashlib.blake2b("\x1d".join(parts).encode("utf-8"), digest_size=16).digest()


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
