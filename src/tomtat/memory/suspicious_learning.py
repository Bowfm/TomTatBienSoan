"""Tự học và hiệu chỉnh file nghi hủy offline (Adaptive Suspicious Learning & Corpus Index)."""
from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass, field
from datetime import datetime
import math
from pathlib import Path

from ..textutil import nfc
from ..units import units_content_digest as _units_content_digest
from .retrieval import (
    _build_representative_snippet,
    _full_text_from_units,
    _structural_similarity,
    _tokenize_vi,
    extract_document_features,
)
from .store import (
    CALIBRATION_MAX_PRECISION,
    CALIBRATION_MIN_SAMPLES,
    HARD_SUSPICIOUS_RULES,
    LEARNED_SUSP_CLUSTER_AVG_THRESHOLD,
    LEARNED_SUSP_CLUSTER_SECOND_MIN,
    LEARNED_SUSP_MIN_TEXT_SIM,
    LEARNED_SUSP_SINGLE_THRESHOLD,
    LEARNED_SUSP_VALID_MARGIN,
    MAX_SUSPICIOUS_HISTORY,
    _LEARNED_SUSP_RESULT_CACHE_MAX,
    _MEM_STOPWORDS,
    _MEMORY_LOCK,
    _MEMORY_SAVE_GEN,
    _SUSP_CORPUS_INDEX_CACHE,
    _TOKEN_RE,
    _TOKEN_TF_CACHE,
    _TOKEN_TF_CACHE_MAX,
    _load_memory_cached_unlocked,
    _load_memory_snapshot_unlocked,
    _memory_cache_key,
    _save_memory_unlocked,
    get_memory_summary,
    load_memory,
    recompute_suspicious_rule_stats,
)


@dataclass(frozen=True)
class _IndexedSuspDoc:
    stem: str
    item: dict
    tf_w: dict[str, float]
    base_d_sq_full: float

@dataclass
class _SuspiciousCorpusIndex:
    suppressed_rules: frozenset[str]
    invalid_entries: tuple[_IndexedSuspDoc, ...]
    valid_entries: tuple[_IndexedSuspDoc, ...]
    all_entries: tuple[_IndexedSuspDoc, ...]
    base_df: dict[str, int]
    base_idf_full: dict[str, float]
    indices_by_stem: dict[str, tuple[int, ...]]
    n_total: int
    result_cache: dict[tuple[str, bytes], dict] = field(default_factory=dict)

def record_suspicious_feedback(
    work_dir: Path,
    units_data: dict | None,
    st: dict,
    decision: str,
    *,
    user_reason: str = "",
    triggered_rules: list[str] | None = None,
) -> dict:
    """Lưu hoặc cập nhật phản hồi của người duyệt cho file nghi hủy / hủy thủ công.

    - `decision == "invalid"` hoặc `"valid"`: lưu/cập nhật bản ghi vào `suspicious_history` và tính lại thống kê luật.
    - `decision == ""` (hoàn tác / bỏ đánh dấu hủy): xóa bản ghi của `stem` khỏi `suspicious_history` để tránh làm bẩn bộ nhớ.
    """
    dec = nfc(str(decision or "")).strip().lower()
    stem = str(st.get("stem") or (units_data or {}).get("file") or "").replace(".docx", "").strip()
    if not stem:
        return load_memory(work_dir)

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        hist = [h for h in mem.get("suspicious_history") or [] if h.get("stem") != stem]

        if dec in ("invalid", "valid") and units_data:
            raw_rules = (
                list(triggered_rules)
                if triggered_rules is not None
                else list(st.get("suspicious_rule_ids") or [])
            )
            clean_rules = [
                str(r).strip() for r in raw_rules
                if str(r).strip() and str(r).strip() != "learned_similar_invalid"
            ]
            source = "auto_flagged" if clean_rules else ("learned" if st.get("is_suspicious") else "manual")
            clean_reason = nfc(str(user_reason or st.get("suspicious_note") or "")).strip()[:240]
            hist.insert(0, {
                "stem": stem,
                "decision": dec,
                "source": source,
                "user_reason": clean_reason,
                "triggered_rules": sorted(set(clean_rules)),
                "features": extract_document_features(units_data),
                "snippet": _full_text_from_units(units_data, max_chars=900),
                "decided_at": datetime.now().isoformat(timespec="seconds"),
            })
            hist = hist[:MAX_SUSPICIOUS_HISTORY]

        mem["suspicious_history"] = hist
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(hist)
        return _save_memory_unlocked(work_dir, mem)

