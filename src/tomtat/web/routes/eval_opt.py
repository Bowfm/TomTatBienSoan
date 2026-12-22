"""Blueprint: eval_opt — Kho dữ liệu đã chấm (.docx + Excel), phân tích, hiệu chỉnh, backtest và dự báo rủi ro Đạt."""
from __future__ import annotations

from pathlib import Path
import tempfile

from flask import Blueprint, jsonify, request

from ... import config as _cfg_mod
from ...eval_opt import (
    DEFAULT_L2_REG,
    build_corpus_analysis,
    get_eval_corpus_summary,
    import_graded_corpus,
    load_calibration,
    predict_file_risk_live,
    run_calibration,
    set_calibration_enabled,
)
from ...llm import LLMError, get_rpd_status
from ...services.archive_service import parse_stems_text
from ...services.client_service import make_client
from ...state import FileWorkspace
from ...textutil import nfc
from ._helpers import get_cfg as _cfg, get_file_service as _service, is_mock_mode as _mock
from .system import _resolve_openai_step_reasoning_effort

bp = Blueprint("eval_opt", __name__)


def _parse_bool(val: object, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_dir_paths(raw: object, root: Path) -> list[Path]:
    items: list[str] = []
    if isinstance(raw, list):
        items = [str(x or "").strip() for x in raw]
    elif isinstance(raw, str):
        for chunk in raw.replace(";", "\n").splitlines():
            c = chunk.strip().strip('"').strip("'")
            if c:
                items.append(c)
    resolved: list[Path] = []
    seen: set[str] = set()
    for it in items:
        if not it:
            continue
        p = Path(it)
        if not p.is_absolute():
            p = (root / p).resolve()
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            resolved.append(p)
    return resolved


def _build_distill_meta(cfg) -> dict:
    provider = _cfg_mod.get_llm_provider(cfg)
    distill_reasoning_effort = ""
    if provider == "openai_compat":
        oc = _cfg_mod.get_openai_compat_config(cfg)
        mbs = oc.get("model_by_step") or {}
        fbs = oc.get("fallback_models_by_step") or {}
        distill_primary = str(mbs.get("distill_rules") or oc["model"]).strip()
        raw_fbs = fbs["distill_rules"] if "distill_rules" in fbs else (oc.get("fallback_models") or [])
        distill_fallbacks = [str(m).strip() for m in (raw_fbs or []) if str(m or "").strip()]
        distill_reasoning_effort = _resolve_openai_step_reasoning_effort(
            oc, "distill_rules", distill_primary
        )
    else:
        g = cfg.get("gemini") or {}
        mbs = g.get("model_by_step") or {}
        fbs = g.get("fallback_models_by_step") or {}
        distill_primary = str(mbs.get("distill_rules") or "gemini-3.5-flash-lite").strip()
        raw_fbs = fbs["distill_rules"] if "distill_rules" in fbs else ["gemini-3.1-flash-lite"]
        distill_fallbacks = [str(m).strip() for m in (raw_fbs or []) if str(m or "").strip()]
    return {
        "llm_provider": provider,
        "distill_primary_model": distill_primary,
        "distill_model_chain": [distill_primary, *[m for m in distill_fallbacks if m != distill_primary]],
        "distill_reasoning_effort": distill_reasoning_effort,
    }


def _compact_calibration_for_ui(cal: dict | None) -> dict | None:
    """Rút gọn trọng số kỹ thuật nội bộ nhưng giữ đầy đủ CV metrics, backtest, khoảng vàng & diagnostics cho Web UI."""
    if not isinstance(cal, dict):
        return None
    risk_models_ui: dict[str, dict] = {}
    for m_name, m in (cal.get("risk_models") or {}).items():
        if not isinstance(m, dict):
            continue
        risk_models_ui[m_name] = {
            "target": m.get("target", m_name),
            "mode": m.get("mode", ""),
            "active": bool(m.get("active", False)),
            "reason": m.get("reason", ""),
            "n_samples": int(m.get("n_samples", 0) or 0),
            "n_fail": int(m.get("n_fail", 0) or 0),
            "base_rate": m.get("base_rate"),
            "cv_auc": m.get("cv_auc"),
            "cv_ap": m.get("cv_ap"),
            "cv_brier": m.get("cv_brier"),
            "high_threshold": m.get("high_threshold"),
            "warn_threshold": m.get("warn_threshold"),
            "high_risk_metrics": m.get("high_risk_metrics") or {},
            "warn_metrics": m.get("warn_metrics") or {},
            "l2_reg": m.get("l2_reg"),
            "feature_names": list(m.get("feature_names") or []),
        }
    return {
        "schema_version": cal.get("schema_version"),
        "enabled": bool(cal.get("enabled", False)),
        "run_id": cal.get("run_id"),
        "created_at": cal.get("created_at", ""),
        "updated_at": cal.get("updated_at", ""),
        "report_id_filter": cal.get("report_id_filter", ""),
        "sample_count": int(cal.get("sample_count", 0) or 0),
        "pass_count": int(cal.get("pass_count", 0) or 0),
        "fail_count": int(cal.get("fail_count", 0) or 0),
        "pass_rate": float(cal.get("pass_rate", 0.0) or 0.0),
        "budget_profile": cal.get("budget_profile") or {},
        "risk_models": risk_models_ui,
        "estimator_diagnostics": cal.get("estimator_diagnostics") or {},
        "backtest": cal.get("backtest") or {},
    }


def _build_status_payload(cfg) -> dict:
    corpus = get_eval_corpus_summary(cfg.work_dir)
    cal = load_calibration(cfg.work_dir)
    svc = _service()
    mem_stats = svc.get_memory_compact_stats()
    eo_cfg = cfg.get("eval_opt") or {}
    return {
        "corpus": corpus,
        "calibration": _compact_calibration_for_ui(cal),
        "eval_opt_config": {
            "enabled": bool(eo_cfg.get("enabled", True)),
            "extract_risk_retry": bool(eo_cfg.get("extract_risk_retry", True)),
            "smart_auto_judge": bool(eo_cfg.get("smart_auto_judge", True)),
            "smart_judge_rewrite": bool(eo_cfg.get("smart_judge_rewrite", True)),
        },
        "memory_stats": mem_stats,
        **_build_distill_meta(cfg),
    }


@bp.get("/api/eval-opt/status")
def api_eval_opt_status():
    """Trả về tổng quan kho bài đã chấm, hồ sơ hiệu chỉnh hiện tại và cấu hình Eval-Opt."""
    cfg = _cfg()
    cfg.reload()
    return jsonify(_build_status_payload(cfg))


@bp.get("/api/eval-opt/analysis")
def api_eval_opt_analysis():
    """Phân tích định lượng toàn diện Đạt vs Không đạt trên `work/eval_corpus.sqlite` (0 API)."""
    cfg = _cfg()
    cfg.reload()
    report_id = str(request.args.get("report_id") or "").strip() or None
    analysis = build_corpus_analysis(cfg.work_dir, report_id=report_id)
    return jsonify(analysis)


@bp.post("/api/eval-opt/import")
def api_eval_opt_import():
    """Nhập kho `.docx` + file Excel chấm điểm vào `work/eval_corpus.sqlite`, đồng bộ bộ nhớ & (tùy chọn) hiệu chỉnh."""
    cfg = _cfg()
    cfg.reload()

    if request.content_type and "multipart/form-data" in request.content_type.lower():
        excel_upload = request.files.get("excel")
        raw_excel_path = str(request.form.get("excel_path") or "").strip()
        raw_docx_dirs = str(request.form.get("docx_dirs") or "").strip()
        include_archive = _parse_bool(request.form.get("include_archive"), default=False)
        report_name = str(request.form.get("report_name") or "").strip()
        sync_memory = _parse_bool(request.form.get("sync_memory"), default=True)
        auto_calibrate = _parse_bool(request.form.get("auto_calibrate"), default=True)
        passed_stems = parse_stems_text(request.form.get("passed_text") or "") or None
        failed_stems = parse_stems_text(request.form.get("failed_text") or "") or None

        docx_dirs = _parse_dir_paths(raw_docx_dirs, cfg.root)
        archive_dir = (cfg.root / "archive") if include_archive else None
        if not docx_dirs and not include_archive:
            return jsonify({
                "error": "Vui lòng nhập ít nhất 1 thư mục chứa file .docx hoặc bật tùy chọn quét kho archive/."
            }), 400
        missing_dirs = [str(d) for d in docx_dirs if not d.exists()]
        if missing_dirs:
            return jsonify({"error": f"Không tìm thấy thư mục .docx: {', '.join(missing_dirs)}"}), 400

        with tempfile.TemporaryDirectory(prefix="tomtat_eval_opt_") as tmp_dir:
            excel_p: Path | None = None
            if excel_upload is not None and str(excel_upload.filename or "").strip():
                orig_name = Path(nfc(excel_upload.filename or "report.xlsx")).name.strip()
                if not orig_name.lower().endswith((".xlsx", ".xlsm")):
                    return jsonify({
                        "error": f"File '{orig_name}' không phải định dạng Excel (.xlsx/.xlsm)."
                    }), 400
                excel_p = Path(tmp_dir) / orig_name
                excel_upload.save(str(excel_p))
                if not report_name:
                    report_name = Path(orig_name).stem
            elif raw_excel_path:
                cand = Path(raw_excel_path)
                if not cand.is_absolute():
                    cand = (cfg.root / cand).resolve()
                if not cand.is_file():
                    return jsonify({"error": f"Không tìm thấy file Excel báo cáo: {cand}"}), 404
                excel_p = cand

            try:
                imp = import_graded_corpus(
                    cfg.work_dir,
                    cfg,
                    excel_path=excel_p,
                    docx_dirs=docx_dirs or None,
                    archive_dir=archive_dir,
                    passed_stems=passed_stems,
                    failed_stems=failed_stems,
                    report_name=report_name,
                    sync_memory=sync_memory,
                )
            except (FileNotFoundError, ValueError) as exc:
                return jsonify({"error": str(exc)}), 400
            except Exception as exc:  # noqa: BLE001
                return jsonify({"error": f"Lỗi khi nhập kho bài đã chấm: {exc}"}), 400

            cal_res = None
            if auto_calibrate and int(imp.get("graded_total", 0) or 0) > 0:
                try:
                    cal_res = _compact_calibration_for_ui(run_calibration(cfg.work_dir, cfg, apply=True))
                except Exception:  # noqa: BLE001
                    cal_res = None

            return jsonify({
                "ok": True,
                "import": imp,
                "calibration_run": cal_res,
                "status": _build_status_payload(cfg),
            })

    payload = request.get_json(silent=True) or {}
    raw_excel_path = str(payload.get("excel_path") or "").strip()
    docx_dirs = _parse_dir_paths(payload.get("docx_dirs"), cfg.root)
    include_archive = bool(payload.get("include_archive", False))
    archive_dir = (cfg.root / "archive") if include_archive else None
    report_name = str(payload.get("report_name") or "").strip()
    sync_memory = bool(payload.get("sync_memory", True))
    auto_calibrate = bool(payload.get("auto_calibrate", True))
    passed_stems = parse_stems_text(payload.get("passed_stems") or payload.get("passed_text") or "") or None
    failed_stems = parse_stems_text(payload.get("failed_stems") or payload.get("failed_text") or "") or None

    if not docx_dirs and not include_archive:
        return jsonify({
            "error": "Vui lòng nhập ít nhất 1 thư mục chứa file .docx hoặc bật tùy chọn quét kho archive/."
        }), 400
    missing_dirs = [str(d) for d in docx_dirs if not d.exists()]
    if missing_dirs:
        return jsonify({"error": f"Không tìm thấy thư mục .docx: {', '.join(missing_dirs)}"}), 400

    excel_p = None
    if raw_excel_path:
        excel_p = Path(raw_excel_path)
        if not excel_p.is_absolute():
            excel_p = (cfg.root / excel_p).resolve()
        if not excel_p.is_file():
            return jsonify({"error": f"Không tìm thấy file Excel báo cáo: {excel_p}"}), 404

    try:
        imp = import_graded_corpus(
            cfg.work_dir,
            cfg,
            excel_path=excel_p,
            docx_dirs=docx_dirs or None,
            archive_dir=archive_dir,
            passed_stems=passed_stems,
            failed_stems=failed_stems,
            report_name=report_name,
            sync_memory=sync_memory,
        )
    except (FileNotFoundError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Lỗi khi nhập kho bài đã chấm: {exc}"}), 400

    cal_res = None
    if auto_calibrate and int(imp.get("graded_total", 0) or 0) > 0:
        try:
            cal_res = _compact_calibration_for_ui(run_calibration(cfg.work_dir, cfg, apply=True))
        except Exception:  # noqa: BLE001
            cal_res = None

    return jsonify({
        "ok": True,
        "import": imp,
        "calibration_run": cal_res,
        "status": _build_status_payload(cfg),
    })


@bp.post("/api/eval-opt/calibrate")
def api_eval_opt_calibrate():
    """Chạy hiệu chỉnh Empirical Bayes + huấn luyện & kiểm định chéo 5-fold CV bộ dự báo rủi ro (0 API)."""
    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    apply_flag = bool(payload.get("apply", True))
    report_id = str(payload.get("report_id") or "").strip() or None
    try:
        l2_reg = float(payload.get("l2_reg", DEFAULT_L2_REG))
    except (TypeError, ValueError):
        l2_reg = DEFAULT_L2_REG
    if l2_reg <= 0:
        l2_reg = DEFAULT_L2_REG

    try:
        cal = run_calibration(cfg.work_dir, cfg, report_id=report_id, apply=apply_flag, l2_reg=l2_reg)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "ok": True,
        "calibration": _compact_calibration_for_ui(cal),
        "status": _build_status_payload(cfg),
    })


