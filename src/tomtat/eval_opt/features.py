"""Trích xuất đặc trưng định lượng (0 API) cho kho bài đã chấm (`eval_opt`) và chuẩn hóa cắt mẫu theo câu."""
from __future__ import annotations

from collections import Counter
import re

from ..checks.abstract_checks import BULLET_RE, DEC_POINT_RE, NUM_RE
from ..checks.core import ERROR, WARNING, _tokens_lower, is_heading_like
from ..checks.extract_checks import _match_extract_to_source
from ..checks.feedback import run_checks
from ..checks.scoring import (
    _build_query_focused_pseudo_bigrams,
    _build_submodular_pseudo_bigrams,
    estimate_bartscore,
    estimate_rouge2,
    extract_query_signals,
    has_sane_ai_extract,
)
from ..textutil import (
    bigrams,
    count_words,
    find_excessive_critical_framing,
    find_ocr_glued_noise,
    lines_of,
    nfc,
    split_sentences,
)
from ..units import detect_doc_section_headings, find_extract_numbered_sequence_gaps


_SENT_BOUNDARY_RE = re.compile(r'[.!?…]["”’\')\]]*(?=\s|$)')
_THIRD_PERSON_RE = re.compile(
    r"\b(?:tác\s+giả|bài\s+viết|người\s+viết|theo\s+(?:tác\s+giả|bài\s+viết|nguồn|nhận\s+định|báo\s+cáo)|"
    r"cho\s+rằng|cho\s+là|nhận\s+định|cáo\s+buộc|chỉ\s+trích|lập\s+luận|nêu\s+quan\s+điểm|khẳng\s+định|"
    r"phản\s+bác|bác\s+bỏ|nhấn\s+mạnh)\b",
    re.IGNORECASE | re.UNICODE,
)
_QUOTED_SPAN_RE = re.compile(r'(?:"[^"\n]{2,120}"|“[^”\n]{2,120}”)')


def length_bucket(total_words: int) -> str:
    """Phân bậc độ dài văn bản gốc thống nhất giữa kho đánh giá, hiệu chỉnh và truy xuất."""
    tw = int(total_words or 0)
    if tw < 500:
        return "<500"
    if tw < 1000:
        return "500-999"
    if tw < 1500:
        return "1000-1499"
    if tw < 2500:
        return "1500-2499"
    if tw < 4000:
        return "2500-3999"
    return ">=4000"


def truncate_on_sentence_boundary(text: str | None, max_chars: int) -> str:
    """Cắt đoạn văn sạch theo đúng ranh giới đoạn/câu hoàn chỉnh (tuyệt đối không cắt cụt giữa câu/từ)."""
    raw = nfc(str(text or "")).strip()
    if not raw or max_chars <= 0 or len(raw) <= max_chars:
        return raw

    window = raw[:max_chars]
    min_keep = int(max_chars * 0.55)

    # 1. Ưu tiên ranh giới kết thúc đoạn văn (\n) nếu nằm trong [55%, 100%]
    nl_pos = window.rfind("\n")
    if nl_pos >= min_keep:
        cand = window[:nl_pos].rstrip()
        if cand:
            return cand

    # 2. Tìm dấu kết câu cuối cùng nằm trong [55%, 100%]
    last_end = -1
    for m in _SENT_BOUNDARY_RE.finditer(window):
        if m.end() >= min_keep:
            last_end = m.end()
    if last_end >= min_keep:
        return window[:last_end].rstrip()

    # 3. Nếu câu quá dài (hiếm): tìm bất kỳ dấu kết câu hoặc xuống dòng nào >= 35%
    soft_min = int(max_chars * 0.35)
    if nl_pos >= soft_min:
        cand = window[:nl_pos].rstrip()
        if cand:
            return cand
    for m in _SENT_BOUNDARY_RE.finditer(window):
        if m.end() >= soft_min:
            last_end = m.end()
    if last_end >= soft_min:
        return window[:last_end].rstrip()

    # 4. Phương án cuối: cắt đúng ranh giới từ (không cắt giữa chữ)
    sp = window.rfind(" ")
    if sp >= soft_min:
        return window[:sp].rstrip(" ,;:-–—")
    return window.rstrip()


