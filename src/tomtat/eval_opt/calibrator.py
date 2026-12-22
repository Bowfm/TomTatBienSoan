"""Hiệu chỉnh ngân sách trích chọn thực nghiệm (Empirical Bayes), kiểm định bộ ước lượng và quản lý `work/eval_calibration.json`."""
from __future__ import annotations

import copy
from datetime import datetime
import json
import math
import os
from pathlib import Path
import threading
from typing import Any

from .. import STYLES
from ..state import read_json, write_json_atomic
from ..textutil import nfc
from .corpus import (
    EVAL_STATUS_FAIL,
    EVAL_STATUS_PASS,
    _connect,
    _median,
    _quantile,
    _spearman_corr,
    _univariate_auc,
    eval_corpus_path,
    init_eval_corpus_db,
    load_eval_samples,
)
from .features import extract_sample_features, length_bucket
from .risk_model import DEFAULT_L2_REG, predict_pass_risk, train_all_risk_models


CALIBRATION_FILENAME = "eval_calibration.json"
CALIBRATION_SCHEMA_VERSION = 1
SHRINKAGE_PRIOR_N = 25.0

_BUCKET_REP_WORDS: dict[str, int] = {
    "<500": 350,
    "500-999": 750,
    "1000-1499": 1200,
    "1500-2499": 1900,
    "2500-3999": 3000,
    ">=4000": 4500,
}

_CAL_LOCK = threading.RLock()
_CAL_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def calibration_path(work_dir: str | Path) -> Path:
    return Path(work_dir) / CALIBRATION_FILENAME