@bp.post("/api/eval-opt/toggle")
def api_eval_opt_toggle():
    """Bật/tắt hồ sơ hiệu chỉnh & dự báo rủi ro (`work/eval_calibration.json`) mà không sửa `config.yaml`."""
    cfg = _cfg()
    cfg.reload()
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", True))
    try:
        cal = set_calibration_enabled(cfg.work_dir, enabled)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({
        "ok": True,
        "enabled": bool(cal.get("enabled", False)),
        "calibration": _compact_calibration_for_ui(cal),
        "status": _build_status_payload(cfg),
    })


@bp.post("/api/eval-opt/distill")
def api_eval_opt_distill():
    """Đúc kết Sổ tay quy tắc đối chiếu (Đạt vs Trượt) cho cả Nhãn, Trích chọn, Biên soạn & G-Eval."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    payload = request.get_json(silent=True) or {}
    use_mock = bool(payload.get("mock", _mock()))
    try:
        client = make_client(cfg, force_mock=use_mock)
        res = svc.distill_rules_with_ai(client)
        res["rpd_status"] = get_rpd_status(cfg)
        res["status"] = _build_status_payload(cfg)
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except (RuntimeError, LLMError) as exc:
        return jsonify({"error": str(exc)}), 502


@bp.get("/api/eval-opt/predict")
def api_eval_opt_predict():
    """Chấm điểm rủi ro trực tiếp (0 API) cho toàn bộ các bài đang có nháp trong `input/` & `work/`."""
    cfg = _cfg()
    cfg.reload()
    svc = _service()
    cal = load_calibration(cfg.work_dir)
    if not isinstance(cal, dict) or not cal.get("enabled", False):
        return jsonify({
            "available": False,
            "reason": "Chưa bật hồ sơ hiệu chỉnh work/eval_calibration.json.",
            "items": [],
            "counts": {"high": 0, "medium": 0, "low": 0, "total": 0},
        })

    items: list[dict] = []
    counts = {"high": 0, "medium": 0, "low": 0, "total": 0}
    files_map = svc.resolve_files()
    for stem, dp in sorted(files_map.items()):
        ws = FileWorkspace(cfg.work_dir, dp)
        st = ws.load_state()
        units = ws.load_units(copy_data=False)
        if not units:
            continue
        ext_txt = str((st.get("extract") or {}).get("text") or "").strip()
        abs_txt = str((st.get("abstract") or {}).get("text") or "").strip()
        if not ext_txt and not abs_txt:
            continue
        style = str((st.get("label") or {}).get("value") or "").strip()
        chk_issues = (st.get("checks") or {}).get("issues") or []
        err_codes = [str(x.get("code") or "") for x in chk_issues if x.get("level") == "error" and x.get("code")]
        warn_codes = [str(x.get("code") or "") for x in chk_issues if x.get("level") == "warning" and x.get("code")]
        pred = predict_file_risk_live(
            units,
            style,
            ext_txt,
            abs_txt,
            cfg,
            work_dir=cfg.work_dir,
            stage="full" if abs_txt else "extract",
            local_error_codes=err_codes,
            local_warning_codes=warn_codes,
        )
        if not pred.get("available"):
            continue
        lvl = str(pred.get("risk_level") or "low")
        if lvl in counts:
            counts[lvl] += 1
        counts["total"] += 1
        items.append({
            "stem": stem,
            "file": st.get("file") or dp.name,
            "status": st.get("status") or "",
            "label": style,
            "pass_prob": pred.get("pass_prob"),
            "overall_risk": pred.get("overall_risk"),
            "risk_level": lvl,
            "rouge_fail_prob": pred.get("rouge_fail_prob"),
            "geval_fail_prob": pred.get("geval_fail_prob"),
            "bart_fail_prob": pred.get("bart_fail_prob"),
            "rouge_high_risk": bool(pred.get("rouge_high_risk", False)),
            "geval_high_risk": bool(pred.get("geval_high_risk", False)),
            "bart_high_risk": bool(pred.get("bart_high_risk", False)),
            "top_reasons": list(pred.get("top_reasons") or [])[:3],
        })

    items.sort(key=lambda x: (float(x.get("pass_prob") if x.get("pass_prob") is not None else 1.0), x["stem"]))
    return jsonify({
        "available": True,
        "counts": counts,
        "items": items,
    })