def _bigram_prf(cand_bi: list[tuple[str, str]], ref_bi: list[tuple[str, str]]) -> tuple[float, float, float]:
    """Trả về `(precision, recall, f1)` trên đa tập bigram (thang 0..1)."""
    if not cand_bi or not ref_bi:
        return 0.0, 0.0, 0.0
    c_cnt = Counter(cand_bi)
    r_cnt = Counter(ref_bi)
    overlap = sum(min(c_cnt[b], r_cnt[b]) for b in c_cnt)
    prec = overlap / len(cand_bi)
    rec = overlap / len(ref_bi)
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0.0 else 0.0
    return prec, rec, f1


def compute_rouge2_components(units_data: dict, extract: str) -> dict[str, float | None]:
    """Tách rõ từng thành phần ước lượng ROUGE-2 (thang 0..100) phục vụ kiểm định & dự báo rủi ro."""
    ext_bi = bigrams(extract)
    out: dict[str, float | None] = {
        "r2_est_current": estimate_rouge2(units_data, extract),
        "r2_vs_ai_extract": None,
        "r2_vs_ai_extract_raw": None,
        "r2_vs_ai_precision": None,
        "r2_vs_ai_recall": None,
        "r2_global": 0.0,
        "r2_submodular": 0.0,
        "r2_query": None,
    }
    if not ext_bi:
        return out

    ai_ext = str(units_data.get("ai_extract") or "").strip()
    if ai_ext:
        ai_bi = bigrams(ai_ext)
        if ai_bi:
            prec, rec, f1 = _bigram_prf(ext_bi, ai_bi)
            out["r2_vs_ai_extract_raw"] = round(f1 * 100.0, 2)
            out["r2_vs_ai_precision"] = round(prec * 100.0, 2)
            out["r2_vs_ai_recall"] = round(rec * 100.0, 2)
            if has_sane_ai_extract(units_data):
                out["r2_vs_ai_extract"] = round(f1 * 100.0, 2)

    all_src_bi: list[tuple[str, str]] = []
    units_flat: list[tuple[int, dict, list[tuple[str, str]]]] = []
    units_with_doc: list[tuple[int, int, dict, list[tuple[str, str]]]] = []
    for d in units_data.get("docs") or []:
        dn = int(d.get("n") or 1)
        for idx, u in enumerate(d.get("units") or []):
            u_bi = bigrams(u.get("text") or "")
            all_src_bi.extend(u_bi)
            if u_bi:
                units_flat.append((idx, u, u_bi))
                units_with_doc.append((dn, idx, u, u_bi))

    if not all_src_bi:
        return out

    budget_d = units_data.get("budget") or {}
    total_words = int(budget_d.get("total_words") or 0)
    b_mid = int(budget_d.get("extract_target_mid") or 0)
    b_min = int(budget_d.get("extract_min") or 0)
    if b_mid > 0:
        target_w = max(40, b_mid)
    elif total_words > 0:
        target_w = max(40, b_min, min(int(total_words * 0.25), 360))
    else:
        target_w = 180

    freq = Counter(all_src_bi)
    q_toks, q_bigrams = extract_query_signals(units_data.get("query") or "")

    scored_units = []
    for idx, u, u_bi in units_flat:
        centrality = sum(freq[b] for b in u_bi) / (len(u_bi) ** 0.85)
        if idx < 3:
            centrality *= 1.25
        if q_toks and (q_toks & set(_tokens_lower(u.get("text") or ""))):
            centrality *= 1.35
        scored_units.append((centrality, int(u.get("words") or 0), u_bi))
    scored_units.sort(key=lambda x: x[0], reverse=True)
    salient_bi: list[tuple[str, str]] = []
    acc_w = 0
    for _, w, u_bi in scored_units:
        salient_bi.extend(u_bi)
        acc_w += w
        if acc_w >= target_w:
            break
    if salient_bi:
        out["r2_global"] = round(_bigram_prf(ext_bi, salient_bi)[2] * 100.0, 2)

    sub_bi = _build_submodular_pseudo_bigrams(units_flat, freq, q_toks, target_w)
    if sub_bi:
        out["r2_submodular"] = round(_bigram_prf(ext_bi, sub_bi)[2] * 100.0, 2)

    if len(q_toks) >= 2:
        q_bi_ref = _build_query_focused_pseudo_bigrams(units_with_doc, q_toks, q_bigrams, target_w)
        if q_bi_ref:
            out["r2_query"] = round(_bigram_prf(ext_bi, q_bi_ref)[2] * 100.0, 2)

    return out


