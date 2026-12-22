"""Trích xuất đặc trưng, tính tương đồng TF-IDF tiếng Việt và định dạng Dynamic Few-Shot cho prompt."""
from __future__ import annotations

from collections import Counter
import copy
from datetime import datetime
import math
from pathlib import Path
import re

from .. import STYLES
from ..eval_opt.features import length_bucket, truncate_on_sentence_boundary
from ..textutil import (
    count_words,
    find_excessive_critical_framing,
    find_foreign_latin_words,
    find_foreign_script_chars,
    find_improper_abbreviations,
    nfc,
)
from .store import (
    MAX_APPROVED_HISTORY,
    MAX_LABEL_CORRECTIONS,
    MAX_STYLE_EXAMPLES_PER_STYLE,
    TOP_K_LABEL_EXAMPLES,
    TOP_K_STYLE_EXAMPLES,
    _MEM_STOPWORDS,
    _MEMORY_LOCK,
    _TOKEN_RE,
    _URL_RE,
    _load_memory_cached_unlocked,
    _load_memory_snapshot_unlocked,
    _normalize_str_list,
    _prune_approved_history,
    _save_memory_unlocked,
)


_LENGTH_BUCKET_ORDER: dict[str, int] = {
    "<500": 0,
    "500-999": 1,
    "1000-1499": 2,
    "1500-2499": 3,
    "2500-3999": 4,
    ">=4000": 5,
}


def _is_verified_pass(sample: dict | None) -> bool:
    return bool(
        isinstance(sample, dict)
        and sample.get("eval_status") == "verified_pass"
        and not sample.get("eval_failed")
    )


def _sample_length_bucket(sample: dict) -> str:
    lb = str(sample.get("length_bucket") or "").strip()
    if lb in _LENGTH_BUCKET_ORDER:
        return lb
    tw = int(sample.get("total_words") or (sample.get("features") or {}).get("total_words") or 0)
    return length_bucket(tw) if tw > 0 else ""


def _tokenize_vi(text: str | None) -> list[str]:
    """Tách từ tiếng Việt thành danh sách unigram + bigram (NFC, viết thường, lọc stopword)."""
    raw = nfc(str(text or "")).lower()
    if not raw:
        return []
    words = [
        tok for tok in _TOKEN_RE.findall(raw)
        if (len(tok) >= 2 or tok.isdigit()) and tok not in _MEM_STOPWORDS
    ]
    if not words:
        return []
    # Giới hạn độ dài token để tính toán luôn < 5ms trên văn bản rất dài
    words = words[:320]
    tokens = list(words)
    for i in range(len(words) - 1):
        tokens.append(f"{words[i]}_{words[i + 1]}")
    return tokens

def _compute_tfidf_cosine_batch(
    query_tokens: list[str],
    corpus_tokens_list: list[list[str]],
) -> list[float]:
    """Tính TF-IDF cosine similarity giữa `query_tokens` và từng tài liệu trong `corpus_tokens_list`."""
    if not query_tokens or not corpus_tokens_list:
        return [0.0] * len(corpus_tokens_list)

    n_docs = len(corpus_tokens_list) + 1
    df: Counter[str] = Counter()
    q_tf = Counter(query_tokens)
    for term in q_tf:
        df[term] += 1

    doc_tfs: list[Counter[str]] = []
    for toks in corpus_tokens_list:
        tf = Counter(toks)
        doc_tfs.append(tf)
        for term in tf:
            df[term] += 1

    # IDF mượt: log((N + 1) / (df + 1)) + 1.0
    idf = {term: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for term, cnt in df.items()}

    q_vec = {term: (1.0 + math.log(cnt)) * idf[term] for term, cnt in q_tf.items()}
    q_norm = math.sqrt(sum(v * v for v in q_vec.values()))
    if q_norm <= 0.0:
        return [0.0] * len(corpus_tokens_list)

    scores: list[float] = []
    for tf in doc_tfs:
        if not tf:
            scores.append(0.0)
            continue
        dot = 0.0
        d_sq = 0.0
        for term, cnt in tf.items():
            w = (1.0 + math.log(cnt)) * idf[term]
            d_sq += w * w
            qv = q_vec.get(term)
            if qv is not None:
                dot += qv * w
        d_norm = math.sqrt(d_sq)
        scores.append(dot / (q_norm * d_norm) if d_norm > 0.0 else 0.0)
    return scores

