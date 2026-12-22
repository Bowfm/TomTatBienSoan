"""Truy xuất chỉ dẫn thực nghiệm cho `extract`, cảnh báo Anti-Pattern có điều kiện, ghi chú hiệu chỉnh `judge`
và ghép cặp đối chiếu `Đạt vs Không đạt` phục vụ đúc kết quy tắc (`distill_rules`)."""
from __future__ import annotations

from collections import Counter
import math
import os
from pathlib import Path
import threading

from .. import STYLES
from ..textutil import nfc
from .calibrator import load_calibration, predict_file_risk_live
from .corpus import (
    EVAL_STATUS_FAIL,
    EVAL_STATUS_PASS,
    _median,
    eval_corpus_path,
    get_paired_improvements,
    load_eval_samples,
)
from .features import extract_sample_features, length_bucket, truncate_on_sentence_boundary
from .risk_model import _extract_upper_half_threshold, _resolve_effective_extract_band


_FAIL_POOL_LOCK = threading.RLock()
_FAIL_POOL_CACHE: dict[str, tuple[tuple[int, int], list[dict]]] = {}


def _load_fail_pool_cached(work_dir: str | Path | None) -> list[dict]:
    """Đọc và cache danh sách bài `verified_fail` kèm token TF-IDF từ `work/eval_corpus.sqlite`."""
    if not work_dir:
        return []
    db_p = eval_corpus_path(work_dir)
    key = os.path.normcase(os.path.abspath(str(db_p)))
    with _FAIL_POOL_LOCK:
        try:
            st = os.stat(db_p)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            _FAIL_POOL_CACHE.pop(key, None)
            return []
        cached = _FAIL_POOL_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]

        from ..memory.retrieval import _tokenize_vi

        fails = load_eval_samples(work_dir, statuses=(EVAL_STATUS_FAIL,), latest_per_stem=True)
        pool: list[dict] = []
        for s in fails:
            toks = _tokenize_vi(f"{s.get('source_snippet', '')} {s.get('extract_text', '')[:500]}")
            pool.append({
                "stem": str(s.get("stem") or ""),
                "style": str(s.get("style") or ""),
                "length_bucket": str(s.get("length_bucket") or ""),
                "total_words": int(s.get("total_words") or 0),
                "extract_words": int(s.get("extract_words") or 0),
                "compress": float(s.get("compress") or 0.0),
                "ratio_bt": float(s.get("ratio_bt") or 0.0),
                "failed_metrics": list(s.get("failed_metrics") or ()),
                "features": s.get("features") or {},
                "tokens": toks,
            })
        _FAIL_POOL_CACHE[key] = (sig, pool)
        return pool


def _find_similar_failures(
    work_dir: str | Path,
    *,
    metric: str,
    query_text: str,
    style: str = "",
    exclude_stem: str = "",
    min_sim: float = 0.08,
    top_k: int = 5,
) -> list[tuple[float, dict]]:
    """Tìm các bài từng trượt `metric` có nội dung tương đồng nhất (tuyệt đối loại trừ `exclude_stem`)."""
    pool = _load_fail_pool_cached(work_dir)
    if not pool or not query_text:
        return []

    excl = Path(str(exclude_stem or "")).stem.strip()
    st_clean = nfc(str(style or "")).strip().lower()
    cands = [
        item for item in pool
        if item["stem"] != excl
        and metric in item["failed_metrics"]
        and (not st_clean or item["style"] == st_clean)
        and item["tokens"]
    ]
    if not cands:
        return []

    from ..memory.retrieval import _compute_tfidf_cosine_batch, _tokenize_vi

    q_toks = _tokenize_vi(query_text)
    if not q_toks:
        return []
    sims = _compute_tfidf_cosine_batch(q_toks, [c["tokens"] for c in cands])
    hits = [(sim, cand) for sim, cand in zip(sims, cands) if sim >= min_sim]
    hits.sort(key=lambda x: -x[0])
    return hits[:top_k]