def extract_sample_features(
    units_data: dict,
    style: str,
    extract: str,
    abstract: str,
    cfg: dict,
    *,
    run_local_checks: bool = True,
) -> dict:
    """Tính đầy đủ vector ~35 đặc trưng định lượng (0 API) cho 1 bài từ `units_data` và 3 kết quả nhãn."""
    style_n = nfc(str(style or "")).strip()
    ext_n = nfc(str(extract or "")).strip()
    abs_n = nfc(str(abstract or "")).strip()
    mode = (cfg.get("word_count") or {}).get("mode", "whitespace_alnum")

    docs = units_data.get("docs") or []
    all_units: list[tuple[int, int, dict]] = []
    for d in docs:
        dn = int(d.get("n") or 1)
        for u in d.get("units") or []:
            all_units.append((dn, int(u.get("id") or 0), u))

    total_words = int((units_data.get("budget") or {}).get("total_words") or 0)
    if total_words <= 0:
        total_words = sum(int(u.get("words") or count_words(u.get("text") or "", mode)) for _, _, u in all_units)

    n_docs = len(docs)
    n_units = len(all_units)
    query = nfc(str(units_data.get("query") or "")).strip()
    has_query = 1 if query else 0
    query_words = count_words(query, mode) if query else 0

    ai_ext = nfc(str(units_data.get("ai_extract") or "")).strip()
    ai_abs = nfc(str(units_data.get("ai_abstract") or "")).strip()
    ai_ext_words = count_words(ai_ext, mode) if ai_ext else 0
    ai_abs_words = count_words(ai_abs, mode) if ai_abs else 0
    ai_ext_compress = round(ai_ext_words / total_words, 4) if (total_words and ai_ext_words) else None
    sane_ai_ext = 1 if has_sane_ai_extract(units_data) else 0

    ext_words = count_words(ext_n, mode) if ext_n else 0
    abs_words = count_words(abs_n, mode) if abs_n else 0
    compress = round(ext_words / total_words, 4) if total_words else 0.0
    ratio_bt = round(abs_words / ext_words, 4) if ext_words else 0.0
    edit_len = (
        round(1.0 - (abs_words / ext_words if abs_words < ext_words else ext_words / abs_words), 4)
        if (ext_words and abs_words)
        else 0.0
    )

    # Thành phần ROUGE-2
    r2_parts = compute_rouge2_components(units_data, ext_n)

    # Đối chiếu ngược bản trích chọn với văn bản gốc
    _, not_verbatim, out_of_order, matched_set, matched_excerpts = (
        _match_extract_to_source(units_data, ext_n)
        if ext_n
        else ([], [], [], set(), {})
    )
    matched_count = len(matched_set)
    matched_ratio = round(matched_count / n_units, 4) if n_units else 0.0
    exc_unit_count = sum(len(umap) for umap in matched_excerpts.values())
    exc_unit_ratio = round(exc_unit_count / matched_count, 4) if matched_count else 0.0

    # Phân bố câu được chọn theo đầu bài & 4 phần tư
    doc1_units = (docs[0].get("units") or []) if docs else []
    lead1_selected = 1 if (doc1_units and (int(docs[0].get("n") or 1), int(doc1_units[0].get("id") or 1)) in matched_set) else 0
    lead3_total = min(3, len(doc1_units))
    lead3_hits = (
        sum(
            1
            for u in doc1_units[:3]
            if (int(docs[0].get("n") or 1), int(u.get("id") or 0)) in matched_set
        )
        if lead3_total
        else 0
    )
    lead3_selected_ratio = round(lead3_hits / lead3_total, 4) if lead3_total else 0.0

    q_words = [0, 0, 0, 0]
    if all_units:
        for pos, (dn, uid, u) in enumerate(all_units):
            if (dn, uid) not in matched_set:
                continue
            qb = min(3, (pos * 4) // len(all_units))
            doc_exc = matched_excerpts.get(dn) or {}
            if uid in doc_exc:
                w_u = count_words(" ".join(doc_exc[uid]), mode)
            else:
                w_u = int(u.get("words") or count_words(u.get("text") or "", mode))
            q_words[qb] += w_u
    q_total = sum(q_words)
    q_shares = [round(w / q_total, 4) if q_total else 0.0 for w in q_words]

    # Tỷ lệ đề mục được chọn
    heading_total = 0
    heading_selected = 0
    for d in docs:
        dn = int(d.get("n") or 1)
        sec_heads, _, _ = detect_doc_section_headings(d.get("units") or [])
        heading_total += len(sec_heads)
        for hid in sec_heads:
            if (dn, int(hid)) in matched_set:
                heading_selected += 1
    heading_selected_ratio = round(heading_selected / heading_total, 4) if heading_total else None

    ocr_noise_count = len(find_ocr_glued_noise(ext_n, max_items=10)) if ext_n else 0
    seq_gaps = find_extract_numbered_sequence_gaps(
        units_data,
        matched_set,
        max_words=int((units_data.get("budget") or {}).get("extract_max") or 0),
    ) if matched_set else []
    seq_gap_count = sum(1 for g in seq_gaps if g.get("severe"))

    # Độ phủ từ khóa câu truy vấn (nếu có query)
    q_terms, _ = extract_query_signals(query)
    if q_terms:
        ext_tok_set_q = set(_tokens_lower(ext_n))
        abs_tok_set_q = set(_tokens_lower(abs_n))
        query_ext_cov = round(len(q_terms & ext_tok_set_q) / len(q_terms), 4)
        query_abs_cov = round(len(q_terms & abs_tok_set_q) / len(q_terms), 4)
    else:
        query_ext_cov = None
        query_abs_cov = None

    # Đặc trưng độ bám bản gốc / biên soạn (G-Eval & BARTScore drivers)
    src_plain = nfc(" ".join(str(u.get("text") or "") for _, _, u in all_units))
    src_tok_set = set(_tokens_lower(src_plain))
    ext_tok_set = set(_tokens_lower(ext_n))
    abs_toks = _tokens_lower(abs_n)
    src_bi_set = set(bigrams(src_plain))
    ext_bi_set = set(bigrams(ext_n))
    abs_bi = bigrams(abs_n)

    if abs_toks:
        uni_src_cov = round(sum(1 for t in abs_toks if t in src_tok_set) / len(abs_toks), 4)
        uni_ext_cov = round(sum(1 for t in abs_toks if t in ext_tok_set) / len(abs_toks), 4) if ext_tok_set else uni_src_cov
        novel_word_ratio = round(1.0 - uni_src_cov, 4)
    else:
        uni_src_cov = uni_ext_cov = 0.0
        novel_word_ratio = 0.0

    if abs_bi:
        bi_src_cov = round(sum(1 for b in abs_bi if b in src_bi_set) / len(abs_bi), 4)
        bi_ext_cov = round(sum(1 for b in abs_bi if b in ext_bi_set) / len(abs_bi), 4) if ext_bi_set else bi_src_cov
        novel_bigram_ratio = round(1.0 - bi_src_cov, 4)
    else:
        bi_src_cov = bi_ext_cov = 0.0
        novel_bigram_ratio = 0.0

    # Độ tương đồng với gợi ý biên soạn AI đề bài (nếu có)
    if ai_abs and abs_toks:
        ai_abs_tok_set = set(_tokens_lower(ai_abs))
        abs_tok_set = set(abs_toks)
        union_len = len(abs_tok_set | ai_abs_tok_set)
        jaccard_vs_ai_abs = round(len(abs_tok_set & ai_abs_tok_set) / union_len, 4) if union_len else None
        ai_abs_bi = bigrams(ai_abs)
        bi_f1_vs_ai_abs = round(_bigram_prf(abs_bi, ai_abs_bi)[2] * 100.0, 2) if (abs_bi and ai_abs_bi) else None
    else:
        jaccard_vs_ai_abs = None
        bi_f1_vs_ai_abs = None

    # Số liệu & dấu thập phân
    decs = DEC_POINT_RE.findall(abs_n)
    hard_decs = {x for x in decs if x.replace(".", ",") in src_plain and x not in src_plain}
    abs_nums = {m.rstrip(".,") for m in NUM_RE.findall(abs_n)}
    missing_nums = [x for x in abs_nums if x not in src_plain and x not in hard_decs]
    bart_est_cur = estimate_bartscore(src_plain, ext_n, abs_n, missing_nums=len(missing_nums)) if abs_n else -5.0

    # Phê phán ngoài bản gốc, ngôi thứ ba, ngoặc kép
    crit_res = find_excessive_critical_framing(abs_n, preserve_source=src_plain) if abs_n else {
        "total_added": 0,
        "title_hits": [],
        "excessive": False,
    }
    quote_pair_count = len(_QUOTED_SPAN_RE.findall(abs_n)) if abs_n else 0
    third_person_markers = len(_THIRD_PERSON_RE.findall(abs_n)) if abs_n else 0

    # Hình thức đoạn, câu, tiêu đề, bullet
    a_lines = lines_of(abs_n)
    abs_sents = [s for ln in a_lines for s in split_sentences(ln) if s.strip()]
    para_blocks = [b.strip() for b in re.split(r"\n(?:[ \t]*\n)+", abs_n) if b.strip()] if abs_n else []
    bullet_lines = sum(1 for ln in a_lines if BULLET_RE.match(ln))
    has_title_line = 1 if (a_lines and is_heading_like(a_lines[0]) and not BULLET_RE.match(a_lines[0])) else 0
    avg_sent_words = round(abs_words / len(abs_sents), 2) if abs_sents else 0.0

    # Kiểm tra cơ học hiện hành
    local_err_codes: list[str] = []
    local_warn_codes: list[str] = []
    if run_local_checks:
        chk = run_checks(units_data, style_n, ext_n, abs_n, cfg)
        local_err_codes = sorted({i.code for i in chk.of(level=ERROR)})
        local_warn_codes = sorted({i.code for i in chk.of(level=WARNING)})

    return {
        "style": style_n,
        "total_words": total_words,
        "length_bucket": length_bucket(total_words),
        "n_docs": n_docs,
        "n_units": n_units,
        "has_query": has_query,
        "query_words": query_words,
        "ai_extract_words": ai_ext_words,
        "ai_extract_compress": ai_ext_compress,
        "has_sane_ai_extract": sane_ai_ext,
        "ai_abstract_words": ai_abs_words,
        "extract_words": ext_words,
        "compress": compress,
        "r2_est_current": r2_parts["r2_est_current"],
        "r2_vs_ai_extract": r2_parts["r2_vs_ai_extract"],
        "r2_vs_ai_extract_raw": r2_parts["r2_vs_ai_extract_raw"],
        "r2_vs_ai_precision": r2_parts["r2_vs_ai_precision"],
        "r2_vs_ai_recall": r2_parts["r2_vs_ai_recall"],
        "r2_global": r2_parts["r2_global"],
        "r2_submodular": r2_parts["r2_submodular"],
        "r2_query": r2_parts["r2_query"],
        "matched_unit_count": matched_count,
        "matched_unit_ratio": matched_ratio,
        "excerpt_unit_count": exc_unit_count,
        "excerpt_unit_ratio": exc_unit_ratio,
        "lead1_selected": lead1_selected,
        "lead3_selected_ratio": lead3_selected_ratio,
        "q1_word_share": q_shares[0],
        "q2_word_share": q_shares[1],
        "q3_word_share": q_shares[2],
        "q4_word_share": q_shares[3],
        "heading_total": heading_total,
        "heading_selected_ratio": heading_selected_ratio,
        "not_verbatim_count": len(not_verbatim),
        "out_of_order_count": len(out_of_order),
        "ocr_noise_count": ocr_noise_count,
        "seq_gap_count": seq_gap_count,
        "query_extract_term_cov": query_ext_cov,
        "abstract_words": abs_words,
        "ratio_bt": ratio_bt,
        "edit_length_ratio": edit_len,
        "uni_src_cov": uni_src_cov,
        "uni_ext_cov": uni_ext_cov,
        "bi_src_cov": bi_src_cov,
        "bi_ext_cov": bi_ext_cov,
        "novel_word_ratio": novel_word_ratio,
        "novel_bigram_ratio": novel_bigram_ratio,
        "jaccard_vs_ai_abstract": jaccard_vs_ai_abs,
        "bigram_f1_vs_ai_abstract": bi_f1_vs_ai_abs,
        "bart_est_current": bart_est_cur,
        "critical_added": int(crit_res.get("total_added") or 0),
        "critical_title_hits": len(crit_res.get("title_hits") or ()),
        "critical_excessive": 1 if crit_res.get("excessive") else 0,
        "quote_pair_count": quote_pair_count,
        "third_person_markers": third_person_markers,
        "total_nums_in_abs": len(abs_nums),
        "missing_nums_count": len(missing_nums),
        "paragraph_count": len(para_blocks),
        "line_count": len(a_lines),
        "sentence_count": len(abs_sents),
        "avg_sent_words": avg_sent_words,
        "has_title_line": has_title_line,
        "bullet_line_count": bullet_lines,
        "query_abstract_term_cov": query_abs_cov,
        "local_error_count": len(local_err_codes),
        "local_warning_count": len(local_warn_codes),
        "local_error_codes": local_err_codes,
        "local_warning_codes": local_warn_codes,
    }
