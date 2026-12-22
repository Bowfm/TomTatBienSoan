"""Bộ dự báo rủi ro trượt đa tiêu chí giải thích được (0 API, 100% Python chuẩn).

Huấn luyện 3 bộ phân loại độc lập cho `ROUGE-2`, `G-Eval` và `BARTScore` bằng hồi quy Logistic
chuẩn hóa L2 (Newton-Raphson / IRLS) với kiểm định chéo 5-fold phân tầng (Stratified 5-Fold CV).
Tự động hiệu chỉnh ngưỡng báo động theo giới hạn tỷ lệ báo nhầm (FPR <= 5% cho rủi ro cao,
FPR <= 15% cho cảnh báo trung bình) và giải thích rõ từng nguyên nhân bằng tiếng Việt.
"""
from __future__ import annotations

import math
from typing import Any

from .corpus import EVAL_STATUS_FAIL, EVAL_STATUS_PASS, _univariate_auc
from .features import length_bucket


MIN_FAIL_SAMPLES_FOR_MODEL = 20
MIN_CV_AUC_FOR_ACTIVE = 0.72
DEFAULT_L2_REG = 10.0

ROUGE_MODEL_FEATURES: tuple[str, ...] = (
    "log_total_words",
    "log_extract_words",
    "excess_ext_words",
    "compress",
    "r2_est_current",
    "r2_submodular",
    "r2_global",
    "r2_vs_ai_extract",
    "r2_vs_ai_precision",
    "r2_vs_ai_recall",
    "has_sane_ai_extract",
    "lead3_selected_ratio",
    "matched_unit_ratio",
    "suspicious_flagged",
    "style_bao_chi",
    "style_sinh_hoat",
    "style_khoa_hoc",
    "style_chinh_luan",
)

GEVAL_MODEL_FEATURES: tuple[str, ...] = (
    "critical_added_log",
    "critical_excessive",
    "critical_title_hits",
    "third_person_log",
    "quote_pairs_log",
    "novel_word_ratio",
    "novel_bigram_ratio",
    "uni_ext_cov",
    "bi_ext_cov",
    "avg_sent_words",
    "bart_est_current",
    "ratio_bt",
    "log_extract_words",
    "missing_nums_count",
    "has_title_line",
    "local_warning_count",
    "style_chinh_luan",
    "style_bao_chi",
    "style_sinh_hoat",
    "style_khoa_hoc",
)

BART_MODEL_FEATURES: tuple[str, ...] = (
    "bart_est_current",
    "uni_src_cov",
    "bi_src_cov",
    "bi_ext_cov",
    "novel_word_ratio",
    "novel_bigram_ratio",
    "missing_nums_count",
    "critical_added_log",
    "ratio_bt",
)


def build_model_feature_vector(features: dict[str, Any]) -> dict[str, float | None]:
    """Chuyển đổi dict đặc trưng thô (`extract_sample_features`) sang tập biến số tổng quát hóa (phi chủ đề)."""
    f = features or {}
    style = str(f.get("style") or "").strip().lower()
    tw = max(0.0, float(f.get("total_words") or 0.0))
    ew = max(0.0, float(f.get("extract_words") or 0.0))
    crit = max(0.0, float(f.get("critical_added") or 0.0))
    crit_title = max(0.0, float(f.get("critical_title_hits") or 0.0))
    tp = max(0.0, float(f.get("third_person_markers") or 0.0))
    qp = max(0.0, float(f.get("quote_pair_count") or 0.0))
    warn_codes = f.get("local_warning_codes") or ()
    susp_flag = 1.0 if ("suspicious_file" in warn_codes) else 0.0

    def _opt(key: str) -> float | None:
        v = f.get(key)
        return float(v) if isinstance(v, (int, float)) else None

    return {
        "log_total_words": math.log1p(tw),
        "log_extract_words": math.log1p(ew),
        "excess_ext_words": max(0.0, ew - 420.0) / 300.0,
        "compress": _opt("compress") if _opt("compress") is not None else 0.0,
        "r2_est_current": _opt("r2_est_current") if _opt("r2_est_current") is not None else 0.0,
        "r2_submodular": _opt("r2_submodular") if _opt("r2_submodular") is not None else 0.0,
        "r2_global": _opt("r2_global") if _opt("r2_global") is not None else 0.0,
        "r2_vs_ai_extract": _opt("r2_vs_ai_extract"),
        "r2_vs_ai_precision": _opt("r2_vs_ai_precision"),
        "r2_vs_ai_recall": _opt("r2_vs_ai_recall"),
        "has_sane_ai_extract": 1.0 if f.get("has_sane_ai_extract") else 0.0,
        "lead3_selected_ratio": _opt("lead3_selected_ratio") if _opt("lead3_selected_ratio") is not None else 0.0,
        "matched_unit_ratio": _opt("matched_unit_ratio") if _opt("matched_unit_ratio") is not None else 0.0,
        "suspicious_flagged": susp_flag,
        "critical_added_log": math.log1p(crit),
        "critical_excessive": 1.0 if (crit >= 3.0 or crit_title > 0.0) else 0.0,
        "critical_title_hits": crit_title,
        "third_person_log": math.log1p(tp),
        "quote_pairs_log": math.log1p(qp),
        "novel_word_ratio": _opt("novel_word_ratio") if _opt("novel_word_ratio") is not None else 0.0,
        "novel_bigram_ratio": _opt("novel_bigram_ratio") if _opt("novel_bigram_ratio") is not None else 0.0,
        "uni_src_cov": _opt("uni_src_cov") if _opt("uni_src_cov") is not None else 1.0,
        "uni_ext_cov": _opt("uni_ext_cov") if _opt("uni_ext_cov") is not None else 1.0,
        "bi_src_cov": _opt("bi_src_cov") if _opt("bi_src_cov") is not None else 0.7,
        "bi_ext_cov": _opt("bi_ext_cov") if _opt("bi_ext_cov") is not None else 0.65,
        "avg_sent_words": _opt("avg_sent_words") if _opt("avg_sent_words") is not None else 30.0,
        "bart_est_current": _opt("bart_est_current") if _opt("bart_est_current") is not None else -1.1,
        "ratio_bt": _opt("ratio_bt") if _opt("ratio_bt") is not None else 0.58,
        "missing_nums_count": max(0.0, float(f.get("missing_nums_count") or 0.0)),
        "has_title_line": 1.0 if f.get("has_title_line") else 0.0,
        "local_warning_count": max(0.0, float(f.get("local_warning_count") or 0.0)),
        "style_bao_chi": 1.0 if style == "báo chí - công luận" else 0.0,
        "style_sinh_hoat": 1.0 if style == "sinh hoạt hằng ngày" else 0.0,
        "style_khoa_hoc": 1.0 if style == "khoa học" else 0.0,
        "style_chinh_luan": 1.0 if style == "chính luận" else 0.0,
    }