def _cal_cache_key(p: Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def load_calibration(work_dir: str | Path | None) -> dict | None:
    """Đọc hồ sơ hiệu chỉnh từ `work/eval_calibration.json` (cache RAM theo `(mtime_ns, size)`)."""
    if not work_dir:
        return None
    p = calibration_path(work_dir)
    key = _cal_cache_key(p)
    with _CAL_LOCK:
        try:
            st = os.stat(p)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            _CAL_CACHE.pop(key, None)
            return None
        cached = _CAL_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
        raw = read_json(p)
        if not isinstance(raw, dict):
            _CAL_CACHE.pop(key, None)
            return None
        _CAL_CACHE[key] = (sig, raw)
        return raw


def _save_calibration(work_dir: str | Path, data: dict) -> dict:
    p = calibration_path(work_dir)
    key = _cal_cache_key(p)
    with _CAL_LOCK:
        write_json_atomic(p, data)
        try:
            st = os.stat(p)
            _CAL_CACHE[key] = ((st.st_mtime_ns, st.st_size), copy.deepcopy(data))
        except OSError:
            _CAL_CACHE.pop(key, None)
    return data


def set_calibration_enabled(work_dir: str | Path, enabled: bool) -> dict:
    """Bật/tắt nhanh hồ sơ hiệu chỉnh trong `work/eval_calibration.json` mà không xóa dữ liệu."""
    cal = load_calibration(work_dir)
    if not isinstance(cal, dict):
        raise FileNotFoundError(f"Chưa có hồ sơ hiệu chỉnh tại {calibration_path(work_dir)}.")
    updated = copy.deepcopy(cal)
    updated["enabled"] = bool(enabled)
    updated["updated_at"] = datetime.now().isoformat(timespec="seconds")
    return _save_calibration(work_dir, updated)


def _compute_estimator_diagnostics(samples: list[dict]) -> dict:
    """Kiểm định độ chính xác các bộ ước lượng cục bộ (`estimate_rouge2`, `estimate_bartscore`) trên dữ liệu thật."""
    rouge_fails = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL and "rouge" in (s.get("failed_metrics") or ())]
    rouge_ok = [s for s in samples if not (s["eval_status"] == EVAL_STATUS_FAIL and "rouge" in (s.get("failed_metrics") or ()))]
    geval_fails = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL and "geval" in (s.get("failed_metrics") or ())]
    geval_ok = [s for s in samples if not (s["eval_status"] == EVAL_STATUS_FAIL and "geval" in (s.get("failed_metrics") or ()))]

    failed_all = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL]

    rouge_signals: list[dict] = []
    for fk in (
        "extract_words",
        "total_words",
        "r2_est_current",
        "r2_submodular",
        "r2_global",
        "r2_vs_ai_extract",
        "r2_vs_ai_precision",
        "compress",
    ):
        fv = [float(v) for s in rouge_fails if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
        ov = [float(v) for s in rouge_ok if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
        auc = _univariate_auc(fv, ov)
        xs, ys = [], []
        for s in failed_all:
            rv = s.get("rouge_real")
            v = (s.get("features") or {}).get(fk)
            if isinstance(rv, (int, float)) and isinstance(v, (int, float)):
                xs.append(float(v))
                ys.append(float(rv))
        rho = _spearman_corr(xs, ys)
        rouge_signals.append({
            "feature": fk,
            "auc_fail_higher": auc,
            "spearman_rouge_real": rho,
            "fail_median": _median(fv),
            "ok_median": _median(ov),
        })

    geval_signals: list[dict] = []
    for fk in (
        "critical_added",
        "novel_word_ratio",
        "quote_pair_count",
        "avg_sent_words",
        "bart_est_current",
        "bi_src_cov",
        "third_person_markers",
    ):
        fv = [float(v) for s in geval_fails if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
        ov = [float(v) for s in geval_ok if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
        geval_signals.append({
            "feature": fk,
            "auc_fail_higher": _univariate_auc(fv, ov),
            "fail_median": _median(fv),
            "ok_median": _median(ov),
        })

    return {
        "rouge_signals": rouge_signals,
        "geval_signals": geval_signals,
    }


def _segment_scales_from_stats(
    *,
    n: int,
    pass_rate: float,
    rouge_fail_rate: float,
    lb_name: str,
    base_mid: int,
    base_high: int,
    pass_ext_med: float | None,
) -> tuple[float, float, float, str]:
    """Tính hệ số hiệu chỉnh có giới hạn an toàn `(low_scale, mid_scale, high_scale, note)` bằng Empirical Bayes.

    Chống thiên lệch chọn mẫu (selection bias):
    - Không bao giờ nới lỏng ngân sách bài dài (`>= 1500` từ) theo trung vị lịch sử cũ trước BUG-151.
    - Với phân khúc trượt ROUGE cao (`>= 10%`), co chặt mượt về vùng trích ngắn hơn tỷ lệ thuận với `n / (n + 25)`.
    - Chỉ nới nhẹ tối đa `+5%` cho phân khúc ngắn/trung bình (`< 1500` từ) có bằng chứng đạt rất cao (`>= 88%`, `n >= 20`, `rouge_fail <= 6%`).
    """
    w = n / (n + SHRINKAGE_PRIOR_N) if n > 0 else 0.0
    is_long_bucket = lb_name in ("1500-2499", "2500-3999", ">=4000")

    if rouge_fail_rate >= 0.10:
        # Co chặt tương ứng mức vượt ngưỡng lỗi ROUGE (giới hạn tối đa -14% để không ép quá cụt)
        excess = min(0.45, rouge_fail_rate - 0.08)
        tighten = w * min(0.14, excess * 0.36)
        mid_scale = round(max(0.86, 1.0 - tighten), 4)
        high_scale = round(max(0.84, 1.0 - tighten * 1.15), 4)
        low_scale = round(max(0.90, 1.0 - tighten * 0.55), 4)
        note = f"Siết gọn ({mid_scale:.2f}x mid / {high_scale:.2f}x high) do trượt ROUGE {rouge_fail_rate:.1%} (n={n})."
        return low_scale, mid_scale, high_scale, note

    if (
        not is_long_bucket
        and n >= 20
        and pass_rate >= 0.88
        and rouge_fail_rate <= 0.06
        and pass_ext_med is not None
        and base_mid > 0
        and pass_ext_med > base_mid
    ):
        relax = w * min(0.05, max(0.0, (pass_ext_med - base_mid) / max(100.0, base_mid) * 0.15))
        mid_scale = round(min(1.05, 1.0 + relax), 4)
        high_scale = round(min(1.05, 1.0 + relax), 4)
        low_scale = 1.0
        note = f"Giữ vùng ngọt ổn định ({mid_scale:.2f}x) nhờ tỷ lệ đạt cao {pass_rate:.1%} (n={n})."
        return low_scale, mid_scale, high_scale, note

    return 1.0, 1.0, 1.0, f"Giữ nguyên ngân sách nền BUG-151 (đạt {pass_rate:.1%}, trượt ROUGE {rouge_fail_rate:.1%}, n={n})."


def build_empirical_budget_profile(samples: list[dict], cfg: dict) -> dict:
    """Xây hồ sơ ngân sách thực nghiệm theo từng phân khúc `(style | *) × length_bucket`."""
    from ..units.core import compute_budget

    # Tính trước base budget cho từng bậc độ dài (không truyền work_dir để lấy chuẩn nền thuần từ config.yaml)
    base_by_bucket: dict[str, dict] = {
        lb: compute_budget(rep_w, cfg) for lb, rep_w in _BUCKET_REP_WORDS.items()
    }

    grouped: dict[tuple[str, str], list[dict]] = {}
    by_lb_all: dict[str, list[dict]] = {}
    for s in samples:
        st_name = nfc(str(s.get("style") or "")).strip().lower()
        lb_name = str(s.get("length_bucket") or length_bucket(int(s.get("total_words") or 0)))
        if lb_name not in _BUCKET_REP_WORDS:
            continue
        by_lb_all.setdefault(lb_name, []).append(s)
        if st_name in STYLES:
            grouped.setdefault((st_name, lb_name), []).append(s)

    def _build_entry(seg_items: list[dict], lb_name: str, style_label: str) -> dict:
        n = len(seg_items)
        p_items = [x for x in seg_items if x["eval_status"] == EVAL_STATUS_PASS]
        r_fails = [x for x in seg_items if x["eval_status"] == EVAL_STATUS_FAIL and "rouge" in (x.get("failed_metrics") or ())]
        g_fails = [x for x in seg_items if x["eval_status"] == EVAL_STATUS_FAIL and "geval" in (x.get("failed_metrics") or ())]
        pass_rate = round(len(p_items) / n, 4) if n else 0.0
        r_fail_rate = round(len(r_fails) / n, 4) if n else 0.0
        g_fail_rate = round(len(g_fails) / n, 4) if n else 0.0

        p_ext = [float(x["extract_words"]) for x in p_items if x.get("extract_words")]
        p_bt = [float(x["ratio_bt"]) for x in p_items if x.get("ratio_bt")]
        p_bi = [
            float(v) for x in p_items
            if isinstance((v := (x.get("features") or {}).get("bi_src_cov")), (int, float))
        ]
        p_asw = [
            float(v) for x in p_items
            if isinstance((v := (x.get("features") or {}).get("avg_sent_words")), (int, float))
        ]
        base = base_by_bucket[lb_name]
        low_sc, mid_sc, high_sc, note = _segment_scales_from_stats(
            n=n,
            pass_rate=pass_rate,
            rouge_fail_rate=r_fail_rate,
            lb_name=lb_name,
            base_mid=int(base["extract_target_mid"]),
            base_high=int(base["extract_target_high"]),
            pass_ext_med=_median(p_ext),
        )
        rep_w = _BUCKET_REP_WORDS[lb_name]
        cal_b = _apply_scales_to_budget(base, rep_w, cfg, low_sc, mid_sc, high_sc)

        return {
            "style": style_label,
            "length_bucket": lb_name,
            "n": n,
            "passed": len(p_items),
            "rouge_fail": len(r_fails),
            "geval_fail": len(g_fails),
            "pass_rate": pass_rate,
            "rouge_fail_rate": r_fail_rate,
            "geval_fail_rate": g_fail_rate,
            "low_scale": low_sc,
            "mid_scale": mid_sc,
            "high_scale": high_sc,
            "base_target_low": int(base["extract_target_low"]),
            "base_target_mid": int(base["extract_target_mid"]),
            "base_target_high": int(base["extract_target_high"]),
            "target_low": int(cal_b["extract_target_low"]),
            "target_mid": int(cal_b["extract_target_mid"]),
            "target_high": int(cal_b["extract_target_high"]),
            "pass_ext_p25": _quantile(p_ext, 0.25),
            "pass_ext_med": _median(p_ext),
            "pass_ext_p75": _quantile(p_ext, 0.75),
            "pass_bt_med": _median(p_bt),
            "pass_bi_src_p25": _quantile(p_bi, 0.25),
            "pass_bi_src_med": _median(p_bi),
            "pass_avg_sent_p75": _quantile(p_asw, 0.75),
            "note": note,
        }

    segments: dict[str, dict] = {}
    for lb_name, items in sorted(by_lb_all.items()):
        segments[f"*|{lb_name}"] = _build_entry(items, lb_name, "*")
    for (st_name, lb_name), items in sorted(grouped.items()):
        if len(items) < 5:
            continue
        segments[f"{st_name}|{lb_name}"] = _build_entry(items, lb_name, st_name)

    return {
        "shrinkage_prior_n": SHRINKAGE_PRIOR_N,
        "segments": segments,
    }


def _apply_scales_to_budget(
    base_budget: dict,
    total_words: int,
    cfg: dict,
    low_scale: float,
    mid_scale: float,
    high_scale: float,
) -> dict:
    """Áp hệ số co/giãn an toàn lên `base_budget`, tuyệt đối giữ mọi bất biến cứng `10%–50%` và `long_doc_floor_ratio`."""
    total_i = max(0, int(total_words or base_budget.get("total_words") or 0))
    if total_i <= 0:
        return dict(base_budget)

    ext_min = int(base_budget["extract_min"])
    ext_max = int(base_budget["extract_max"])
    if ext_max < ext_min:
        return dict(base_budget)

    e_cfg = cfg.get("extract") or {}
    g_cfg = cfg.get("grading") or {}
    c_min = float(g_cfg.get("compress_min", 0.10))
    floor_ratio = max(c_min + 0.02, float(e_cfg.get("long_doc_floor_ratio", 0.12)))
    safe_floor = max(ext_min, math.ceil(total_i * floor_ratio)) if total_i >= 1200 else ext_min

    low_sc = max(0.84, min(1.06, float(low_scale)))
    mid_sc = max(0.84, min(1.06, float(mid_scale)))
    high_sc = max(0.84, min(1.06, float(high_scale)))

    high_w = round(int(base_budget["extract_target_high"]) * high_sc)
    mid_w = round(int(base_budget["extract_target_mid"]) * mid_sc)
    low_w = round(int(base_budget["extract_target_low"]) * low_sc)

    high_w = max(safe_floor, min(ext_max, high_w))
    mid_w = max(safe_floor, min(high_w, mid_w))
    low_w = max(safe_floor, min(mid_w, low_w))

    out = dict(base_budget)
    out["extract_target_low"] = low_w
    out["extract_target_mid"] = mid_w
    out["extract_target_high"] = high_w
    out["target_low_pct"] = int(round(low_w / total_i * 100))
    out["target_mid_pct"] = int(round(mid_w / total_i * 100))
    out["target_high_pct"] = int(round(high_w / total_i * 100))
    return out


def apply_calibrated_budget(
    base_budget: dict,
    total_words: int,
    cfg: dict,
    *,
    style: str | None = None,
    has_query: bool | None = None,
    n_docs: int = 1,
    work_dir: str | Path | None = None,
) -> dict:
    """Điều chỉnh `base_budget` theo `work/eval_calibration.json` nếu hồ sơ đang bật (`enabled=True`)."""
    del has_query, n_docs  # Dự phòng mở rộng khi có dữ liệu đa văn bản & query đủ lớn
    if not work_dir or total_words <= 0:
        return base_budget
    cal = load_calibration(work_dir)
    if not isinstance(cal, dict) or not cal.get("enabled", False):
        return base_budget
    segs = (cal.get("budget_profile") or {}).get("segments") or {}
    if not segs:
        return base_budget

    lb = length_bucket(total_words)
    st_clean = nfc(str(style or "")).strip().lower()
    entry = segs.get(f"{st_clean}|{lb}") if st_clean else None
    if entry is None:
        entry = segs.get(f"*|{lb}")
    if not isinstance(entry, dict):
        return base_budget

    return _apply_scales_to_budget(
        base_budget,
        total_words,
        cfg,
        low_scale=float(entry.get("low_scale", 1.0)),
        mid_scale=float(entry.get("mid_scale", 1.0)),
        high_scale=float(entry.get("high_scale", 1.0)),
    )


def _compute_combined_backtest(samples: list[dict], calibration: dict) -> dict:
    """Đánh giá hiệu năng kết hợp của bộ dự báo rủi ro trên toàn tập (so sánh với bộ kiểm tra ERROR hiện hành)."""
    passed = [s for s in samples if s["eval_status"] == EVAL_STATUS_PASS]
    failed = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL]
    r_fails = [s for s in failed if "rouge" in (s.get("failed_metrics") or ())]
    g_fails = [s for s in failed if "geval" in (s.get("failed_metrics") or ())]

    def _eval_subset(subset: list[dict]) -> dict:
        n = len(subset)
        high_cnt = 0
        med_plus_cnt = 0
        r_high_cnt = 0
        g_high_cnt = 0
        cur_err_cnt = 0
        for s in subset:
            f = s.get("features") or {}
            if f.get("local_error_codes"):
                cur_err_cnt += 1
            pred = predict_pass_risk(f, calibration, stage="full")
            if pred["risk_level"] == "high":
                high_cnt += 1
            if pred["risk_level"] in ("high", "medium"):
                med_plus_cnt += 1
            if pred["rouge_high_risk"]:
                r_high_cnt += 1
            if pred["geval_high_risk"]:
                g_high_cnt += 1
        return {
            "total": n,
            "current_error_caught": cur_err_cnt,
            "current_error_rate": round(cur_err_cnt / n, 4) if n else 0.0,
            "high_risk_flagged": high_cnt,
            "high_risk_rate": round(high_cnt / n, 4) if n else 0.0,
            "medium_or_high_flagged": med_plus_cnt,
            "medium_or_high_rate": round(med_plus_cnt / n, 4) if n else 0.0,
            "rouge_high_flagged": r_high_cnt,
            "geval_high_flagged": g_high_cnt,
        }

    return {
        "on_verified_pass": _eval_subset(passed),
        "on_verified_fail_all": _eval_subset(failed),
        "on_rouge_fail": _eval_subset(r_fails),
        "on_geval_fail": _eval_subset(g_fails),
    }


def run_calibration(
    work_dir: str | Path,
    cfg: dict,
    *,
    report_id: str | None = None,
    apply: bool = True,
    l2_reg: float = DEFAULT_L2_REG,
) -> dict:
    """Chạy trọn quy trình hiệu chỉnh thực nghiệm + huấn luyện & kiểm định chéo 5-fold CV bộ dự báo rủi ro."""
    work_p = Path(work_dir)
    samples = load_eval_samples(work_p, report_id=report_id, statuses=(EVAL_STATUS_PASS, EVAL_STATUS_FAIL))
    if not samples:
        raise ValueError(
            "Chưa có dữ liệu bài đã chấm trong work/eval_corpus.sqlite. "
            "Hãy chạy `tomtat eval import ...` trước khi hiệu chỉnh."
        )

    passed_cnt = sum(1 for s in samples if s["eval_status"] == EVAL_STATUS_PASS)
    failed_cnt = sum(1 for s in samples if s["eval_status"] == EVAL_STATUS_FAIL)
    now_str = datetime.now().isoformat(timespec="seconds")

    budget_profile = build_empirical_budget_profile(samples, cfg)
    risk_models = train_all_risk_models(samples, l2_reg=l2_reg)
    diagnostics = _compute_estimator_diagnostics(samples)

    calibration: dict[str, Any] = {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "enabled": bool(apply),
        "created_at": now_str,
        "updated_at": now_str,
        "report_id_filter": report_id or "",
        "sample_count": len(samples),
        "pass_count": passed_cnt,
        "fail_count": failed_cnt,
        "pass_rate": round(passed_cnt / len(samples), 4) if samples else 0.0,
        "budget_profile": budget_profile,
        "risk_models": risk_models,
        "estimator_diagnostics": diagnostics,
    }
    calibration["backtest"] = _compute_combined_backtest(samples, calibration)

    # Lưu bản ghi lịch sử vào bảng `calibration_runs` trong SQLite
    db_path = init_eval_corpus_db(work_p)
    cv_summary = {
        m_name: {
            "active": bool(m.get("active")),
            "mode": m.get("mode"),
            "n_fail": m.get("n_fail"),
            "cv_auc": m.get("cv_auc"),
            "cv_ap": m.get("cv_ap"),
            "cv_brier": m.get("cv_brier"),
            "high_risk_metrics": m.get("high_risk_metrics"),
            "warn_metrics": m.get("warn_metrics"),
        }
        for m_name, m in risk_models.items()
    }
    conn = _connect(db_path)
    try:
        if apply:
            conn.execute("UPDATE calibration_runs SET active = 0")
        cur = conn.execute(
            """
            INSERT INTO calibration_runs (
                created_at, sample_count, pass_count, fail_count, cv_metrics_json, profile_json, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_str,
                len(samples),
                passed_cnt,
                failed_cnt,
                json.dumps(cv_summary, ensure_ascii=False),
                json.dumps(budget_profile, ensure_ascii=False),
                1 if apply else 0,
            ),
        )
        run_id = int(cur.lastrowid or 0)
        conn.commit()
    finally:
        conn.close()

    calibration["run_id"] = run_id
    if apply or not calibration_path(work_p).exists():
        _save_calibration(work_p, calibration)

    return calibration


def predict_file_risk_live(
    units_data: dict,
    style: str,
    extract: str,
    abstract: str,
    cfg: dict,
    *,
    work_dir: str | Path | None = None,
    stage: str = "full",
    local_error_codes: list[str] | None = None,
    local_warning_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Dự báo rủi ro trực tiếp (0 API) cho 1 bài đang biên soạn/duyệt bằng hồ sơ `work/eval_calibration.json`."""
    cal = load_calibration(work_dir)
    if not isinstance(cal, dict) or not cal.get("enabled", False):
        return {
            "available": False,
            "stage": stage,
            "pass_prob": None,
            "overall_risk": None,
            "risk_level": "unknown",
            "rouge_fail_prob": None,
            "geval_fail_prob": None,
            "bart_fail_prob": None,
            "rouge_high_risk": False,
            "geval_high_risk": False,
            "bart_high_risk": False,
            "top_reasons": [],
        }

    # Tránh đệ quy gọi lại run_checks khi được gọi từ bên trong `run_checks`
    need_local = local_error_codes is None and local_warning_codes is None
    feats = extract_sample_features(
        units_data,
        style,
        extract,
        abstract,
        cfg,
        run_local_checks=need_local,
    )
    if not need_local:
        ec = list(local_error_codes or ())
        wc = list(local_warning_codes or ())
        feats["local_error_codes"] = ec
        feats["local_warning_codes"] = wc
        feats["local_error_count"] = len(ec)
        feats["local_warning_count"] = len(wc)

    eff_budget: dict | None = None
    tw_live = int(feats.get("total_words") or (units_data.get("budget") or {}).get("total_words") or 0)
    if tw_live > 0:
        from ..units.core import compute_budget

        eff_budget = compute_budget(
            tw_live,
            cfg,
            style=str(style or "").strip() or None,
            has_query=bool(str(units_data.get("query") or "").strip()),
            n_docs=len(units_data.get("docs") or ()),
            work_dir=work_dir,
        )
    elif isinstance(units_data.get("budget"), dict):
        eff_budget = units_data.get("budget")

    return predict_pass_risk(feats, cal, stage=stage, budget=eff_budget)