def _tokenize_vi_weights(text: str | None) -> tuple[int, dict[str, float]]:
    """Tách từ & tính trọng số `1 + log(tf)` có đệm RAM (giữ chính xác kết quả như `_tokenize_vi`)."""
    key = str(text or "")
    if not key:
        return 0, {}
    cached = _TOKEN_TF_CACHE.get(key)
    if cached is not None:
        return cached
    toks = _tokenize_vi(key)
    if not toks:
        res = (0, {})
    else:
        tf = Counter(toks)
        res = (len(toks), {term: 1.0 + math.log(cnt) for term, cnt in tf.items()})
    with _MEMORY_LOCK:
        if len(_TOKEN_TF_CACHE) >= _TOKEN_TF_CACHE_MAX:
            _TOKEN_TF_CACHE.clear()
        _TOKEN_TF_CACHE[key] = res
    return res

def _build_suspicious_corpus_index(mem: dict) -> _SuspiciousCorpusIndex:
    """Lập chỉ mục sẵn (pre-tokenized TF, DF, IDF, norm^2) cho tập đối chiếu nghi hủy của một snapshot bộ nhớ."""
    cal_disabled = bool(mem.get("suspicious_calibration_disabled", False))
    rule_stats = mem.get("suspicious_rule_stats") or {}
    suppressed_rules = (
        frozenset()
        if cal_disabled
        else frozenset(
            rid for rid, info in rule_stats.items()
            if isinstance(info, dict) and info.get("suppressed") and rid not in HARD_SUSPICIOUS_RULES
        )
    )
    susp_hist = mem.get("suspicious_history") or []
    app_hist = mem.get("approved_history") or []

    raw_invalid: list[tuple[str, dict, dict[str, float]]] = []
    for h in susp_hist:
        if isinstance(h, dict) and h.get("decision") == "invalid" and h.get("snippet"):
            sn = str(h.get("stem") or "")
            _, tf_w = _tokenize_vi_weights(h.get("snippet"))
            raw_invalid.append((sn, h, tf_w))

    if not raw_invalid:
        return _SuspiciousCorpusIndex(
            suppressed_rules=suppressed_rules,
            invalid_entries=(),
            valid_entries=(),
            all_entries=(),
            base_df={},
            base_idf_full={},
            indices_by_stem={},
            n_total=0,
        )

    raw_valid: list[tuple[str, dict, dict[str, float]]] = []
    seen_valid: set[str] = set()
    for h in susp_hist:
        if not isinstance(h, dict) or h.get("decision") != "valid":
            continue
        sn = str(h.get("stem") or "")
        if not sn or sn in seen_valid or not h.get("snippet"):
            continue
        seen_valid.add(sn)
        _, tf_w = _tokenize_vi_weights(h.get("snippet"))
        raw_valid.append((sn, h, tf_w))
    for h in app_hist[:300]:
        if not isinstance(h, dict):
            continue
        sn = str(h.get("stem") or "")
        if not sn or sn in seen_valid or not h.get("snippet"):
            continue
        seen_valid.add(sn)
        _, tf_w = _tokenize_vi_weights(h.get("snippet"))
        raw_valid.append((sn, h, tf_w))

    all_raw = raw_invalid + raw_valid
    n_total = len(all_raw)
    base_df: Counter[str] = Counter()
    for _, _, tf_w in all_raw:
        for term in tf_w:
            base_df[term] += 1

    # Với truy vấn không trùng stem trong corpus: n_docs = n_total + 1 => log_num = n_docs + 1 = n_total + 2
    full_log_num = float(n_total + 2)
    base_idf_full = {term: math.log(full_log_num / (cnt + 1.0)) + 1.0 for term, cnt in base_df.items()}

    def _pack(entries_raw: list[tuple[str, dict, dict[str, float]]]) -> tuple[_IndexedSuspDoc, ...]:
        packed: list[_IndexedSuspDoc] = []
        for sn, item, tf_w in entries_raw:
            d_sq = 0.0
            for term, tw in tf_w.items():
                w = tw * base_idf_full[term]
                d_sq += w * w
            packed.append(_IndexedSuspDoc(stem=sn, item=item, tf_w=tf_w, base_d_sq_full=d_sq))
        return tuple(packed)

    invalid_entries = _pack(raw_invalid)
    valid_entries = _pack(raw_valid)
    all_entries = invalid_entries + valid_entries
    idx_map: dict[str, list[int]] = {}
    for pos, entry in enumerate(all_entries):
        idx_map.setdefault(entry.stem, []).append(pos)
    indices_by_stem = {k: tuple(v) for k, v in idx_map.items()}

    return _SuspiciousCorpusIndex(
        suppressed_rules=suppressed_rules,
        invalid_entries=invalid_entries,
        valid_entries=valid_entries,
        all_entries=all_entries,
        base_df=dict(base_df),
        base_idf_full=base_idf_full,
        indices_by_stem=indices_by_stem,
        n_total=n_total,
    )