def _sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0 - 1e-15
    if z <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-z))


def _solve_linear_system(a_mat: list[list[float]], b_vec: list[float]) -> list[float] | None:
    """Giải hệ tuyến tính `A x = b` bằng khử Gauss có chọn trụ phần tử lớn nhất (thuần Python)."""
    n = len(b_vec)
    m = [list(a_mat[i]) + [b_vec[i]] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        if piv != col:
            m[col], m[piv] = m[piv], m[col]
        diag = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= diag
        for r in range(n):
            if r == col:
                continue
            factor = m[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                m[r][j] -= factor * m[col][j]
    return [m[i][n] for i in range(n)]


def _fit_scaler(rows: list[dict[str, float | None]], feature_names: tuple[str, ...]) -> tuple[list[float], list[float]]:
    """Tính `(mean, std)` trên tập huấn luyện (bỏ qua giá trị `None`)."""
    means: list[float] = []
    stds: list[float] = []
    for fk in feature_names:
        vals = [float(r[fk]) for r in rows if r.get(fk) is not None]
        if not vals:
            means.append(0.0)
            stds.append(1.0)
            continue
        mu = sum(vals) / len(vals)
        var = sum((v - mu) ** 2 for v in vals) / len(vals)
        sd = math.sqrt(var)
        means.append(mu)
        stds.append(sd if sd > 1e-6 else 1.0)
    return means, stds


def _transform_row(
    row: dict[str, float | None],
    feature_names: tuple[str, ...],
    means: list[float],
    stds: list[float],
) -> list[float]:
    """Chuẩn hóa 1 mẫu về Z-score (kẹp [-6, 6] để chống outlier cực đoan; giá trị thiếu -> 0.0)."""
    out: list[float] = []
    for fk, mu, sd in zip(feature_names, means, stds):
        v = row.get(fk)
        if v is None:
            out.append(0.0)
        else:
            z = (float(v) - mu) / sd
            out.append(max(-6.0, min(6.0, z)))
    return out


def _fit_l2_logistic(
    x_mat: list[list[float]],
    y_vec: list[int],
    *,
    l2_reg: float = DEFAULT_L2_REG,
    max_iter: int = 30,
) -> tuple[float, list[float]]:
    """Huấn luyện Logistic Regression L2 thuần Python (Newton-Raphson / IRLS + backtracking line search)."""
    n = len(x_mat)
    if n == 0:
        return 0.0, []
    d = len(x_mat[0])
    p = d + 1  # phần tử 0 là intercept (không phạt L2)

    # Khởi tạo intercept bằng log-odds thực nghiệm để hội tụ nhanh
    pos = sum(y_vec)
    prior = max(0.01, min(0.99, pos / n))
    theta = [math.log(prior / (1.0 - prior))] + [0.0] * d

    def _loss(th: list[float]) -> float:
        total = 0.0
        for xi, yi in zip(x_mat, y_vec):
            z = th[0] + sum(th[j + 1] * xi[j] for j in range(d))
            if z >= 0:
                total += z + math.log1p(math.exp(-z)) - yi * z
            else:
                total += math.log1p(math.exp(z)) - yi * z
        reg = 0.5 * l2_reg * sum(th[j] * th[j] for j in range(1, p))
        return total + reg

    cur_loss = _loss(theta)

    for _ in range(max_iter):
        grad = [0.0] * p
        hess = [[0.0] * p for _ in range(p)]

        for xi, yi in zip(x_mat, y_vec):
            z = theta[0] + sum(theta[j + 1] * xi[j] for j in range(d))
            pr = _sigmoid(z)
            err = pr - yi
            w = max(1e-6, pr * (1.0 - pr))
            xv = [1.0] + xi
            for a in range(p):
                grad[a] += err * xv[a]
                w_xa = w * xv[a]
                row_h = hess[a]
                for b in range(a, p):
                    row_h[b] += w_xa * xv[b]

        for a in range(p):
            for b in range(a):
                hess[a][b] = hess[b][a]
            if a == 0:
                hess[a][a] += 1e-6
            else:
                grad[a] += l2_reg * theta[a]
                hess[a][a] += l2_reg

        step = _solve_linear_system(hess, [-g for g in grad])
        if step is None:
            break

        # Backtracking line search bảo đảm hàm mất mát luôn giảm đơn điệu
        alpha = 1.0
        improved = False
        for _ in range(12):
            cand = [theta[j] + alpha * step[j] for j in range(p)]
            cand_loss = _loss(cand)
            if cand_loss <= cur_loss + 1e-9:
                theta = cand
                if abs(cur_loss - cand_loss) < 1e-7:
                    return theta[0], theta[1:]
                cur_loss = cand_loss
                improved = True
                break
            alpha *= 0.5
        if not improved:
            break

    return theta[0], theta[1:]


def _average_precision(probs: list[float], labels: list[int]) -> float:
    """Tính PR-AUC (Average Precision) cho lớp dương (`label == 1`)."""
    n_pos = sum(labels)
    if n_pos == 0:
        return 0.0
    order = sorted(range(len(probs)), key=lambda i: -probs[i])
    tp = 0
    ap_sum = 0.0
    for rank, idx in enumerate(order, start=1):
        if labels[idx] == 1:
            tp += 1
            ap_sum += tp / rank
    return round(ap_sum / n_pos, 4)


def _calibrate_threshold_for_fpr(
    probs: list[float],
    labels: list[int],
    max_fpr: float,
) -> dict[str, float]:
    """Chọn ngưỡng xác suất thấp nhất đạt `FPR <= max_fpr` trên tập out-of-fold."""
    neg_probs = sorted(p for p, y in zip(probs, labels) if y == 0)
    pos_probs = [p for p, y in zip(probs, labels) if y == 1]
    n_neg = len(neg_probs)
    n_pos = len(pos_probs)
    if n_neg == 0 or n_pos == 0:
        return {"threshold": 0.5, "recall": 0.0, "precision": 0.0, "fpr": 0.0}

    # Số mẫu âm tối đa được phép báo nhầm
    max_fp = int(math.floor(n_neg * max_fpr))
    if max_fp <= 0:
        thr = min(0.99, neg_probs[-1] + 1e-4)
    elif max_fp >= n_neg:
        thr = 0.01
    else:
        # Lấy giữa phần tử âm thứ (n_neg - max_fp - 1) và (n_neg - max_fp)
        hi_neg = neg_probs[n_neg - max_fp - 1]
        lo_fp = neg_probs[n_neg - max_fp]
        thr = (hi_neg + lo_fp) / 2.0
        if thr <= hi_neg:
            thr = hi_neg + 1e-4
    thr = round(max(0.05, min(0.95, thr)), 4)

    tp = sum(1 for p in pos_probs if p >= thr)
    fp = sum(1 for p in neg_probs if p >= thr)
    recall = round(tp / n_pos, 4) if n_pos else 0.0
    precision = round(tp / (tp + fp), 4) if (tp + fp) else 0.0
    fpr = round(fp / n_neg, 4) if n_neg else 0.0
    return {"threshold": thr, "recall": recall, "precision": precision, "fpr": fpr}


def _stratified_folds(labels: list[int], stems: list[str], k: int = 5) -> list[int]:
    """Chia `k` fold phân tầng tất định (deterministic theo thứ tự stem để tái lập 100%)."""
    pos_idx = sorted((i for i, y in enumerate(labels) if y == 1), key=lambda i: stems[i])
    neg_idx = sorted((i for i, y in enumerate(labels) if y == 0), key=lambda i: stems[i])
    folds = [0] * len(labels)
    for rank, idx in enumerate(pos_idx):
        folds[idx] = rank % k
    for rank, idx in enumerate(neg_idx):
        folds[idx] = rank % k
    return folds


def train_single_risk_classifier(
    samples: list[dict],
    *,
    metric_name: str,
    feature_names: tuple[str, ...],
    l2_reg: float = DEFAULT_L2_REG,
    n_folds: int = 5,
) -> dict:
    """Huấn luyện & kiểm định chéo 5-fold cho 1 tiêu chí (`rouge` | `geval` | `bartscore`)."""
    feat_rows: list[dict[str, float | None]] = []
    labels: list[int] = []
    stems: list[str] = []

    for s in samples:
        if s.get("eval_status") not in (EVAL_STATUS_PASS, EVAL_STATUS_FAIL):
            continue
        fms = set(s.get("failed_metrics") or ())
        y = 1 if (s.get("eval_status") == EVAL_STATUS_FAIL and metric_name in fms) else 0
        feat_rows.append(build_model_feature_vector(s.get("features") or {}))
        labels.append(y)
        stems.append(str(s.get("stem") or ""))

    n_total = len(labels)
    n_fail = sum(labels)
    n_ok = n_total - n_fail

    if n_fail < MIN_FAIL_SAMPLES_FOR_MODEL or n_ok < 20:
        return {
            "metric": metric_name,
            "mode": "heuristic_fallback",
            "active": False,
            "reason": f"Chưa đủ mẫu lỗi để huấn luyện ({n_fail} < {MIN_FAIL_SAMPLES_FOR_MODEL}).",
            "n_total": n_total,
            "n_fail": n_fail,
            "n_ok": n_ok,
            "feature_names": list(feature_names),
            "high_risk_threshold": 0.55,
            "warn_threshold": 0.30,
        }

    # 1. Đánh giá Out-Of-Fold bằng 5-fold Stratified CV (tuyệt đối không rò rỉ dữ liệu)
    k_eff = min(n_folds, n_fail, n_ok)
    folds = _stratified_folds(labels, stems, k=k_eff)
    oof_probs = [0.0] * n_total
    for fold_id in range(k_eff):
        tr_rows = [feat_rows[i] for i in range(n_total) if folds[i] != fold_id]
        tr_y = [labels[i] for i in range(n_total) if folds[i] != fold_id]
        means_f, stds_f = _fit_scaler(tr_rows, feature_names)
        x_tr = [_transform_row(r, feature_names, means_f, stds_f) for r in tr_rows]
        b_f, w_f = _fit_l2_logistic(x_tr, tr_y, l2_reg=l2_reg)
        for i in range(n_total):
            if folds[i] == fold_id:
                z_vec = _transform_row(feat_rows[i], feature_names, means_f, stds_f)
                score = b_f + sum(wi * zi for wi, zi in zip(w_f, z_vec))
                oof_probs[i] = _sigmoid(score)

    pos_oof = [p for p, y in zip(oof_probs, labels) if y == 1]
    neg_oof = [p for p, y in zip(oof_probs, labels) if y == 0]
    cv_auc = _univariate_auc(pos_oof, neg_oof) or 0.5
    cv_ap = _average_precision(oof_probs, labels)
    cv_brier = round(sum((p - y) ** 2 for p, y in zip(oof_probs, labels)) / n_total, 4)

    op_high = _calibrate_threshold_for_fpr(oof_probs, labels, max_fpr=0.05)
    op_warn = _calibrate_threshold_for_fpr(oof_probs, labels, max_fpr=0.15)
    if op_warn["threshold"] >= op_high["threshold"]:
        op_warn["threshold"] = round(max(0.08, op_high["threshold"] * 0.65), 4)

    # 2. Huấn luyện mô hình cuối trên toàn bộ tập mẫu
    means, stds = _fit_scaler(feat_rows, feature_names)
    x_all = [_transform_row(r, feature_names, means, stds) for r in feat_rows]
    intercept, weights = _fit_l2_logistic(x_all, labels, l2_reg=l2_reg)

    active = bool(cv_auc >= MIN_CV_AUC_FOR_ACTIVE)
    top_weights = sorted(
        [
            {"feature": fk, "weight": round(w, 4), "mean": round(mu, 4), "std": round(sd, 4)}
            for fk, w, mu, sd in zip(feature_names, weights, means, stds)
        ],
        key=lambda item: -abs(item["weight"]),
    )

    return {
        "metric": metric_name,
        "mode": "l2_logistic",
        "active": active,
        "reason": "" if active else f"CV AUC ({cv_auc:.3f}) thấp hơn ngưỡng tin cậy {MIN_CV_AUC_FOR_ACTIVE:.2f}.",
        "n_total": n_total,
        "n_fail": n_fail,
        "n_ok": n_ok,
        "n_folds": k_eff,
        "l2_reg": l2_reg,
        "cv_auc": cv_auc,
        "cv_ap": cv_ap,
        "cv_brier": cv_brier,
        "high_risk_threshold": op_high["threshold"],
        "high_risk_metrics": op_high,
        "warn_threshold": op_warn["threshold"],
        "warn_metrics": op_warn,
        "feature_names": list(feature_names),
        "intercept": round(intercept, 6),
        "weights": [round(w, 6) for w in weights],
        "means": [round(m, 6) for m in means],
        "stds": [round(s, 6) for s in stds],
        "top_weights": top_weights[:10],
    }


def train_all_risk_models(samples: list[dict], *, l2_reg: float = DEFAULT_L2_REG) -> dict:
    """Huấn luyện trọn bộ 3 mô hình rủi ro (`rouge`, `geval`, `bartscore`) kèm thống kê tổng hợp OOF."""
    rouge_m = train_single_risk_classifier(
        samples,
        metric_name="rouge",
        feature_names=ROUGE_MODEL_FEATURES,
        l2_reg=l2_reg,
    )
    geval_m = train_single_risk_classifier(
        samples,
        metric_name="geval",
        feature_names=GEVAL_MODEL_FEATURES,
        l2_reg=l2_reg,
    )
    bart_m = train_single_risk_classifier(
        samples,
        metric_name="bartscore",
        feature_names=BART_MODEL_FEATURES,
        l2_reg=l2_reg,
    )
    return {
        "rouge": rouge_m,
        "geval": geval_m,
        "bartscore": bart_m,
    }


def _heuristic_bart_fail_prob(features: dict[str, Any]) -> float:
    """Xác suất dự phòng cho BARTScore khi chưa đủ >= 20 mẫu lỗi thực tế để huấn luyện Logistic."""
    bart_est = float(features.get("bart_est_current") if features.get("bart_est_current") is not None else -1.1)
    novel_bi = float(features.get("novel_bigram_ratio") or 0.0)
    crit = float(features.get("critical_added") or 0.0)
    miss_n = float(features.get("missing_nums_count") or 0.0)
    # Điểm bart_est <= -2.56 -> z >= 0.8 (rủi ro cao); bart_est ~ -1.0 -> rủi ro < 1%
    z = (-2.45 - bart_est) * 3.0 + max(0.0, novel_bi - 0.55) * 4.5 + max(0.0, crit - 4.0) * 0.25 + miss_n * 0.35 - 1.2
    return round(_sigmoid(z), 4)


def _predict_single_model(model: dict | None, vec: dict[str, float | None], raw_features: dict[str, Any]) -> tuple[float, list[tuple[float, str]]]:
    """Trả về `(prob, [(contribution, feature_name), ...])` cho 1 mô hình."""
    if not isinstance(model, dict) or not model.get("active"):
        if isinstance(model, dict) and model.get("metric") == "bartscore":
            return _heuristic_bart_fail_prob(raw_features), []
        return 0.0, []

    f_names = model.get("feature_names") or []
    means = model.get("means") or []
    stds = model.get("stds") or []
    weights = model.get("weights") or []
    intercept = float(model.get("intercept") or 0.0)
    if not (len(f_names) == len(means) == len(stds) == len(weights) and f_names):
        return 0.0, []

    z_score = intercept
    contribs: list[tuple[float, str]] = []
    for fk, mu, sd, w in zip(f_names, means, stds, weights):
        v = vec.get(fk)
        z_i = 0.0 if v is None else max(-6.0, min(6.0, (float(v) - float(mu)) / (float(sd) if float(sd) > 1e-6 else 1.0)))
        c = float(w) * z_i
        z_score += c
        if c > 0.15:
            contribs.append((c, fk))
    contribs.sort(key=lambda x: -x[0])
    return round(_sigmoid(z_score), 4), contribs


def _resolve_effective_extract_band(
    total_words: int,
    seg_ref: dict[str, Any] | None,
    budget: dict[str, Any] | None,
) -> tuple[int, int, int]:
    """Tính dải `(extract_min, target_low, target_high)` hợp lệ cho chính bài viết hiện tại.

    Bất biến toán học (BUG-155):
    - Luôn bảo toàn `extract_min <= target_low <= target_high` với `extract_min = ceil(total_words * 0.10)`.
    - Khi caller truyền `budget` (đã tính từ `compute_budget`), dùng trực tiếp dải này để đồng bộ 100% với prompt.
    - Khi không có `budget`, tự suy từ `total_words` và hệ số `low_scale`/`high_scale` của `seg_ref`
      (không bao giờ lấy trần thô của mốc đại diện bucket `4.500` từ hay hard-code `280–420` từ cho bài `>= 4.200` từ).
    """
    tw = max(0, int(total_words or 0))
    if isinstance(budget, dict) and int(budget.get("extract_min") or 0) > 0:
        ext_min = int(budget["extract_min"])
        ext_max = int(budget.get("extract_max") or max(ext_min, tw // 2))
        t_low = int(budget.get("extract_target_low") or ext_min)
        t_high = int(budget.get("extract_target_high") or max(t_low, ext_min))
        t_high = max(ext_min, min(ext_max, t_high))
        t_low = max(ext_min, min(t_high, t_low))
        return ext_min, t_low, t_high

    if tw <= 0:
        return 0, 280, 420

    ext_min = math.ceil(tw * 0.10)
    ext_max = max(ext_min, math.floor(tw * 0.50))
    if tw >= 1200:
        safe_floor = max(ext_min, math.ceil(tw * 0.12))
        raw_low = round(tw * 0.16)
        raw_mid = round(tw * 0.26)
        raw_high = round(tw * 0.45)

        high_floor = min(ext_max, safe_floor + max(15, round(tw * 0.03)))
        base_high = min(ext_max, raw_high, max(high_floor, 420))
        mid_floor = min(base_high, safe_floor + max(8, round(tw * 0.015)))
        base_mid = min(base_high, raw_mid, max(mid_floor, 360))
        base_low = min(base_mid, raw_low, max(safe_floor, round(base_mid * 0.80)))

        low_sc = float((seg_ref or {}).get("low_scale", 1.0))
        high_sc = float((seg_ref or {}).get("high_scale", 1.0))
        low_sc = max(0.84, min(1.06, low_sc))
        high_sc = max(0.84, min(1.06, high_sc))

        t_high = max(safe_floor, min(ext_max, round(base_high * high_sc)))
        t_low = max(safe_floor, min(t_high, round(base_low * low_sc)))
        return ext_min, t_low, t_high

    if isinstance(seg_ref, dict) and seg_ref.get("target_low") and seg_ref.get("target_high"):
        t_high = max(ext_min, min(ext_max, int(seg_ref["target_high"])))
        t_low = max(ext_min, min(t_high, int(seg_ref["target_low"])))
        return ext_min, t_low, t_high

    t_high = max(ext_min, min(ext_max, round(tw * 0.45)))
    t_low = max(ext_min, min(t_high, round(tw * 0.16)))
    return ext_min, t_low, t_high


def _extract_upper_half_threshold(t_low: int, t_high: int) -> int:
    """Ngưỡng đánh dấu bản trích chọn đang nằm ở nửa trên của vùng mục tiêu trên bài dài."""
    span = max(0, t_high - t_low)
    return max(420, t_low + max(25, round(span * 0.45)))


def _explain_contribution(
    metric: str,
    feat_key: str,
    raw_f: dict[str, Any],
    seg_ref: dict[str, Any] | None,
    budget: dict[str, Any] | None = None,
) -> str | None:
    """Chuyển đổi đóng góp đặc trưng thành lời giải thích tiếng Việt cụ thể, gắn số liệu thực tế."""
    style = str(raw_f.get("style") or "")
    lb = str(raw_f.get("length_bucket") or length_bucket(int(raw_f.get("total_words") or 0)))

    if metric == "rouge":
        ew = int(raw_f.get("extract_words") or 0)
        tw = int(raw_f.get("total_words") or 0)
        comp = float(raw_f.get("compress") or 0.0)
        ext_min, t_low, t_high = _resolve_effective_extract_band(tw, seg_ref, budget)
        upper_half_thr = _extract_upper_half_threshold(t_low, t_high)

        if feat_key in ("log_extract_words", "excess_ext_words"):
            if ew > t_high and ew >= 420:
                floor_note = f"; sàn cứng 10% = {ext_min} từ" if ext_min > 0 else ""
                return (
                    f"Bản trích chọn dài {ew} từ ({comp:.1%}), vượt vùng mục tiêu bài này "
                    f"({t_low}–{t_high} từ{floor_note}), dễ loãng Precision của ROUGE-2."
                )
            if ew >= upper_half_thr:
                floor_note = f"; sàn cứng 10% = {ext_min} từ" if ext_min > 0 else ""
                return (
                    f"Bản trích chọn {ew} từ ({comp:.1%}) đang ở nửa trên vùng mục tiêu bài này "
                    f"({t_low}–{t_high} từ{floor_note}); nên cô đọng về gần {t_low} từ bằng `excerpts` để tối ưu ROUGE-2."
                )
            if tw >= 3500 and ew >= 420:
                return (
                    f"Văn bản gốc rất dài ({tw} từ; sàn cứng 10% = {ext_min} từ) khiến mức rủi ro ROUGE nền cao hơn bài ngắn "
                    f"dù bản trích chọn ({ew} từ = {comp:.1%}) đã khá cô đọng trong khung {t_low}–{t_high} từ."
                )
            return None
        if feat_key == "log_total_words" and tw >= 1500 and ew >= 420:
            if ew > t_high:
                return (
                    f"Văn bản gốc dài ({tw} từ; sàn cứng 10% = {ext_min} từ) nhưng trích chọn {ew} từ ({comp:.1%}) "
                    f"vượt khung mục tiêu ({t_low}–{t_high} từ); nên lọc gọn hơn bằng `excerpts`."
                )
            if ew >= upper_half_thr:
                return (
                    f"Văn bản gốc dài ({tw} từ; sàn cứng 10% = {ext_min} từ): trích chọn {ew} từ ({comp:.1%}) "
                    f"đang ở nửa trên khung mục tiêu ({t_low}–{t_high} từ), nên rút gọn về gần {t_low} từ nếu vẫn đủ ý cốt lõi."
                )
            return (
                f"Văn bản gốc rất dài ({tw} từ; sàn cứng 10% = {ext_min} từ) nên mức rủi ro ROUGE nền cao hơn bài ngắn "
                f"dù bản trích chọn ({ew} từ = {comp:.1%}) đã khá cô đọng."
            )
        if feat_key == "compress" and comp >= 0.35:
            return f"Tỷ lệ nén khá cao ({comp:.1%}), vượt vùng tối ưu ROUGE-2 (16%–32%)."
        if feat_key in ("r2_est_current", "r2_submodular", "r2_global", "r2_vs_ai_extract"):
            r2_v = raw_f.get("r2_est_current")
            if isinstance(r2_v, (int, float)) and r2_v < 50.0:
                return f"Độ trùng cụm từ trọng tâm (ROUGE-2 ước lượng = {r2_v:.1f}%) thấp hơn mặt bằng nhóm Đạt (~55%)."
            return None
        if feat_key == "suspicious_flagged" and "suspicious_file" in (raw_f.get("local_warning_codes") or ()):
            return "Văn bản có dấu hiệu nhiễu/vụn cấu trúc (`suspicious_file`), lịch sử nhóm này trượt ROUGE cao gấp 10 lần."
        if feat_key == "has_sane_ai_extract" and not raw_f.get("has_sane_ai_extract"):
            return "File không có gợi ý trích chọn tham chiếu chuẩn; cần ưu tiên câu mở đầu và luận điểm cốt lõi."
        return None

    if metric == "geval":
        crit = int(raw_f.get("critical_added") or 0)
        crit_t = int(raw_f.get("critical_title_hits") or 0)
        nwr = float(raw_f.get("novel_word_ratio") or 0.0)
        bi_cov = float(raw_f.get("bi_src_cov") or 0.0)
        avg_sw = float(raw_f.get("avg_sent_words") or 0.0)
        qp = int(raw_f.get("quote_pair_count") or 0)
        tp = int(raw_f.get("third_person_markers") or 0)
        if feat_key in ("critical_added_log", "critical_excessive", "critical_title_hits") and (crit >= 3 or crit_t > 0):
            extra_t = " và có từ phê phán ở tiêu đề" if crit_t > 0 else ""
            return f"Nhồi {crit} cụm phê phán ngoài bản gốc{extra_t} (nhóm này trượt G-Eval ~49%; nên tiết chế còn 1–2 khung)."
        if feat_key == "novel_word_ratio" and nwr >= 0.045:
            return f"Tỷ lệ từ mới ngoài bản gốc cao ({nwr:.1%} vs trung vị bài Đạt 2,0%), dễ bị G-Eval trừ điểm Nhất quán."
        if feat_key in ("novel_bigram_ratio", "bi_ext_cov", "uni_ext_cov") and bi_cov < 0.63:
            return f"Độ bám cụm từ gốc hơi thấp (bigram gốc = {bi_cov:.2f} vs bài Đạt ~0,70); nên giữ sát thuật ngữ gốc hơn."
        if feat_key == "avg_sent_words" and avg_sw >= 40.0:
            return f"Câu biên soạn quá dài (trung bình {avg_sw:.1f} từ/câu vs bài Đạt ~33 từ/câu), nên tách câu gọn mạch lạc hơn."
        if feat_key == "quote_pairs_log" and qp >= 4:
            return f"Dùng quá nhiều cặp ngoặc kép ({qp} cặp trong bản biên soạn ngắn), dễ làm vụn mạch văn."
        if feat_key == "third_person_log" and tp >= 5:
            return f"Lặp dày cụm dẫn ngôi thứ ba ({tp} lần), nên gom chủ thể dẫn tự nhiên hơn."
        if feat_key == "bart_est_current":
            be = float(raw_f.get("bart_est_current") or -1.0)
            if be < -1.25:
                return f"BARTScore ước lượng thấp ({be:.2f} vs bài Đạt ~-1,00), từ ngữ hơi xa văn bản gốc."
        if feat_key == "style_chinh_luan" and style == "chính luận":
            return "Phong cách `chính luận` có tỷ lệ trượt G-Eval cao nhất (34%); cần rà kỹ tính nhất quán và giọng văn."
        return None

    if metric == "bartscore":
        be = float(raw_f.get("bart_est_current") or -1.0)
        if be < -2.1:
            return f"BARTScore ước lượng thấp ({be:.2f}, gần ngưỡng -2,56); cần bám sát từ ngữ và số liệu gốc."
        return None

    return None


_ROUGE_LEN_REASON_KEYS = frozenset({"log_extract_words", "excess_ext_words", "log_total_words"})


def predict_pass_risk(
    features: dict[str, Any],
    calibration: dict[str, Any] | None,
    *,
    stage: str = "full",
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dự báo xác suất đạt & rủi ro từng tiêu chí (`stage`: `'extract'` | `'full'`)."""
    norm_stage = "extract" if stage in ("extract", "extract_only") else stage
    if not isinstance(calibration, dict) or not calibration.get("risk_models"):
        return {
            "available": False,
            "stage": norm_stage,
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

    models = calibration.get("risk_models") or {}
    vec = build_model_feature_vector(features)
    style = str(features.get("style") or "")
    lb = str(features.get("length_bucket") or length_bucket(int(features.get("total_words") or 0)))
    segs = (calibration.get("budget_profile") or {}).get("segments") or {}
    seg_ref = (segs.get(f"{style}|{lb}") if style else None) or segs.get(f"*|{lb}")

    r_model = models.get("rouge") or {}
    p_rouge, r_contribs = _predict_single_model(r_model, vec, features)
    r_high_thr = float(r_model.get("high_risk_threshold") or 0.55)
    r_warn_thr = float(r_model.get("warn_threshold") or 0.30)
    r_high = bool(r_model.get("active") and p_rouge >= r_high_thr)
    r_warn = bool(r_model.get("active") and p_rouge >= r_warn_thr)

    if norm_stage == "extract":
        pass_prob = round(max(0.0, min(1.0, 1.0 - p_rouge)), 4)
        level = "high" if r_high else ("medium" if r_warn else "low")
        reasons: list[str] = []
        seen_rouge_len = False
        for _, fk in r_contribs:
            if fk in _ROUGE_LEN_REASON_KEYS and seen_rouge_len:
                continue
            msg = _explain_contribution("rouge", fk, features, seg_ref, budget=budget)
            if msg and msg not in reasons:
                reasons.append(msg)
                if fk in _ROUGE_LEN_REASON_KEYS:
                    seen_rouge_len = True
            if len(reasons) >= 3:
                break
        return {
            "available": bool(r_model.get("active")),
            "stage": "extract",
            "pass_prob": pass_prob,
            "overall_risk": round(1.0 - pass_prob, 4),
            "risk_level": level,
            "rouge_fail_prob": p_rouge,
            "geval_fail_prob": None,
            "bart_fail_prob": None,
            "rouge_high_risk": r_high,
            "geval_high_risk": False,
            "bart_high_risk": False,
            "top_reasons": reasons,
            "calibrated_at": calibration.get("updated_at"),
        }

    g_model = models.get("geval") or {}
    b_model = models.get("bartscore") or {}
    p_geval, g_contribs = _predict_single_model(g_model, vec, features)
    p_bart, b_contribs = _predict_single_model(b_model, vec, features)

    g_high_thr = float(g_model.get("high_risk_threshold") or 0.55)
    g_warn_thr = float(g_model.get("warn_threshold") or 0.25)
    b_high_thr = float(b_model.get("high_risk_threshold") or 0.55)
    b_warn_thr = float(b_model.get("warn_threshold") or 0.30)

    g_high = bool(g_model.get("active") and p_geval >= g_high_thr)
    g_warn = bool(g_model.get("active") and p_geval >= g_warn_thr)
    b_high = bool(p_bart >= b_high_thr)
    b_warn = bool(p_bart >= b_warn_thr)

    pass_prob = round(max(0.0, min(1.0, (1.0 - p_rouge) * (1.0 - p_geval) * (1.0 - p_bart))), 4)
    overall_risk = round(1.0 - pass_prob, 4)

    if r_high or g_high or b_high:
        level = "high"
    elif r_warn or g_warn or b_warn:
        level = "medium"
    else:
        level = "low"

    # Gom top lý do ưu tiên tiêu chí có xác suất trượt cao nhất (khử trùng nhóm độ dài trích chọn)
    ranked_drivers: list[tuple[float, str, str]] = []
    for c, fk in r_contribs[:6]:
        ranked_drivers.append((c * (0.6 + p_rouge), "rouge", fk))
    for c, fk in g_contribs[:5]:
        ranked_drivers.append((c * (0.6 + p_geval), "geval", fk))
    if p_bart >= b_warn_thr:
        ranked_drivers.append((1.0 + p_bart, "bartscore", "bart_est_current"))
    ranked_drivers.sort(key=lambda x: -x[0])

    reasons_full: list[str] = []
    seen_rouge_len_full = False
    for _, met, fk in ranked_drivers:
        if met == "rouge" and fk in _ROUGE_LEN_REASON_KEYS and seen_rouge_len_full:
            continue
        msg = _explain_contribution(met, fk, features, seg_ref, budget=budget)
        if msg and msg not in reasons_full:
            reasons_full.append(msg)
            if met == "rouge" and fk in _ROUGE_LEN_REASON_KEYS:
                seen_rouge_len_full = True
        if len(reasons_full) >= 3:
            break

    return {
        "available": bool(r_model.get("active") or g_model.get("active")),
        "stage": "full",
        "pass_prob": pass_prob,
        "overall_risk": overall_risk,
        "risk_level": level,
        "rouge_fail_prob": p_rouge,
        "geval_fail_prob": p_geval,
        "bart_fail_prob": p_bart,
        "rouge_high_risk": r_high,
        "geval_high_risk": g_high,
        "bart_high_risk": b_high,
        "top_reasons": reasons_full,
        "calibrated_at": calibration.get("updated_at"),
    }
