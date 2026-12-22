"""Orchestration: run_checks, retry_feedback, needs_retry, quality_key."""
from __future__ import annotations

from pathlib import Path

from .. import STYLES
from .suspicious import (
    SUSPICIOUS_DECISION_INVALID,
    SUSPICIOUS_DECISION_VALID,
    check_suspicious_document,
    normalize_suspicious_decision,
)
from ..textutil import nfc
from .abstract_checks import check_abstract
from .core import ERROR, WARNING, CheckResult
from .extract_checks import check_extract


def run_checks(
    data: dict,
    style: str | None,
    extract: str | None,
    abstract: str | None,
    cfg: dict,
    *,
    suspicious_decision: str | None = None,
    suspicious_note: str | None = None,
    work_dir: Path | None = None,
    exclude_stem: str = "",
    extract_selections=None,
    extract_excerpts=None,
) -> CheckResult:
    """Kiểm tra toàn bộ. style/extract/abstract có thể rỗng (kiểm tra từng phần).

    Nếu người duyệt đã xác nhận file nghi hủy là hợp lệ (`suspicious_decision == 'valid'`),
    vẫn giữ metadata `is_suspicious`/`suspicious_reasons` nhưng KHÔNG phát sinh cảnh báo
    `suspicious_file` (`[CẢNH BÁO HỦY BÀI]`) nữa.
    """
    res = CheckResult()
    style = nfc(style or "").strip()
    extract = nfc(extract or "")
    abstract = nfc(abstract or "")

    # Kiểm tra file bất thường có thể bị hủy (kèm tầng tự học nếu caller truyền tường minh `work_dir`)
    suspicious_reasons = check_suspicious_document(
        data, work_dir=work_dir, exclude_stem=exclude_stem
    )
    susp_dec = normalize_suspicious_decision(suspicious_decision)
    clean_note = nfc(str(suspicious_note or "")).strip()
    if suspicious_reasons:
        res.metrics["is_suspicious"] = True
        res.metrics["suspicious_reasons"] = suspicious_reasons
        res.metrics["suspicious_decision"] = susp_dec
        res.metrics["manual_discard"] = False
        if susp_dec != SUSPICIOUS_DECISION_VALID:
            for reason in suspicious_reasons:
                res.add(WARNING, "suspicious_file", f"[CẢNH BÁO HỦY BÀI] {reason}", "extract")
    elif susp_dec == SUSPICIOUS_DECISION_INVALID:
        res.metrics["is_suspicious"] = False
        res.metrics["suspicious_reasons"] = []
        res.metrics["suspicious_decision"] = SUSPICIOUS_DECISION_INVALID
        res.metrics["manual_discard"] = True
        note_msg = f"Người duyệt đã đánh dấu hủy bài thủ công (Lý do: {clean_note})." if clean_note else "Người duyệt đã đánh dấu hủy bài thủ công."
        res.add(WARNING, "suspicious_file", f"[CẢNH BÁO HỦY BÀI] {note_msg}", "extract")
    else:
        res.metrics["is_suspicious"] = False
        res.metrics["suspicious_reasons"] = []
        res.metrics["suspicious_decision"] = ""
        res.metrics["manual_discard"] = False

    if not style:
        res.add(ERROR, "label_missing", "Chưa có nhãn phong cách chức năng.", "label")
    elif style not in STYLES:
        res.add(ERROR, "label_invalid", f"Nhãn '{style}' không thuộc 5 giá trị hợp lệ.", "label")
    check_extract(
        data,
        extract,
        cfg,
        res,
        extract_selections=extract_selections,
        extract_excerpts=extract_excerpts,
    )
    check_abstract(data, style, extract, abstract, cfg, res)
    if work_dir is not None and extract.strip():
        try:
            from ..eval_opt.calibrator import load_calibration, predict_file_risk_live

            cal = load_calibration(work_dir)
            if isinstance(cal, dict) and cal.get("enabled", False):
                res.metrics["eval_risk"] = predict_file_risk_live(
                    data,
                    style,
                    extract,
                    abstract,
                    cfg,
                    work_dir=work_dir,
                    stage="full" if abstract.strip() else "extract",
                    local_error_codes=sorted({i.code for i in res.of(level=ERROR)}),
                    local_warning_codes=sorted({i.code for i in res.of(level=WARNING)}),
                )
        except Exception:  # noqa: BLE001
            pass
    return res


def retry_feedback(res: CheckResult, cfg: dict, target: str = "abstract") -> list[str]:
    """Danh sách vấn đề cụ thể gửi lại cho model ở lần thử sau."""
    codes = set(cfg["abstract"].get("retry_on_warnings", []))
    return [i.message for i in res.issues
            if i.target == target and (i.level == ERROR or (i.level == WARNING and i.code in codes))]


def needs_retry(res: CheckResult, cfg: dict, target: str = "abstract") -> bool:
    return bool(retry_feedback(res, cfg, target))


def quality_key(res: CheckResult, n_target: float | None = None) -> tuple:
    """Khóa sắp xếp để chọn bản tốt nhất (nhỏ hơn = tốt hơn)."""
    n_abs = res.metrics.get("abstract_words", 0)
    dist = abs(n_abs - n_target) if n_target else 0
    return (len(res.errors), len(res.warnings), dist)