def _get_suspicious_corpus_index_unlocked(work_dir: Path) -> _SuspiciousCorpusIndex:
    mem_sig, mem = _load_memory_snapshot_unlocked(work_dir)
    cache_key = mem_sig[0]
    cached = _SUSP_CORPUS_INDEX_CACHE.get(cache_key)
    if cached is not None and cached[0] == mem_sig:
        return cached[1]
    idx_obj = _build_suspicious_corpus_index(mem)
    _SUSP_CORPUS_INDEX_CACHE[cache_key] = (mem_sig, idx_obj)
    return idx_obj

def _copy_learned_suspicious_result(res: dict) -> dict:
    bm = res.get("best_invalid_match")
    return {
        "suppressed_rules": set(res.get("suppressed_rules") or ()),
        "learned_reasons": list(res.get("learned_reasons") or ()),
        "best_invalid_match": dict(bm) if isinstance(bm, dict) else None,
    }

def evaluate_learned_suspicious(
    work_dir: Path,
    units_data: dict,
    *,
    exclude_stem: str = "",
    _units_digest: bytes | None = None,
) -> dict:
    """Đánh giá tầng tự học nghi hủy (chạy 100% offline, 0 API):
    1. `suppressed_rules`: tập các luật mềm đã bị người dùng đánh dấu báo nhầm >= 75% (trên >= 6 mẫu).
    2. `learned_reasons`: danh sách cảnh báo `[Học từ bài đã hủy]` khi bài mới giống rõ rệt các bài đã hủy
       và vượt trội so với bài hợp lệ/đã duyệt (`margin >= +0.08`).

    Dùng chỉ mục TF-IDF dựng sẵn theo snapshot của `learned_memory.json` và đối chiếu nhóm bài đã hủy trước
    để cho kết quả toán học giống hệt bản toàn bộ nhưng chạy trong <1ms thay vì duyệt lại toàn bộ corpus.
    """
    excl = str(exclude_stem or (units_data.get("file") if isinstance(units_data, dict) else "") or "")
    excl = excl.replace(".docx", "").strip()

    with _MEMORY_LOCK:
        idx = _get_suspicious_corpus_index_unlocked(work_dir)

    if not idx.invalid_entries:
        return {"suppressed_rules": set(idx.suppressed_rules), "learned_reasons": [], "best_invalid_match": None}

    excl_indices = idx.indices_by_stem.get(excl, ())
    n_inv_all = len(idx.invalid_entries)
    if excl_indices:
        excl_set = set(excl_indices)
        active_inv_count = n_inv_all - sum(1 for pos in excl_set if pos < n_inv_all)
        if active_inv_count <= 0:
            return {"suppressed_rules": set(idx.suppressed_rules), "learned_reasons": [], "best_invalid_match": None}
    else:
        excl_set = set()

    digest = _units_digest if _units_digest is not None else _units_content_digest(units_data)
    res_key = (excl, digest)
    with _MEMORY_LOCK:
        cached_res = idx.result_cache.get(res_key)
    if cached_res is not None:
        return _copy_learned_suspicious_result(cached_res)

    def _store_and_return(result: dict) -> dict:
        with _MEMORY_LOCK:
            if len(idx.result_cache) >= _LEARNED_SUSP_RESULT_CACHE_MAX:
                idx.result_cache.clear()
            idx.result_cache[res_key] = result
        return _copy_learned_suspicious_result(result)

    query_text = _full_text_from_units(units_data, max_chars=1200)
    q_tok_len, q_tf_w = _tokenize_vi_weights(query_text)
    if q_tok_len < 6:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    base_df = idx.base_df
    excl_df: dict[str, int] = {}
    if excl_set:
        for pos in excl_set:
            for term in idx.all_entries[pos].tf_w:
                excl_df[term] = excl_df.get(term, 0) + 1

    n_docs = (idx.n_total - len(excl_set)) + 1
    log_num = float(n_docs + 1)

    q_idf: dict[str, float] = {}
    q_wi: dict[str, float] = {}
    q_sq = 0.0
    for term, q_tw in q_tf_w.items():
        df_t = base_df.get(term, 0) - (excl_df.get(term, 0) if excl_df else 0) + 1
        idf_t = math.log(log_num / (df_t + 1.0)) + 1.0
        qv = q_tw * idf_t
        q_idf[term] = idf_t
        q_wi[term] = qv * idf_t
        q_sq += qv * qv

    q_norm = math.sqrt(q_sq)
    if q_norm <= 0.0:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    base_idf_full = idx.base_idf_full
    use_fast_norm = not excl_set

    def _doc_cosine(entry: _IndexedSuspDoc) -> float:
        e_tf = entry.tf_w
        if not e_tf:
            return 0.0
        dot = 0.0
        if use_fast_norm:
            d_sq_delta = 0.0
            if len(e_tf) < len(q_wi):
                for term, tw in e_tf.items():
                    qval = q_wi.get(term)
                    if qval is not None:
                        dot += qval * tw
                        qi = q_idf[term]
                        bi = base_idf_full[term]
                        d_sq_delta += (tw * tw) * (qi * qi - bi * bi)
            else:
                for term, qval in q_wi.items():
                    tw = e_tf.get(term)
                    if tw is not None:
                        dot += qval * tw
                        qi = q_idf[term]
                        bi = base_idf_full[term]
                        d_sq_delta += (tw * tw) * (qi * qi - bi * bi)
            if dot <= 0.0:
                return 0.0
            d_sq = entry.base_d_sq_full + d_sq_delta
            if d_sq <= 1e-12:
                d_sq = 0.0
                for term, tw in e_tf.items():
                    idf_t = q_idf.get(term, base_idf_full[term])
                    w = tw * idf_t
                    d_sq += w * w
        else:
            if len(e_tf) < len(q_wi):
                for term, tw in e_tf.items():
                    qval = q_wi.get(term)
                    if qval is not None:
                        dot += qval * tw
            else:
                for term, qval in q_wi.items():
                    tw = e_tf.get(term)
                    if tw is not None:
                        dot += qval * tw
            if dot <= 0.0:
                return 0.0
            d_sq = 0.0
            for term, tw in e_tf.items():
                idf_t = q_idf.get(term)
                if idf_t is None:
                    df_t = base_df.get(term, 0) - excl_df.get(term, 0)
                    idf_t = math.log(log_num / (df_t + 1.0)) + 1.0
                w = tw * idf_t
                d_sq += w * w
        d_norm = math.sqrt(d_sq)
        return (dot / (q_norm * d_norm)) if d_norm > 0.0 else 0.0

    # Bước 1: Chỉ tính cosine trên nhóm bài đã hủy trước (thường rất nhỏ); đa số bài hợp lệ thoát ngay tại đây
    inv_text_hits: list[tuple[float, dict]] = []
    for pos, entry in enumerate(idx.invalid_entries):
        if excl_set and pos in excl_set:
            continue
        t_sim = _doc_cosine(entry)
        if t_sim >= LEARNED_SUSP_MIN_TEXT_SIM:
            inv_text_hits.append((t_sim, entry.item))

    if not inv_text_hits:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    # Bước 2: Chỉ khi có ít nhất 1 bài hủy tương đồng mới trích đặc trưng cấu trúc và đối chiếu nhóm bài hợp lệ
    query_features = extract_document_features(units_data)
    inv_matches: list[tuple[float, float, dict]] = []
    for t_sim, item in inv_text_hits:
        s_sim = _structural_similarity(query_features, item.get("features"))
        combined = 0.75 * t_sim + 0.25 * s_sim
        inv_matches.append((combined, t_sim, item))

    best_valid_sim = 0.0
    for v_idx, entry in enumerate(idx.valid_entries):
        if excl_set and (n_inv_all + v_idx) in excl_set:
            continue
        t_sim = _doc_cosine(entry)
        if t_sim <= 0.0:
            continue
        s_sim = _structural_similarity(query_features, entry.item.get("features"))
        cand_sim = 0.75 * t_sim + 0.25 * s_sim
        if cand_sim > best_valid_sim:
            best_valid_sim = cand_sim

    inv_matches.sort(key=lambda x: (-x[0], -x[1]))
    top_comb, top_tsim, top_item = inv_matches[0]
    triggered = False
    match_score = top_comb
    if top_comb >= LEARNED_SUSP_SINGLE_THRESHOLD and top_comb >= best_valid_sim + LEARNED_SUSP_VALID_MARGIN:
        triggered = True
    elif len(inv_matches) >= 2:
        sec_comb = inv_matches[1][0]
        avg_top2 = (top_comb + sec_comb) / 2.0
        if (
            sec_comb >= LEARNED_SUSP_CLUSTER_SECOND_MIN
            and avg_top2 >= LEARNED_SUSP_CLUSTER_AVG_THRESHOLD
            and avg_top2 >= best_valid_sim + LEARNED_SUSP_VALID_MARGIN
        ):
            triggered = True
            match_score = avg_top2

    learned_reasons: list[str] = []
    best_match_info: dict | None = None
    if triggered:
        ref_stem = str(top_item.get("stem") or "")
        ref_reason = str(top_item.get("user_reason") or "").strip()
        reason_suffix = f", lý do trước đó: {ref_reason}" if ref_reason else ""
        pct = int(round(match_score * 100))
        msg = (
            f"[Học từ bài đã hủy] Nội dung & cấu trúc rất giống bài đã hủy `{ref_stem}` "
            f"(độ tương đồng {pct}%{reason_suffix})."
        )
        learned_reasons.append(msg)
        best_match_info = {
            "ref_stem": ref_stem,
            "score": round(match_score, 3),
            "text_sim": round(top_tsim, 3),
            "best_valid_sim": round(best_valid_sim, 3),
            "user_reason": ref_reason,
        }

    return _store_and_return({
        "suppressed_rules": idx.suppressed_rules,
        "learned_reasons": learned_reasons,
        "best_invalid_match": best_match_info,
    })