def format_extract_memory(
    work_dir: str | Path | None,
    *,
    query_text: str = "",
    style: str = "",
    total_words: int = 0,
    has_query: bool = False,
    n_docs: int = 1,
    exclude_stem: str = "",
    budget: dict | None = None,
) -> str:
    """Tạo khối chỉ dẫn thực nghiệm gọn (~120–220 từ) cho bước `extract` / `label_extract`.

    Gồm 3 lớp tín hiệu (đặt ở cuối prompt để giữ nguyên bất biến doc-first LCP < 250):
    1. Quy tắc trích chọn đúc kết (`distilled_rules.extract_rules`) nếu có & đang bật.
    2. Mục tiêu thực nghiệm phân khúc từ `work/eval_calibration.json` (nếu đang bật & đủ mẫu),
       luôn đồng bộ với ngân sách thực tế của bài hiện tại (tuyệt đối không khuyên thấp hơn sàn cứng 10%).
    3. Cảnh báo Anti-Pattern có điều kiện nếu văn bản hiện tại gần cụm bài từng trượt ROUGE-2
       (chỉ đưa bài học tránh bẫy, tuyệt đối không đưa bản trích chọn lỗi vào prompt).
    """
    del n_docs
    if not work_dir:
        return ""
    work_p = Path(work_dir)

    from ..memory.store import load_memory

    mem = load_memory(work_p)
    dr = mem.get("distilled_rules") or {}
    extract_rules = list(dr.get("extract_rules") or []) if dr.get("enabled", True) else []

    cal = load_calibration(work_p)
    cal_enabled = isinstance(cal, dict) and bool(cal.get("enabled", False))
    lines: list[str] = []

    if extract_rules:
        lines.append("### Quy tắc trích chọn đúc kết từ dữ liệu chấm thực tế:")
        for r in extract_rules[:6]:
            lines.append(f"- {r}")

    # Mục tiêu thực nghiệm phân khúc (chỉ hiện khi có đủ dữ liệu >= 10 bài)
    st_clean = nfc(str(style or "")).strip().lower()
    tw_i = max(0, int(total_words or 0))
    lb = length_bucket(tw_i) if tw_i > 0 else ""
    seg_entry = None
    eff_ext_min, eff_low, eff_high = _resolve_effective_extract_band(tw_i, None, budget)
    if cal_enabled and lb:
        segs = (cal.get("budget_profile") or {}).get("segments") or {}
        seg_entry = (segs.get(f"{st_clean}|{lb}") if st_clean else None) or segs.get(f"*|{lb}")
        eff_ext_min, eff_low, eff_high = _resolve_effective_extract_band(tw_i, seg_entry, budget)
        if isinstance(seg_entry, dict) and int(seg_entry.get("n") or 0) >= 10:
            r_rate = float(seg_entry.get("rouge_fail_rate") or 0.0)
            p_rate = float(seg_entry.get("pass_rate") or 0.0)
            seg_lbl = f"`{st_clean}` bậc {lb} từ" if (st_clean and seg_entry.get("style") == st_clean) else f"bậc {lb} từ"
            if isinstance(budget, dict) and int(budget.get("extract_target_mid") or 0) > 0:
                eff_mid = max(eff_low, min(eff_high, int(budget["extract_target_mid"])))
            else:
                seg_mid = int(seg_entry.get("target_mid") or ((eff_low + eff_high) // 2))
                eff_mid = max(eff_low, min(eff_high, seg_mid))
            extra_warn = (
                " — phân khúc này có lịch sử trượt ROUGE-2 cao nếu chọn phình dài, cần ưu tiên cô đọng bằng `excerpts`"
                if r_rate >= 0.15
                else ""
            )
            lines.append(
                f"- Chuẩn thực nghiệm nhóm {seg_lbl} ({seg_entry['n']} bài đã chấm, đạt {p_rate:.0%}): "
                f"áp vào bài này nên nhắm gọn trong khoảng **{eff_low}–{eff_high} từ** "
                f"(lý tưởng ~{eff_mid} từ){extra_warn}."
            )

    # Cảnh báo Anti-Pattern có điều kiện cho bài gần cụm từng trượt ROUGE-2
    anti_bullets: list[str] = []
    if cal_enabled:
        sim_r_fails = _find_similar_failures(
            work_p,
            metric="rouge",
            query_text=query_text,
            style=st_clean,
            exclude_stem=exclude_stem,
            min_sim=0.08,
            top_k=5,
        )
        if len(sim_r_fails) >= 2:
            med_ew = _median([float(c["extract_words"]) for _, c in sim_r_fails if c["extract_words"] > 0])
            med_comp = _median([float(c["compress"]) for _, c in sim_r_fails if c["compress"] > 0])
            if med_ew and med_ew >= 450:
                comp_part = f" (~{med_comp:.0%})" if med_comp else ""
                anti_bullets.append(
                    f"Cảnh báo từ {len(sim_r_fails)} bài tương đồng từng trượt ROUGE-2: bản trích chọn bị kéo dài "
                    f"(trung vị {int(round(med_ew))} từ{comp_part}) làm loãng Precision — hãy cắt bỏ mạnh chi tiết/ví dụ phụ "
                    "và dùng `excerpts` lọc đúng vế chính."
                )
            low_lead = sum(1 for _, c in sim_r_fails if float((c.get("features") or {}).get("lead3_selected_ratio") or 0.0) < 0.34)
            if low_lead >= 2 and not has_query:
                anti_bullets.append(
                    "Nhiều bài tương đồng trượt ROUGE-2 do bỏ sót câu mở đầu nêu chủ đề chính — hãy ưu tiên giữ câu mở đầu cốt lõi."
                )
        elif tw_i >= 1500 and isinstance(seg_entry, dict) and float(seg_entry.get("rouge_fail_rate") or 0.0) >= 0.20:
            cap_w = max(420, eff_high, eff_ext_min)
            anti_bullets.append(
                f"Bài dài ({tw_i} từ) thuộc nhóm từng trượt ROUGE-2 {float(seg_entry['rouge_fail_rate']):.0%}: "
                f"TUYỆT ĐỐI tránh chọn lan man vượt quá {cap_w} từ (và không dưới sàn cứng {eff_ext_min} từ); "
                "chỉ giữ luận điểm, sự kiện, số liệu cốt lõi nhất."
            )

    if anti_bullets:
        lines.append("### Cảnh báo tránh lỗi từ lịch sử chấm thực tế:")
        for b in anti_bullets[:2]:
            lines.append(f"- {b}")

    if not lines:
        return ""
    return "## KINH NGHIỆM TRÍCH CHỌN TỐI ƯU ROUGE-2 (HỌC TỪ DỮ LIỆU CHẤM THỰC TẾ)\n" + "\n".join(lines)


def format_abstract_anti_patterns(
    work_dir: str | Path | None,
    *,
    style: str = "",
    query_text: str = "",
    total_words: int = 0,
    exclude_stem: str = "",
) -> str:
    """Sinh tối đa 2 gạch đầu dòng cảnh báo tránh bẫy G-Eval / BARTScore có điều kiện cho `abstract.md`.

    Chỉ kích hoạt khi hồ sơ hiệu chỉnh đang bật và bài rơi vào phân khúc/cụm tương đồng có lịch sử
    trượt G-Eval cao (tuyệt đối không nhét văn bản lỗi vào prompt).
    """
    if not work_dir:
        return ""
    work_p = Path(work_dir)
    cal = load_calibration(work_p)
    if not isinstance(cal, dict) or not cal.get("enabled", False):
        return ""

    st_clean = nfc(str(style or "")).strip().lower()
    lb = length_bucket(int(total_words or 0)) if total_words and total_words > 0 else ""
    segs = (cal.get("budget_profile") or {}).get("segments") or {}
    seg_entry = (segs.get(f"{st_clean}|{lb}") if (st_clean and lb) else None) or (segs.get(f"*|{lb}") if lb else None)

    sim_g_fails = _find_similar_failures(
        work_p,
        metric="geval",
        query_text=query_text,
        style=st_clean,
        exclude_stem=exclude_stem,
        min_sim=0.08,
        top_k=5,
    )
    seg_g_rate = float(seg_entry.get("geval_fail_rate") or 0.0) if isinstance(seg_entry, dict) else 0.0
    if len(sim_g_fails) < 2 and seg_g_rate < 0.15:
        return ""

    alerts: list[str] = []
    if sim_g_fails:
        crit_cnt = sum(1 for _, c in sim_g_fails if int((c.get("features") or {}).get("critical_added") or 0) >= 3)
        long_sent_cnt = sum(1 for _, c in sim_g_fails if float((c.get("features") or {}).get("avg_sent_words") or 0.0) >= 40.0)
        novel_cnt = sum(1 for _, c in sim_g_fails if float((c.get("features") or {}).get("novel_word_ratio") or 0.0) >= 0.05)

        if crit_cnt >= 2:
            alerts.append(
                f"Cảnh báo từ {len(sim_g_fails)} bài cùng chủ đề từng trượt G-Eval: tránh lặp dày ≥ 3 cụm phê phán ngoài bản gốc "
                "và không đặt từ phê phán ở tiêu đề; chỉ định khung cô đọng 1–2 lần (nếu là bài chống phá trực tiếp Đảng/Nhà nước Việt Nam) "
                "và không rải dày quá nhiều cặp ngoặc kép rời rạc."
            )
        if long_sent_cnt >= 2 or novel_cnt >= 2:
            alerts.append(
                "Giữ câu biên soạn gọn gàng (~25–35 từ/câu, tránh viết câu lê thê >42 từ/câu) và bám sát thuật ngữ/cụm từ bản gốc "
                "(hạn chế dùng từ mới diễn giải xa nguồn để bảo vệ cả G-Eval lẫn BARTScore)."
            )

    if not alerts and seg_g_rate >= 0.15:
        alerts.append(
            f"Phân khúc `{st_clean or lb}` từng có tỷ lệ trượt G-Eval {seg_g_rate:.0%}: viết câu mạch lạc vừa phải (~25–35 từ/câu), "
            "bám sát từ ngữ bản gốc (độ phủ bigram cao) và rà kỹ tính nhất quán từng mệnh đề trước khi xuất."
        )

    if not alerts:
        return ""
    return (
        "## CẢNH BÁO TRÁNH LỖI G-EVAL / BARTSCORE TỪ CÁC BÀI TƯƠNG ĐỒNG TRƯỚC ĐÂY\n"
        + "\n".join(f"- {a}" for a in alerts[:2])
    )


def format_judge_memory(work_dir: str | Path | None, *, style: str = "") -> str:
    """Tạo khối ghi chú hiệu chỉnh giám khảo G-Eval nội bộ (`prompts/judge.md`, tối đa 5 dòng gọn)."""
    if not work_dir:
        return ""
    work_p = Path(work_dir)

    from ..memory.store import load_memory

    mem = load_memory(work_p)
    dr = mem.get("distilled_rules") or {}
    notes = list(dr.get("judge_calibration_notes") or []) if dr.get("enabled", True) else []

    cal = load_calibration(work_p)
    cal_enabled = isinstance(cal, dict) and bool(cal.get("enabled", False))
    lines = [f"- {n}" for n in notes[:4]]

    if cal_enabled and len(lines) < 5:
        gm = (cal.get("risk_models") or {}).get("geval") or {}
        if gm.get("active"):
            extra = (
                "Dữ liệu chấm G-Eval thực tế phạt mạnh các lỗi: (a) nhồi lặp ≥ 3 cụm phê phán ngoài bản gốc hoặc đặt từ phê phán ở tiêu đề, "
                "(b) câu biên soạn quá dài lê thê (> 42 từ/câu), (c) diễn giải xa từ ngữ gốc (tỷ lệ từ mới > 6%, độ phủ bigram thấp) "
                "và (d) rải dày cặp ngoặc kép/cụm dẫn ngôi thứ ba lặp lại vụn vặt."
            )
            if extra not in notes:
                lines.append(f"- {extra}")
        st_clean = nfc(str(style or "")).strip().lower()
        if st_clean == "chính luận" and len(lines) < 5:
            lines.append(
                "- Bài `chính luận` có tỷ lệ trượt G-Eval thực tế cao (34%): soi đặc biệt kỹ ranh giới 3 nhóm quan điểm nhạy cảm "
                "và không để vừa bị trung lập hóa vừa bị lạm dụng phê phán quá mức."
            )

    if not lines:
        return ""
    return "## LƯU Ý HIỆU CHỈNH GIÁM KHẢO TỪ KẾT QUẢ CHẤM THỰC TẾ\n" + "\n".join(lines[:5])


def build_rerun_refinement_hints(
    prev_state: dict | None,
    units_data: dict | None,
    cfg: dict,
    *,
    work_dir: str | Path | None = None,
    include_judge_abstract_issues: bool = False,
) -> dict[str, list[str]]:
    """Tạo gợi ý tinh chỉnh tự động (0 API) từ bản nháp trước khi người dùng bấm Chạy lại mà để trống ghi chú.

    Tách riêng gợi ý cho bước `extract` và `abstract`, chỉ nêu các vấn đề thực sự hành động được
    và LUÔN giữ mọi khuyến nghị số từ trích chọn trong vùng mục tiêu hợp lệ `[extract_target_low, extract_target_high]`
    (tuyệt đối không khuyên cắt dưới sàn cứng 10%).
    """
    empty: dict[str, list[str]] = {"extract": [], "abstract": []}
    if not isinstance(prev_state, dict) or not isinstance(units_data, dict):
        return empty

    prev_ext = nfc(str((prev_state.get("extract") or {}).get("text") or "")).strip()
    prev_abs = nfc(str((prev_state.get("abstract") or {}).get("text") or "")).strip()
    if not prev_ext and not prev_abs:
        return empty

    style = nfc(str((prev_state.get("label") or {}).get("value") or "")).strip()
    docs = units_data.get("docs") or []
    tw = int((units_data.get("budget") or {}).get("total_words") or 0)
    if tw <= 0:
        tw = sum(int(u.get("words") or 0) for d in docs for u in (d.get("units") or ()))

    budget: dict | None = None
    if tw > 0:
        from ..units.core import compute_budget

        budget = compute_budget(
            tw,
            cfg,
            style=style or None,
            has_query=bool(str(units_data.get("query") or "").strip()),
            n_docs=len(docs) or 1,
            work_dir=work_dir,
        )
    elif isinstance(units_data.get("budget"), dict):
        budget = units_data.get("budget")

    ext_min, t_low, t_high = _resolve_effective_extract_band(tw, None, budget)
    t_mid = int((budget or {}).get("extract_target_mid") or ((t_low + t_high) // 2))
    t_mid = max(t_low, min(t_high, t_mid)) if t_high >= t_low else t_low

    feats = extract_sample_features(units_data, style, prev_ext, prev_abs, cfg, run_local_checks=False)

    eval_risk: dict | None = None
    if work_dir and prev_ext:
        try:
            pred = predict_file_risk_live(
                units_data,
                style,
                prev_ext,
                prev_abs,
                cfg,
                work_dir=work_dir,
                stage="full" if prev_abs else "extract",
                local_error_codes=[],
                local_warning_codes=[],
            )
            if isinstance(pred, dict) and pred.get("available"):
                eval_risk = pred
        except Exception:  # noqa: BLE001
            eval_risk = None
    if eval_risk is None:
        raw_er = ((prev_state.get("checks") or {}).get("metrics") or {}).get("eval_risk")
        if isinstance(raw_er, dict) and raw_er.get("available"):
            eval_risk = raw_er

    prev_judge = prev_state.get("judge") if isinstance(prev_state.get("judge"), dict) else None

    extract_hints: list[str] = []
    if prev_ext:
        prev_ew = int(feats.get("extract_words") or 0)
        prev_comp = float(feats.get("compress") or 0.0)
        r2_est = float(feats.get("r2_est_current") or 0.0)
        r2_vs_ai = feats.get("r2_vs_ai_extract")
        r_prob = float((eval_risk or {}).get("rouge_fail_prob") or 0.0)
        r_elevated = bool(
            (eval_risk or {}).get("rouge_high_risk")
            or (eval_risk or {}).get("risk_level") in ("medium", "high")
            or r_prob >= 0.18
        )
        upper_half_thr = _extract_upper_half_threshold(t_low, t_high)

        if ext_min > 0 and prev_ew < ext_min:
            extract_hints.append(
                f"Bản trích chọn lần trước quá ngắn ({prev_ew} từ < sàn cứng 10% = {ext_min} từ). "
                f"Lần chạy lại này BẮT BUỘC bổ sung các câu ý cốt lõi để đạt khoảng {t_low}–{t_mid} từ."
            )
        elif t_high > 0 and prev_ew > t_high:
            aim_hi = max(t_low, min(t_mid, t_high))
            extract_hints.append(
                f"Bản trích chọn lần trước quá dài ({prev_ew} từ = {prev_comp:.1%}, vượt khung mục tiêu {t_low}–{t_high} từ). "
                f"Lần chạy lại này HÃY rút gọn rõ rệt về khoảng {t_low}–{aim_hi} từ "
                f"(tuyệt đối không dưới sàn cứng 10% = {ext_min} từ) bằng cách lược chi tiết/ví dụ phụ và dùng `excerpts` lọc đúng vế chính."
            )
        elif prev_ew >= upper_half_thr and (r_elevated or tw >= 1500):
            span = max(0, t_high - t_low)
            aim_hi = max(t_low + min(35, max(12, span // 3)), min(t_mid, prev_ew - 30))
            aim_hi = max(t_low, min(t_high, aim_hi))
            prob_part = f" (P(trượt ROUGE) = {r_prob:.0%})" if r_prob >= 0.15 else ""
            extract_hints.append(
                f"Bản trích chọn lần trước ({prev_ew} từ = {prev_comp:.1%}) đang ở nửa trên khung mục tiêu ({t_low}–{t_high} từ){prob_part}. "
                f"Lần chạy lại này HÃY cô đọng gọn hơn về vùng cận dưới khoảng {t_low}–{aim_hi} từ "
                f"(tuyệt đối không dưới sàn cứng 10% = {ext_min} từ) bằng `excerpts` để tăng Precision của ROUGE-2."
            )

        low_ai_r2 = bool(
            feats.get("has_sane_ai_extract")
            and isinstance(r2_vs_ai, (int, float))
            and float(r2_vs_ai) < 45.0
        )
        if r2_est < 45.0 or low_ai_r2:
            extract_hints.append(
                f"Độ trùng cụm từ trọng tâm lần trước còn thấp (ROUGE-2 ước lượng = {r2_est:.1f}% vs mặt bằng Đạt ~55%). "
                "Lần chạy lại này HÃY ưu tiên giữ câu mở đầu nêu luận đề, kết luận trọng tâm và các câu chứa từ khóa/thuật ngữ cốt lõi lặp nhiều trong bài gốc."
            )

        if prev_judge and prev_judge.get("extract_ok") is False:
            ext_issue = nfc(str(prev_judge.get("extract_issue") or "")).strip()
            if ext_issue:
                extract_hints.append(f"[G-Eval lần trước góp ý Bản trích chọn] {ext_issue}")

    abstract_hints: list[str] = []
    if prev_abs:
        crit = int(feats.get("critical_added") or 0)
        crit_t = int(feats.get("critical_title_hits") or 0)
        avg_sw = float(feats.get("avg_sent_words") or 0.0)
        tp = int(feats.get("third_person_markers") or 0)
        nwr = float(feats.get("novel_word_ratio") or 0.0)
        bi_cov = float(feats.get("bi_src_cov") or 1.0)
        qp = int(feats.get("quote_pair_count") or 0)
        bart_est = float(feats.get("bart_est_current") or -1.0)

        if crit >= 3 or crit_t > 0:
            extra_t = " và đặt từ phê phán ở tiêu đề" if crit_t > 0 else ""
            abstract_hints.append(
                f"Bản biên soạn lần trước nhồi {crit} cụm phê phán ngoài bản gốc{extra_t}. "
                "Lần chạy lại này BẮT BUỘC tiết chế còn tối đa 1–2 khung phê phán cô đọng (và tuyệt đối không đặt từ phê phán ở tiêu đề)."
            )
        if avg_sw >= 40.0:
            abstract_hints.append(
                f"Bản biên soạn lần trước có câu quá dài (trung bình {avg_sw:.1f} từ/câu vs bài Đạt ~25–35 từ/câu). "
                "Lần chạy lại này BẮT BUỘC tách thành các câu ngắn gọn dưới 35 từ/câu, mạch lạc, không nhồi nhiều vế ghép dài trong một câu."
            )
        if tp >= 5:
            abstract_hints.append(
                f"Bản biên soạn lần trước lặp dày cụm dẫn ngôi thứ ba ({tp} lần). "
                "Lần chạy lại này HÃY gom chủ thể dẫn tự nhiên ở đầu đoạn/nhóm ý (khoảng 2–4 cụm dẫn, tránh lặp 'theo tác giả / bài viết / người viết' ở mọi câu) "
                "trong khi vẫn giữ đúng quy tắc dẫn nguồn cho ý kiến chưa kiểm chứng/nhạy cảm."
            )
        bi_cov_thr = 0.52 if style.lower() == "sinh hoạt hằng ngày" else 0.60
        far_parts: list[str] = []
        if nwr >= 0.045:
            far_parts.append(f"tỷ lệ từ mới ngoài gốc {nwr:.1%}")
        if bi_cov < bi_cov_thr:
            far_parts.append(f"độ bám bigram gốc {bi_cov:.2f}")
        if bart_est < -1.35:
            far_parts.append(f"BARTScore ước lượng {bart_est:.2f}")
        if far_parts:
            abstract_hints.append(
                f"Bản biên soạn lần trước diễn đạt hơi xa từ ngữ gốc ({', '.join(far_parts)}). "
                "Lần chạy lại này HÃY dùng lại sát thuật ngữ, cụm từ và số liệu nguyên dạng từ bản gốc/bản trích chọn."
            )
        if qp >= 4:
            abstract_hints.append(
                f"Bản biên soạn lần trước dùng nhiều cặp ngoặc kép ({qp} cặp) dễ làm vụn mạch văn; "
                "chỉ đặt ngoặc kép cho cụm từ quy chụp hoặc thuật ngữ thực sự cần thiết."
            )

        if include_judge_abstract_issues and prev_judge:
            j_issues = [nfc(str(x)).strip() for x in (prev_judge.get("issues") or ()) if str(x).strip()]
            for iss in j_issues[:2]:
                abstract_hints.append(f"[G-Eval lần trước góp ý] {iss}")

    max_abs = 4 if include_judge_abstract_issues else 3
    return {
        "extract": extract_hints[:3],
        "abstract": abstract_hints[:max_abs],
    }


def format_rerun_hints(hints: list[str] | tuple[str, ...] | None) -> str:
    """Định dạng danh sách gợi ý tinh chỉnh chạy lại thành gạch đầu dòng gọn cho prompt."""
    clean = [nfc(str(h)).strip() for h in (hints or ()) if str(h).strip()]
    return "\n".join(f"- {h}" for h in clean)


def build_failure_patterns_summary(work_dir: str | Path) -> str:
    """Tóm tắt gọn thống kê lỗi thực tế từ `work/eval_corpus.sqlite` để nạp cho bước đúc kết quy tắc đối chiếu."""
    samples = load_eval_samples(work_dir, statuses=(EVAL_STATUS_PASS, EVAL_STATUS_FAIL))
    if not samples:
        return ""
    passed = [s for s in samples if s["eval_status"] == EVAL_STATUS_PASS]
    failed = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL]
    if not failed:
        return ""

    r_fails = [s for s in failed if "rouge" in (s.get("failed_metrics") or ())]
    g_fails = [s for s in failed if "geval" in (s.get("failed_metrics") or ())]
    b_fails = [s for s in failed if "bartscore" in (s.get("failed_metrics") or ())]

    p_ew = _median([float(s["extract_words"]) for s in passed if s.get("extract_words")])
    r_ew = _median([float(s["extract_words"]) for s in r_fails if s.get("extract_words")])
    p_asw = _median([float((s.get("features") or {}).get("avg_sent_words") or 0.0) for s in passed if (s.get("features") or {}).get("avg_sent_words")])
    g_asw = _median([float((s.get("features") or {}).get("avg_sent_words") or 0.0) for s in g_fails if (s.get("features") or {}).get("avg_sent_words")])
    p_nwr = _median([float((s.get("features") or {}).get("novel_word_ratio") or 0.0) for s in passed])
    g_nwr = _median([float((s.get("features") or {}).get("novel_word_ratio") or 0.0) for s in g_fails])
    g_crit = sum(1 for s in g_fails if int((s.get("features") or {}).get("critical_added") or 0) >= 3)

    lines = [
        f"- Tổng kho đã chấm: {len(samples)} bài (Đạt: {len(passed)} = {len(passed)/len(samples):.1%}, Không đạt: {len(failed)}).",
        f"- Phân rã lỗi thật: ROUGE-2 = {len(r_fails)} bài, G-Eval = {len(g_fails)} bài, BARTScore = {len(b_fails)} bài.",
    ]
    if p_ew and r_ew:
        lines.append(
            f"- Lỗi ROUGE-2: trung vị số từ trích chọn bài trượt là {int(round(r_ew))} từ (so với bài Đạt {int(round(p_ew))} từ)."
        )
    if g_fails:
        parts = []
        if g_crit:
            parts.append(f"{g_crit}/{len(g_fails)} bài nhồi ≥ 3 cụm phê phán ngoài gốc")
        if p_asw and g_asw:
            parts.append(f"câu biên soạn dài hơn ({g_asw:.1f} vs {p_asw:.1f} từ/câu)")
        if p_nwr is not None and g_nwr is not None:
            parts.append(f"tỷ lệ từ mới ngoài gốc cao hơn ({g_nwr:.1%} vs {p_nwr:.1%})")
        if parts:
            lines.append("- Lỗi G-Eval: " + "; ".join(parts) + ".")
    return "\n".join(lines)


def select_contrastive_pairs_for_distill(work_dir: str | Path, *, max_pairs: int = 10) -> list[dict]:
    """Chọn tối đa `max_pairs` cặp đối chiếu `Đạt vs Không đạt` giàu thông tin nhất cho `distill_rules.md`.

    Ưu tiên 1: Cặp trên CÙNG 1 bài (`stem`) trượt đợt trước → đạt đợt sau (`get_paired_improvements`).
    Ưu tiên 2: Cặp khác bài cùng phong cách & tương đồng TF-IDF nhất, bao phủ đều cả lỗi `rouge` và `geval`.
    """
    from ..memory.retrieval import _compute_tfidf_cosine_batch, _tokenize_vi, is_clean_style_sample

    pairs_out: list[dict] = []
    used_fail_stems: set[str] = set()

    def _pack_pair(fail_s: dict, pass_s: dict, *, same_stem: bool) -> dict:
        ff = fail_s.get("features") or {}
        pf = pass_s.get("features") or {}
        fms = list(fail_s.get("failed_metrics") or ())
        delta_parts: list[str] = []
        delta_parts.append(
            f"Trích chọn: Đạt {pass_s.get('extract_words', 0)}w ({float(pass_s.get('compress') or 0):.0%}) "
            f"vs Trượt {fail_s.get('extract_words', 0)}w ({float(fail_s.get('compress') or 0):.0%})"
        )
        if fail_s.get("rouge_real") is not None:
            delta_parts.append(f"rouge={float(fail_s['rouge_real']):.3f}")
        if fail_s.get("geval_real") is not None:
            delta_parts.append(f"geval={float(fail_s['geval_real']):.2f}")
        if fail_s.get("bartscore_real") is not None and "bartscore" in fms:
            delta_parts.append(f"bartscore={float(fail_s['bartscore_real']):.2f}")
        if ff.get("critical_added") or pf.get("critical_added"):
            delta_parts.append(
                f"cụm phê phán thêm: Đạt={int(pf.get('critical_added') or 0)} vs Trượt={int(ff.get('critical_added') or 0)}"
            )
        if ff.get("avg_sent_words") and pf.get("avg_sent_words"):
            delta_parts.append(
                f"từ/câu: Đạt={float(pf['avg_sent_words']):.1f} vs Trượt={float(ff['avg_sent_words']):.1f}"
            )
        if ff.get("novel_word_ratio") is not None and pf.get("novel_word_ratio") is not None:
            delta_parts.append(
                f"từ mới ngoài gốc: Đạt={float(pf['novel_word_ratio']):.1%} vs Trượt={float(ff['novel_word_ratio']):.1%}"
            )
        return {
            "same_stem": same_stem,
            "style": pass_s.get("style") or fail_s.get("style") or "",
            "fail_stem": fail_s.get("stem", ""),
            "pass_stem": pass_s.get("stem", ""),
            "failed_metrics": ", ".join(fms) or "(không rõ)",
            "delta_summary": "; ".join(delta_parts),
            "pass_abstract": truncate_on_sentence_boundary(str(pass_s.get("abstract_text") or ""), 480),
            "fail_abstract": truncate_on_sentence_boundary(str(fail_s.get("abstract_text") or ""), 480),
            "bartscore_hint": truncate_on_sentence_boundary(str(fail_s.get("bartscore_hint") or ""), 380),
        }

    # 1. Cặp cùng 1 stem (trượt -> đạt)
    for item in get_paired_improvements(work_dir):
        if len(pairs_out) >= max_pairs:
            break
        pairs_out.append(_pack_pair(item["fail_attempt"], item["pass_attempt"], same_stem=True))
        used_fail_stems.add(item["stem"])

    if len(pairs_out) >= max_pairs:
        return pairs_out[:max_pairs]

    # 2. Cặp tương đồng TF-IDF cùng phong cách giữa tập Trượt và tập Đạt sạch
    all_samples = load_eval_samples(work_dir, statuses=(EVAL_STATUS_PASS, EVAL_STATUS_FAIL))
    clean_passes = [
        s for s in all_samples
        if s["eval_status"] == EVAL_STATUS_PASS
        and is_clean_style_sample({
            "eval_failed": False,
            "eval_status": EVAL_STATUS_PASS,
            "abstract_sample": s.get("abstract_text") or "",
            "extract_sample": s.get("extract_text") or "",
            "snippet": s.get("source_snippet") or "",
        })
    ]
    fails = [
        s for s in all_samples
        if s["eval_status"] == EVAL_STATUS_FAIL and s["stem"] not in used_fail_stems
    ]
    if not clean_passes or not fails:
        return pairs_out

    # Chia đều hạn mức cho lỗi ROUGE, lỗi G-Eval (cả có và không có phê phán) và bài có bartscore_hint
    want_rem = max_pairs - len(pairs_out)
    selected_fails: list[dict] = []
    seen_f: set[str] = set()

    def _pick_from(bucket: list[dict], limit: int) -> None:
        style_cnt: Counter[str] = Counter()
        for f_item in bucket:
            if len(selected_fails) >= want_rem or limit <= 0:
                break
            st_k = f_item["stem"]
            if st_k in seen_f:
                continue
            if style_cnt[f_item["style"]] >= 2 and len(bucket) > 4:
                continue
            seen_f.add(st_k)
            style_cnt[f_item["style"]] += 1
            selected_fails.append(f_item)
            limit -= 1

    hint_fails = [f for f in fails if str(f.get("bartscore_hint") or "").strip()]
    geval_noncrit = [
        f for f in fails
        if "geval" in (f.get("failed_metrics") or ())
        and int((f.get("features") or {}).get("critical_added") or 0) == 0
    ]
    geval_crit = [
        f for f in fails
        if "geval" in (f.get("failed_metrics") or ())
        and int((f.get("features") or {}).get("critical_added") or 0) >= 3
    ]
    rouge_only = [f for f in fails if set(f.get("failed_metrics") or ()) == {"rouge"}]
    rouge_only.sort(key=lambda x: -int(x.get("extract_words") or 0))

    _pick_from(hint_fails, 1)
    _pick_from(geval_noncrit, max(2, want_rem // 3))
    _pick_from(geval_crit, max(2, want_rem // 4))
    _pick_from(rouge_only, want_rem)
    _pick_from(fails, want_rem)

    # Ghép từng bài trượt với bài Đạt sạch cùng phong cách giống nhất theo TF-IDF
    pass_by_style: dict[str, list[tuple[dict, list[str]]]] = {}
    for ps in clean_passes:
        toks = _tokenize_vi(f"{ps.get('source_snippet', '')} {ps.get('abstract_text', '')[:400]}")
        if toks:
            pass_by_style.setdefault(ps["style"], []).append((ps, toks))

    used_pass_stems: set[str] = set()
    for fs in selected_fails:
        if len(pairs_out) >= max_pairs:
            break
        st_pool = pass_by_style.get(fs["style"]) or []
        if not st_pool:
            continue
        f_toks = _tokenize_vi(f"{fs.get('source_snippet', '')} {fs.get('abstract_text', '')[:400]}")
        if not f_toks:
            continue
        sims = _compute_tfidf_cosine_batch(f_toks, [t for _, t in st_pool])
        best_p = None
        best_sc = -1.0
        for (ps, _), sim in zip(st_pool, sims):
            if ps["stem"] in used_pass_stems:
                continue
            sc = sim + (0.06 if ps["length_bucket"] == fs["length_bucket"] else 0.0)
            if sc > best_sc:
                best_sc = sc
                best_p = ps
        if best_p is not None:
            used_pass_stems.add(best_p["stem"])
            pairs_out.append(_pack_pair(fs, best_p, same_stem=False))

    return pairs_out[:max_pairs]
