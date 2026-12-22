"""Cắt tỉa tự động bản trích chọn vượt ngân sách và tách câu thủ công trên units.json."""
from __future__ import annotations

from collections import Counter

from ..textutil import bigrams, count_words, nfc, norm
from .core import _lower_tokens, assemble_extract, compute_budget, join_excerpt_spans, normalize_excerpts, normalize_selections
from .structure import (
    _parse_numbered_item_marker,
    detect_doc_numbered_sequences,
    detect_doc_section_headings,
)


def trim_extract_selections(
    data: dict,
    selections,
    max_words: int,
    *,
    target_words: int | None = None,
    min_words: int = 0,
    excerpts=None,
    soft_only: bool = False,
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
    doc_colon_lead_bodies: dict[int, dict[int, set[int]]] = {}
    doc_colon_init_has_body: dict[int, set[int]] = {}

    for d in data.get("docs") or []:
        dn = d["n"]
        units = d.get("units") or []
        chosen_init = set(sel.get(dn) or [])
        doc_exc_init = exc_map.get(dn) or {}
        _, _, h_desc = detect_doc_section_headings(units)
        if h_desc:
            doc_heading_descendants[dn] = h_desc
        # Nhận diện câu dẫn kết thúc bằng dấu hai chấm (`:`) có thân bài đi liền sau (tránh cắt cụt chỉ còn câu dẫn `:`)
        sorted_chosen = sorted(chosen_init)
        if len(sorted_chosen) >= 2:
            u_text_map = {
                int(u["id"]): (
                    join_excerpt_spans(doc_exc_init[int(u["id"])])
                    if int(u["id"]) in doc_exc_init
                    else str(u.get("text") or "")
                ).strip()
                for u in units
            }
            c_bodies: dict[int, set[int]] = {}
            c_has_body: set[int] = set()
            for pos_i, cid in enumerate(sorted_chosen[:-1]):
                if not u_text_map.get(cid, "").endswith(":"):
                    continue
                bset: set[int] = set()
                for nxt_id in sorted_chosen[pos_i + 1:]:
                    if h_desc and nxt_id in h_desc:
                        break
                    nxt_t = u_text_map.get(nxt_id, "")
                    if nxt_t.endswith(":"):
                        break
                    bset.add(nxt_id)
                if bset:
                    c_bodies[cid] = bset
                    c_has_body.add(cid)
            if c_bodies:
                doc_colon_lead_bodies[dn] = c_bodies
            if c_has_body:
                doc_colon_init_has_body[dn] = c_has_body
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

    # Tính điểm trọng tâm (salience) tương đồng heuristic ROUGE-2 (lọc từ hư câu truy vấn theo BUG-154)
    from ..checks.scoring import extract_query_signals

    all_src_bi: list[tuple[str, str]] = []
    for d in data.get("docs") or []:
        for u in d.get("units") or []:
            all_src_bi.extend(bigrams(u["text"]))
    freq = Counter(all_src_bi)
    q_toks, q_bigrams = extract_query_signals(data.get("query") or "")
    ai_ext = (data.get("ai_extract") or "").strip()
    budget_d = data.get("budget") or {}
    total_doc_words = int(budget_d.get("total_words") or 0)
    b_high = int(budget_d.get("extract_target_high") or 0)
    ai_words_cap = max(
        650,
        round(b_high * 1.25) if b_high > 0 else round(total_doc_words * 0.20),
    )
    ai_w = count_words(ai_ext) if ai_ext else 0
    ai_sane = bool(
        ai_ext
        and ai_w >= 15
        and (not total_doc_words or (0.10 <= (ai_w / total_doc_words) <= 0.50 and ai_w <= ai_words_cap))
    )
    ai_bi_set = set(bigrams(ai_ext)) if ai_sane else set()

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
            eff_text = join_excerpt_spans(doc_exc[uid]) if uid in doc_exc else u["text"]
            w = count_words(eff_text) if uid in doc_exc else int(u.get("words") or count_words(eff_text))
            unit_words[(dn, uid)] = w
            u_bi = bigrams(eff_text)
            if u_bi:
                centrality = sum(freq[b] for b in u_bi) / (len(u_bi) ** 0.85)
            else:
                centrality = 0.0
            if idx < 3:
                centrality *= 1.25
            if q_toks:
                u_tok_set = set(_lower_tokens(eff_text))
                q_t_hits = len(q_toks & u_tok_set)
                q_b_hits = len(q_bigrams & set(u_bi)) if (q_bigrams and u_bi) else 0
                if q_t_hits or q_b_hits:
                    centrality *= (1.0 + 0.45 * min(q_t_hits, 8) + 0.85 * min(q_b_hits, 4))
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
        if not ids_set:
            return False
        if sa_map:
            for h_uid, bset in sa_map.items():
                if h_uid in ids_set and uid in bset:
                    if len(bset & ids_set) <= 1:
                        return True
        c_map = doc_colon_lead_bodies.get(dn)
        if c_map:
            for c_uid, bset in c_map.items():
                if c_uid in ids_set and uid in bset:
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

    # Pass 1: hạ về mức mục tiêu (vd 35% hoặc trần bài dài) — tỉa các câu phụ/giải thích trước, bảo vệ nguyên vẹn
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
    if not soft_only:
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

    # Dọn tiêu đề độc lập rỗng và câu dẫn kết thúc bằng `:` bị cụt thân bài (khi Pass 2b–4 buộc phải cắt sạch thân bài)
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
        for dn, c_has in doc_colon_init_has_body.items():
            ids_set = active.get(dn)
            c_map = doc_colon_lead_bodies.get(dn) or {}
            if not ids_set:
                continue
            for c_uid in sorted(c_has):
                if c_uid in ids_set and not (c_map.get(c_uid, set()) & ids_set):
                    w = unit_words.get((dn, c_uid), 0)
                    if len(ids_set) > 1 and (min_words <= 0 or est_words - w >= min_words):
                        ids_set.remove(c_uid)
                        est_words -= w

    trimmed = {dn: sorted(ids) for dn, ids in active.items() if ids}
    # Đối chiếu lại bằng count_words thực tế sau khi ghép; cắt thêm nếu còn dư vài từ do nối câu (chỉ với hard trim)
    if changed and not soft_only:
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