def delete_suspicious_history_item(work_dir: Path, stem: str) -> dict:
    """Xóa một mẫu học nghi hủy khỏi `suspicious_history` và tính lại thống kê hiệu chỉnh."""
    clean_stem = str(stem or "").replace(".docx", "").strip()
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        before = len(mem["suspicious_history"])
        mem["suspicious_history"] = [
            h for h in mem["suspicious_history"] if str(h.get("stem") or "") != clean_stem
        ]
        removed = before - len(mem["suspicious_history"])
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "removed": removed, "summary": get_memory_summary(work_dir)}

def set_suspicious_calibration_enabled(work_dir: Path, enabled: bool) -> dict:
    """Bật/tắt chế độ tự động hạ luật mềm báo nhầm nhiều."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        mem["suspicious_calibration_disabled"] = not bool(enabled)
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "calibration_enabled": bool(enabled), "summary": get_memory_summary(work_dir)}

def reset_suspicious_calibration(work_dir: Path) -> dict:
    """Đặt lại thống kê `triggered_rules` để bật lại toàn bộ luật mềm (vẫn giữ các mẫu hủy thủ công)."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        for item in mem.get("suspicious_history") or []:
            if isinstance(item, dict) and item.get("decision") == "valid":
                item["triggered_rules"] = []
        mem["suspicious_calibration_disabled"] = False
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "summary": get_memory_summary(work_dir)}