def _build_representative_snippet(units_data: dict, max_chars: int = 550) -> str:
    """Trích đoạn đại diện của văn bản gốc (kết hợp phần đầu và phần giữa/cuối nếu bài dài)."""
    docs = units_data.get("docs") or []
    parts: list[str] = []
    for d in docs[:2]:
        units = d.get("units") or []
        if not units:
            continue
        head = [str(u.get("text") or "") for u in units[:3]]
        seg = f"[VB{d.get('n', 1)}] " + " ".join(head)
        if len(units) >= 10:
            mid = units[len(units) // 2]
            seg += " … " + str(mid.get("text") or "")
        parts.append(seg)
    full = nfc(" ".join(parts)).strip()
    return full[:max_chars]

def _full_text_from_units(units_data: dict, max_chars: int = 1800) -> str:
    docs = units_data.get("docs") or []
    all_units = [u for d in docs for u in (d.get("units") or [])]
    all_text = nfc(" ".join(str(u.get("text") or "") for u in all_units)).strip()
    if len(all_text) <= max_chars:
        return all_text
    head_len = int(max_chars * 0.65)
    tail_len = max_chars - head_len - 3
    return all_text[:head_len] + " … " + all_text[-tail_len:]

def extract_document_features(units_data: dict) -> dict:
    """Trích xuất vector đặc trưng cấu trúc phục vụ tự học phân biệt file nghi hủy."""
    docs = units_data.get("docs") or []
    all_units = [u for d in docs for u in (d.get("units") or [])]
    all_text = nfc(" ".join(str(u.get("text") or "") for u in all_units)).strip()
    total_w = sum(int(u.get("words") or 0) for u in all_units) or count_words(all_text)
    n_units = len(all_units)
    avg_w = (total_w / n_units) if n_units else 0.0
    short_units = sum(1 for u in all_units if int(u.get("words") or 0) <= 4)
    short_unit_ratio = (short_units / n_units) if n_units else 0.0

    urls = _URL_RE.findall(all_text)
    url_count = len(urls)
    url_density = min(1.0, sum(len(u) for u in urls) / max(1, len(all_text)))

    semis = all_text.count(";")
    semi_density = min(1.0, semis / max(1, total_w / 15.0))

    n_chars = max(1, len(all_text))
    digits = sum(1 for ch in all_text if ch.isdigit())
    digit_ratio = digits / n_chars

    alpha_chars = [ch for ch in all_text if ch.isalpha()]
    upper_ratio = (sum(1 for ch in alpha_chars if ch.isupper()) / len(alpha_chars)) if alpha_chars else 0.0

    std_chars = len(re.findall(r"[\w\s.,;:!?\"'()–—\-/]", all_text))
    noise_ratio = max(0.0, (len(all_text) - std_chars) / n_chars)

    tokens = re.findall(r"\b\w+\b", all_text.lower())
    vocab_div = (len(set(tokens)) / len(tokens)) if tokens else 0.0

    return {
        "total_words": int(total_w),
        "n_docs": len(docs),
        "n_units": n_units,
        "avg_words_per_unit": round(avg_w, 2),
        "short_unit_ratio": round(short_unit_ratio, 3),
        "url_count": url_count,
        "url_density": round(url_density, 3),
        "semicolon_count": semis,
        "semicolon_density": round(semi_density, 3),
        "digit_ratio": round(digit_ratio, 3),
        "noise_ratio": round(noise_ratio, 3),
        "vocab_div": round(vocab_div, 3),
        "upper_ratio": round(upper_ratio, 3),
    }

def _structural_similarity(f1: dict | None, f2: dict | None) -> float:
    """Độ tương đồng cấu trúc trong [0, 1] dựa trên các đặc trưng đã chuẩn hóa."""
    if not isinstance(f1, dict) or not isinstance(f2, dict):
        return 0.0
    specs = (
        ("avg_words_per_unit", 25.0),
        ("short_unit_ratio", 1.0),
        ("url_density", 0.4),
        ("semicolon_density", 1.0),
        ("digit_ratio", 0.3),
        ("noise_ratio", 0.25),
        ("vocab_div", 1.0),
        ("upper_ratio", 0.5),
    )
    diffs: list[float] = []
    for key, scale in specs:
        v1 = float(f1.get(key) or 0.0)
        v2 = float(f2.get(key) or 0.0)
        diffs.append(min(1.0, abs(v1 - v2) / scale))
    if not diffs:
        return 0.0
    return max(0.0, 1.0 - (sum(diffs) / len(diffs)))

def record_approved_sample(
    work_dir: Path,
    units_data: dict,
    st: dict,
    final_style: str,
    final_extract: str,
    final_abstract: str,
) -> dict:
    """Ghi nhận kinh nghiệm mỗi khi người dùng bấm 'Duyệt & Ghi .docx'."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        stem = str(st.get("stem") or units_data.get("file") or "").replace(".docx", "").strip()
        lb = st.get("label") or {}
        ai_label = nfc(str(lb.get("model_label") or lb.get("ai_value") or lb.get("value") or "")).strip()
        ai_conf = str(lb.get("ai_confidence") or lb.get("confidence") or "").strip()
        final_style = nfc(str(final_style or "")).strip()

        snippet = truncate_on_sentence_boundary(_build_representative_snippet(units_data, max_chars=700), 600)
        full_snippet = truncate_on_sentence_boundary(_full_text_from_units(units_data, max_chars=1500), 1200)
        features = extract_document_features(units_data)
        now_str = datetime.now().isoformat(timespec="seconds")
        has_query = bool(str(units_data.get("query") or "").strip())

        label_corrected = bool(final_style in STYLES and ai_label and ai_label != final_style)
        is_borderline = bool(final_style in STYLES and ai_conf in ("thap", "trung_binh"))

        # 1. Lưu lịch sử sửa nhãn (mở rộng lên MAX_LABEL_CORRECTIONS = 300)
        if label_corrected or is_borderline:
            corrs = [c for c in mem["label_corrections"] if c.get("stem") != stem]
            corrs.insert(0, {
                "stem": stem,
                "ai_guessed": ai_label or "(không rõ)",
                "ai_confidence": ai_conf,
                "human_approved": final_style,
                "label_corrected": label_corrected,
                "snippet": snippet,
                "learned_at": now_str,
            })
            mem["label_corrections"] = corrs[:MAX_LABEL_CORRECTIONS]

        # 2. Tính thông số nén / chỉnh sửa biên soạn
        total_w = int((units_data.get("budget") or {}).get("total_words") or 0)
        n_ext = count_words(final_extract)
        n_abs = count_words(final_abstract)
        compress = round(n_ext / total_w, 3) if total_w else 0.3
        ratio_bt = round(n_abs / n_ext, 3) if n_ext else 0.6

        edits_note = ""
        abstract_edited = False
        ai_orig_abs = (st.get("abstract") or {}).get("text", "").strip()
        if ai_orig_abs and final_abstract.strip() and nfc(ai_orig_abs) != nfc(final_abstract.strip()):
            abstract_edited = True
            diff_w = n_abs - count_words(ai_orig_abs)
            if abs(diff_w) >= 5:
                edits_note = (
                    f"Người duyệt đã {'rút ngắn bớt ' + str(-diff_w) if diff_w < 0 else 'bổ sung thêm ' + str(diff_w)} từ "
                    f"để đạt tỉ lệ B/T = {ratio_bt:.0%}."
                )
            else:
                edits_note = "Người duyệt đã tinh chỉnh câu chữ và dấu câu chuẩn xác hơn."

        # Cập nhật bucket style_examples (tương thích ngược)
        ext_clean_sample = truncate_on_sentence_boundary(final_extract, 1400)
        abs_clean_sample = truncate_on_sentence_boundary(final_abstract, 1600)
        if final_style in STYLES and final_abstract.strip() and final_extract.strip():
            bucket = [ex for ex in mem["style_examples"].get(final_style, []) if ex.get("stem") != stem]
            bucket.insert(0, {
                "stem": stem,
                "style": final_style,
                "n_docs": len(units_data.get("docs") or []),
                "has_query": has_query,
                "total_words": total_w,
                "length_bucket": length_bucket(total_w) if total_w > 0 else "",
                "extract_words": n_ext,
                "abstract_words": n_abs,
                "compress": compress,
                "ratio_bt": ratio_bt,
                "extract_sample": ext_clean_sample,
                "abstract_sample": abs_clean_sample,
                "edits_note": edits_note,
                "learned_at": now_str,
            })
            mem["style_examples"][final_style] = bucket[:MAX_STYLE_EXAMPLES_PER_STYLE]

        # 3. Lưu vào kho lịch sử đầy đủ `approved_history` (Phương án 1 + đối chiếu bài hợp lệ cho Phương án 2)
        if final_style in STYLES:
            hist = [h for h in mem["approved_history"] if h.get("stem") != stem]
            hist.insert(0, {
                "stem": stem,
                "n_docs": len(units_data.get("docs") or []),
                "has_query": has_query,
                "total_words": total_w,
                "length_bucket": length_bucket(total_w) if total_w > 0 else "",
                "extract_words": n_ext,
                "abstract_words": n_abs,
                "ai_guessed": ai_label or final_style,
                "ai_confidence": ai_conf,
                "human_approved": final_style,
                "label_corrected": label_corrected,
                "snippet": full_snippet,
                "features": features,
                "compress": compress,
                "ratio_bt": ratio_bt,
                "extract_sample": ext_clean_sample,
                "abstract_sample": abs_clean_sample,
                "abstract_edited": abstract_edited,
                "edits_note": edits_note,
                "learned_at": now_str,
            })
            mem["approved_history"] = _prune_approved_history(hist, MAX_APPROVED_HISTORY)

        mem["total_approved_learned"] = int(mem.get("total_approved_learned", 0)) + 1
        return _save_memory_unlocked(work_dir, mem)

def format_label_memory(
    work_dir: Path,
    query_text: str = "",
    *,
    exclude_stem: str = "",
) -> str:
    """Tạo khối kinh nghiệm phân loại nhãn cho bước `label`:
    - Sổ tay quy tắc đúc kết (nếu bật và có quy tắc)
    - Top 6 ví dụ giống văn bản đang xét nhất (hoặc 6 ca gần nhất khi không có `query_text`).
    """
    with _MEMORY_LOCK:
        mem = _load_memory_cached_unlocked(work_dir)
        dr = mem.get("distilled_rules") or {}
        label_rules = list(dr.get("label_rules") or []) if dr.get("enabled", True) else []
        corrs = list(mem.get("label_corrections") or [])
        history = list(mem.get("approved_history") or [])

    sections: list[str] = []
    if label_rules:
        rule_lines = [f"- {r}" for r in label_rules[:10]]
        sections.append(
            "## QUY TẮC PHÂN LOẠI ĐÚC KẾT TỪ KINH NGHIỆM DUYỆT BÀI (ưu tiên tuân thủ):\n"
            + "\n".join(rule_lines)
        )

    # Hợp nhất kho ứng viên (khử trùng theo stem, loại trừ chính bài đang chạy)
    excl = str(exclude_stem or "").replace(".docx", "").strip()
    candidates: list[dict] = []
    seen_stems: set[str] = set()
    for c in corrs:
        st_name = str(c.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        h_style = str(c.get("human_approved") or "").strip()
        if h_style not in STYLES:
            continue
        seen_stems.add(st_name)
        ai_g = str(c.get("ai_guessed") or "").strip()
        is_corr = bool(c.get("label_corrected", bool(ai_g and ai_g != "(không rõ)" and ai_g != h_style)))
        candidates.append({
            "stem": st_name,
            "ai_guessed": ai_g or "(không rõ)",
            "ai_confidence": str(c.get("ai_confidence") or ""),
            "human_approved": h_style,
            "label_corrected": is_corr,
            "is_from_corrections": True,
            "snippet": str(c.get("snippet") or ""),
        })

    for h in history:
        st_name = str(h.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        h_style = str(h.get("human_approved") or "").strip()
        if h_style not in STYLES:
            continue
        snip = str(h.get("snippet") or "")
        if not snip:
            continue
        seen_stems.add(st_name)
        candidates.append({
            "stem": st_name,
            "ai_guessed": str(h.get("ai_guessed") or h_style),
            "ai_confidence": str(h.get("ai_confidence") or ""),
            "human_approved": h_style,
            "label_corrected": bool(h.get("label_corrected")),
            "is_from_corrections": False,
            "verified_pass": _is_verified_pass(h),
            "snippet": snip,
        })

    selected: list[dict] = []
    if candidates:
        q_tokens = _tokenize_vi(query_text) if query_text else []
        if q_tokens:
            corpus_toks = [_tokenize_vi(c["snippet"]) for c in candidates]
            sims = _compute_tfidf_cosine_batch(q_tokens, corpus_toks)
            scored: list[tuple[float, float, int, dict]] = []
            for idx, (cand, sim) in enumerate(zip(candidates, sims)):
                if cand["label_corrected"]:
                    boost = 1.6
                elif cand["is_from_corrections"] or cand["ai_confidence"] in ("thap", "trung_binh"):
                    boost = 1.25
                elif cand.get("verified_pass"):
                    boost = 1.12
                else:
                    boost = 0.9
                recency_tie = max(0.0, 0.005 * (1.0 - idx / max(1, len(candidates))))
                scored.append((sim * boost + recency_tie, sim, idx, cand))
            scored.sort(key=lambda x: (-x[0], x[2]))

            per_style_cnt: dict[str, int] = {}
            chosen_stems: set[str] = set()
            # Ưu tiên các bài có tương đồng thực sự (> 0.035), giới hạn <= 3 bài cùng 1 phong cách
            for _, sim, _, cand in scored:
                if len(selected) >= TOP_K_LABEL_EXAMPLES:
                    break
                if sim < 0.035:
                    continue
                st_lbl = cand["human_approved"]
                if per_style_cnt.get(st_lbl, 0) >= 3:
                    continue
                selected.append(cand)
                chosen_stems.add(cand["stem"])
                per_style_cnt[st_lbl] = per_style_cnt.get(st_lbl, 0) + 1

            # Nếu số bài tương đồng ít (< 4), bổ sung từ các ca sửa nhãn gần nhất (ưu tiên đa dạng phong cách)
            if len(selected) < TOP_K_LABEL_EXAMPLES:
                for cand in candidates:
                    if len(selected) >= TOP_K_LABEL_EXAMPLES:
                        break
                    if not cand["is_from_corrections"] or cand["stem"] in chosen_stems:
                        continue
                    st_lbl = cand["human_approved"]
                    if per_style_cnt.get(st_lbl, 0) >= 3:
                        continue
                    selected.append(cand)
                    chosen_stems.add(cand["stem"])
                    per_style_cnt[st_lbl] = per_style_cnt.get(st_lbl, 0) + 1
        else:
            # Tương thích ngược khi không truyền query_text: ưu tiên danh sách label_corrections
            corr_only = [c for c in candidates if c["is_from_corrections"]]
            selected = (corr_only or candidates)[:TOP_K_LABEL_EXAMPLES]

    if selected:
        lines: list[str] = []
        for c in selected:
            snip_short = c["snippet"][:260]
            if c["label_corrected"]:
                lines.append(
                    f"- Bài `{c['stem']}` (AI từng đoán `{c['ai_guessed']}` -> Người duyệt chốt chuẩn là **`{c['human_approved']}`**): "
                    f"“{snip_short}...”"
                )
            else:
                lines.append(
                    f"- Bài `{c['stem']}` (Người duyệt chốt chuẩn là **`{c['human_approved']}`**): "
                    f"“{snip_short}...”"
                )
        sections.append(
            "## KINH NGHIỆM RÚT RA TỪ CÁC BÀI TƯƠNG ĐỒNG NGƯỜI DUYỆT ĐÃ CHỐT TRƯỚC ĐÂY (hãy học theo chuẩn này):\n"
            + "\n".join(lines)
        )

    return "\n\n".join(sections)

def is_clean_style_sample(sample: dict) -> bool:
    """Kiểm tra mẫu biên soạn có đủ sạch để dùng cho few-shot & đúc kết sổ tay quy tắc không.

    Loại trừ: mẫu đánh dấu `eval_failed=True` / `eval_status=='verified_fail'` (trượt đánh giá thực tế),
    mẫu dính ký tự ngoại lai, song ngữ/tiếng Anh thừa, viết tắt phi chuẩn hoặc nhồi dày cụm từ phê phán ngoài bản gốc.
    """
    if not isinstance(sample, dict) or sample.get("eval_failed") or sample.get("eval_status") == "verified_fail":
        return False
    ab_txt = str(sample.get("abstract_sample") or "")
    if not ab_txt.strip():
        return False
    ref_txt = f"{sample.get('extract_sample') or ''}\n{sample.get('snippet') or ''}"
    if find_foreign_script_chars(ab_txt, preserve_source=ref_txt, max_items=1):
        return False
    latin_hits = find_foreign_latin_words(ab_txt, preserve_source=ref_txt, max_items=4)
    for h_msg in latin_hits:
        if "song ngữ" in h_msg or "'brain'" in h_msg.lower() or "'brains'" in h_msg.lower():
            return False
    if find_improper_abbreviations(ab_txt, preserve_source=ref_txt, max_items=1):
        return False
    if find_excessive_critical_framing(ab_txt, preserve_source=ref_txt)["excessive"]:
        return False
    return True


def format_style_memory(
    work_dir: Path,
    style: str,
    query_text: str = "",
    *,
    exclude_stem: str = "",
    n_docs: int = 1,
    total_words: int = 0,
    has_query: bool | None = None,
) -> str:
    """Tạo khối kinh nghiệm biên soạn cho bước `abstract`:
    - Sổ tay quy tắc biên soạn chung + riêng cho phong cách `style` (nếu bật)
    - Top 2 bài mẫu chuẩn giống bài hiện tại nhất thuộc đúng phong cách `style`
      (ưu tiên 3 tầng `verified_pass` >> `unverified`, cấm `verified_fail`; kết hợp truy xuất đa chiều
      theo TF-IDF + đơn/đa văn bản + bậc độ dài + có/không `query` + vùng ngọt tỉ lệ nén/B-T).
    """
    style = nfc(str(style or "")).strip()
    with _MEMORY_LOCK:
        mem = _load_memory_cached_unlocked(work_dir)
        dr = mem.get("distilled_rules") or {}
        if dr.get("enabled", True):
            abs_rules = list(dr.get("abstract_rules") or [])
            st_rules = list((dr.get("style_rules") or {}).get(style) or [])
        else:
            abs_rules = []
            st_rules = []
        history = list(mem.get("approved_history") or [])
        legacy_bucket = list((mem.get("style_examples") or {}).get(style) or [])

    blocks: list[str] = []
    combined_rules = _normalize_str_list([*abs_rules[:6], *st_rules[:4]], limit=10)
    if combined_rules:
        blocks.append(
            f"## QUY TẮC BIÊN SOẠN ĐÚC KẾT TỪ KINH NGHIỆM DUYỆT BÀI (phong cách `{style.upper()}`):\n"
            + "\n".join(f"- {r}" for r in combined_rules)
        )

    excl = str(exclude_stem or "").replace(".docx", "").strip()
    candidates: list[dict] = []
    seen_stems: set[str] = set()
    for h in history:
        if h.get("human_approved") != style:
            continue
        st_name = str(h.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        if not str(h.get("extract_sample") or "").strip() or not str(h.get("abstract_sample") or "").strip():
            continue
        if not is_clean_style_sample(h):
            continue
        seen_stems.add(st_name)
        candidates.append(h)

    for ex in legacy_bucket:
        st_name = str(ex.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        if not str(ex.get("extract_sample") or "").strip() or not str(ex.get("abstract_sample") or "").strip():
            continue
        if not is_clean_style_sample(ex):
            continue
        seen_stems.add(st_name)
        candidates.append(ex)

    chosen: list[dict] = []
    if candidates:
        q_tokens = _tokenize_vi(query_text) if query_text else []
        want_multi = n_docs > 1
        want_bucket = length_bucket(total_words) if total_words and total_words > 0 else ""
        want_b_idx = _LENGTH_BUCKET_ORDER.get(want_bucket, -1)

        if q_tokens and len(candidates) > TOP_K_STYLE_EXAMPLES:
            corpus_toks = [
                _tokenize_vi(f"{c.get('extract_sample', '')} {c.get('snippet', '')}")
                for c in candidates
            ]
            sims = _compute_tfidf_cosine_batch(q_tokens, corpus_toks)
            scored: list[tuple[float, int, dict]] = []
            for idx, (cand, sim) in enumerate(zip(candidates, sims)):
                is_vp = _is_verified_pass(cand)
                base_sim = sim * (1.35 if is_vp else 1.0)
                bonus = 0.10 if is_vp else 0.0
                cand_multi = int(cand.get("n_docs") or 1) > 1
                if cand_multi == want_multi:
                    bonus += 0.08
                if want_b_idx >= 0:
                    c_b = _sample_length_bucket(cand)
                    c_idx = _LENGTH_BUCKET_ORDER.get(c_b, -1)
                    if c_idx >= 0:
                        diff_b = abs(c_idx - want_b_idx)
                        if diff_b == 0:
                            bonus += 0.06
                        elif diff_b == 1:
                            bonus += 0.03
                if has_query is not None and "has_query" in cand:
                    if bool(cand.get("has_query")) == bool(has_query):
                        bonus += 0.05
                if cand.get("abstract_edited") or cand.get("edits_note"):
                    bonus += 0.06
                comp_v = float(cand.get("compress") or 0.0)
                rbt_v = float(cand.get("ratio_bt") or 0.0)
                if 0.15 <= comp_v <= 0.35 and 0.45 <= rbt_v <= 0.65:
                    bonus += 0.04
                scored.append((base_sim + bonus, idx, cand))
            scored.sort(key=lambda x: (-x[0], x[1]))
            chosen = [c for _, _, c in scored[:TOP_K_STYLE_EXAMPLES]]
        else:
            ranked = sorted(
                enumerate(candidates),
                key=lambda pair: (0 if _is_verified_pass(pair[1]) else 1, pair[0]),
            )
            chosen = [c for _, c in ranked[:TOP_K_STYLE_EXAMPLES]]

    if chosen:
        blocks.append(
            f"## BÀI MẪU CHUẨN ĐÃ ĐƯỢC NGƯỜI DUYỆT PHÊ DUYỆT CHO PHONG CÁCH `{style.upper()}`\n"
            "Hãy học theo cách hành văn, cách ngắt đoạn, độ súc tích và tỷ lệ độ dài của (các) bài mẫu đã đạt chuẩn dưới đây:"
        )
        for i, ex in enumerate(chosen, start=1):
            note_line = f"\n- Lưu ý khi người duyệt chỉnh sửa: {ex['edits_note']}" if ex.get("edits_note") else ""
            compress_v = float(ex.get("compress") or 0.3)
            ratio_v = float(ex.get("ratio_bt") or 0.6)
            verified_tag = " — Đạt chuẩn chấm thật" if _is_verified_pass(ex) else ""
            ext_show = truncate_on_sentence_boundary(str(ex.get("extract_sample") or ""), 1200)
            abs_show = truncate_on_sentence_boundary(str(ex.get("abstract_sample") or ""), 1400)
            blocks.append(
                f"### Mẫu chuẩn #{i} (Bài `{ex['stem']}`{verified_tag}, Compress={compress_v:.0%}, B/T={ratio_v:.0%}){note_line}\n"
                f"**Trích chọn mẫu (trích đoạn):**\n\"\"\"\n{ext_show}\n\"\"\"\n"
                f"**Bản biên soạn chuẩn đã duyệt:**\n\"\"\"\n{abs_show}\n\"\"\""
            )

    from ..eval_opt.guidance import format_abstract_anti_patterns

    anti_block = format_abstract_anti_patterns(
        work_dir,
        style=style,
        query_text=query_text,
        total_words=total_words,
        exclude_stem=excl,
    )
    if anti_block:
        blocks.append(anti_block)

    return "\n\n".join(blocks)
