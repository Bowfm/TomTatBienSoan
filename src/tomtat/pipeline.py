"""Pipeline xử lý từng file .docx: inspect -> label -> extract -> abstract -> judge."""
from __future__ import annotations

import copy
from pathlib import Path
import threading
import time

from . import STYLES
from .checks import (
    estimate_rouge2,
    needs_retry,
    quality_key,
    retry_feedback,
    run_checks,
    resolve_suspicious_status,
    sync_suspicious_state,
)
from .docx_io import DocxError
from .llm import (
    BaseClient,
    LLMAllModelsOutageError,
    LLMCancelledError,
    LLMError,
    bind_cancel_event,
    bind_model_override,
    check_not_cancelled,
    get_active_cancel_event,
    normalize_model_override,
)
from .memory import format_label_memory, format_style_memory
from .models import AbstractStep, ExtractStep, FileState, JudgeStep, LabelStep, UnitsData
from .prompts import ABSTRACT_SCHEMA, EXTRACT_SCHEMA, JUDGE_SCHEMA, LABEL_EXTRACT_SCHEMA, LABEL_SCHEMA, PromptRenderer
from .state import (
    DONE_STATUSES,
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_ERROR,
    STATUS_EXPORTED,
    STATUS_MANUAL,
    STATUS_PARTIAL,
    STATUS_PENDING,
    FileWorkspace,
)
from .textutil import configure as configure_textutil, count_words, nfc
from .units import (
    abstract_targets,
    annotated_source_text,
    assemble_extract,
    ensure_extract_headings,
    find_extract_numbered_sequence_gaps,
    inspect_docx,
    normalize_excerpts,
    normalize_selections,
    source_text,
    source_text_for_label,
    trim_extract_selections,
    units_listing,
)

STEPS_ORDER = ("inspect", "label", "extract", "abstract", "judge")
# Đồ thị phụ thuộc thực tế cho cảnh báo stale (BUG-083):
# `label` và `extract` độc lập nhau (prompt và kiểm tra cơ học của `extract` không dùng phong cách),
# nên đổi phong cách chỉ làm cũ `abstract` và `judge` — không đánh dấu oan `extract`.
STALE_DEPENDENTS: dict[str, tuple[str, ...]] = {
    "inspect": ("extract", "abstract", "judge"),
    "label": ("abstract", "judge"),
    "extract": ("abstract", "judge"),
    "abstract": ("judge",),
    "judge": (),
}
LABEL_REVIEW_FLAG = "Cần xem kỹ nhãn phong cách (mức chắc chắn thấp/trung bình hoặc lệch đa số)."

__all__ = [
    "STEPS_ORDER",
    "STALE_DEPENDENTS",
    "LABEL_REVIEW_FLAG",
    "Pipeline",
    "process_file",
    "step_inspect",
    "step_label",
    "step_extract",
    "step_label_and_extract",
    "step_abstract",
    "step_judge",
    "finalize_status",
    "sync_manual_label_metadata",
]


def _add_flag(st: dict, flag: str) -> None:
    flags = st.setdefault("flags", [])
    if flag not in flags:
        flags.append(flag)


def _remove_flag(st: dict, flag: str) -> None:
    flags = st.get("flags") or []
    if flag in flags:
        flags.remove(flag)


def _sync_missing_reasoning_flag(st: dict, step_label: str, missing: bool) -> None:
    """Gắn hoặc gỡ cờ cảnh báo khi Proxy trả về 0 ký tự suy luận (mất Thinking) ở bước tương ứng."""
    prefix = f"Thiếu suy luận (Thinking) ở bước {step_label}"
    st["flags"] = [f for f in (st.get("flags") or []) if not str(f).startswith(prefix)]
    if missing:
        _add_flag(
            st,
            f"{prefix} — Proxy trả về 0 ký tự suy luận (nghi Google Web tự tắt Thinking); "
            "nên kiểm tra kỹ chất lượng hoặc chạy lại.",
        )


def _step_has_content(st: dict, step: str) -> bool:
    if step == "extract":
        ext = st.get("extract") or {}
        return bool(nfc(str(ext.get("text") or "")).strip() or ext.get("selections"))
    if step == "abstract":
        ab = st.get("abstract") or {}
        return bool(nfc(str(ab.get("text") or "")).strip())
    if step == "judge":
        return bool(st.get("judge"))
    return False


def _mark_stale_after(st: dict, step: str, *, reason: str | None = None) -> list[str]:
    if step not in STALE_DEPENDENTS:
        return []
    stale = set(st.get("stale_steps") or [])
    newly_marked: list[str] = []
    for s in STALE_DEPENDENTS[step]:
        if _step_has_content(st, s):
            stale.add(s)
            newly_marked.append(s)
    stale.discard(step)
    ordered = [s for s in STEPS_ORDER if s in stale]
    st["stale_steps"] = ordered
    if not ordered:
        st["stale_reason"] = None
    elif newly_marked and reason:
        st["stale_reason"] = reason
    return newly_marked


def _clear_stale(st: dict, step: str) -> None:
    stale = [s for s in (st.get("stale_steps") or []) if s != step]
    st["stale_steps"] = stale
    if not stale:
        st["stale_reason"] = None


def _format_ai_version_note(user_note: str = "", model_override: str | None = None) -> str:
    """Tạo chuỗi ghi chú ngắn gọn lưu vào mốc version AI khi có chọn đích danh model hoặc ghi chú AI."""
    parts: list[str] = []
    m_clean = normalize_model_override(model_override)
    if m_clean:
        parts.append(f"[Model: {m_clean}]")
    n_clean = nfc(str(user_note or "")).strip()
    if n_clean:
        compact = " ".join(n_clean.split())
        if len(compact) > 160:
            compact = compact[:157].rstrip() + "..."
        parts.append(f"[Ghi chú AI] {compact}")
    return " ".join(parts)


def _ai_label_baseline(lb: dict) -> str:
    """Trả về nhãn gốc do AI gán (nếu có) để phân biệt chỉnh sửa thủ công và giữ nguyên/hoàn tác."""
    for candidate in (
        lb.get("ai_value"),
        lb.get("computed_majority") if lb.get("computed_majority") in STYLES else "",
        lb.get("model_label") if lb.get("model_label") in STYLES else "",
    ):
        val = nfc(str(candidate or "")).strip()
        if val:
            return val
    return ""


def _snapshot_ai_label_fields(lb: dict, fallback_value: str) -> None:
    """Lưu lại thông tin nhãn AI ban đầu một lần trước khi ghi đè bằng lựa chọn thủ công."""
    if "ai_value" in lb:
        return
    lb["ai_value"] = fallback_value
    lb["ai_reason"] = lb.get("reason", "")
    lb["ai_confidence"] = lb.get("confidence", "")
    lb["ai_per_doc"] = copy.deepcopy(lb.get("per_doc") or [])
    lb["ai_model_used"] = lb.get("model_used")


def sync_manual_label_metadata(st: dict, new_style: str, cfg: dict | None = None) -> bool:
    """Đồng bộ phần giải thích/độ chắc chắn khi người dùng chỉnh sửa phong cách thủ công.

    - Nếu đổi sang phong cách khác với gợi ý ban đầu của AI (hoặc tự chọn khi chưa có AI):
      lưu giữ dữ liệu AI ban đầu vào các trường `ai_*` (phục vụ tự học & hoàn tác),
      cập nhật `reason` rõ ràng theo phong cách mới, đặt `confidence="thu_cong"`,
      `manual_edited=True`, xóa `per_doc`/`model_used` cũ và gỡ cờ cảnh báo xem lại nhãn AI.
    - Nếu chọn lại đúng nhãn AI ban đầu: khôi phục giải thích/độ chắc chắn/cờ AI gốc.
    - Nếu không thay đổi so với trạng thái hiện tại: giữ nguyên (no-op).
    """
    lb = st.setdefault("label", {})
    prev_val = nfc(str(lb.get("value") or "")).strip()
    new_val = nfc(str(new_style or "")).strip()
    ai_val = _ai_label_baseline(lb)

    # State hoặc test cũ chỉ lưu value + reason/confidence mà chưa có model_label/computed_majority
    if (
        not lb.get("manual_edited")
        and not ai_val
        and prev_val
        and new_val != prev_val
        and (lb.get("reason") or lb.get("confidence") or lb.get("model_used") or lb.get("per_doc"))
    ):
        ai_val = prev_val

    has_legacy_mismatch = bool(
        not lb.get("manual_edited")
        and ai_val
        and new_val
        and new_val != ai_val
    )
    style_changed = new_val != prev_val

    if not style_changed and not has_legacy_mismatch:
        return False

    if not new_val:
        if not lb.get("manual_edited") and ai_val:
            _snapshot_ai_label_fields(lb, ai_val)
        lb["value"] = ""
        lb["manual_edited"] = False
        lb["confidence"] = ""
        lb["reason"] = ""
        lb["per_doc"] = []
        lb["model_used"] = None
        _remove_flag(st, LABEL_REVIEW_FLAG)
        return True

    if ai_val and new_val == ai_val:
        if lb.get("manual_edited") or "ai_reason" in lb or "ai_confidence" in lb:
            restored_conf = lb.pop("ai_confidence", lb.get("confidence", ""))
            lb["value"] = new_val
            lb["manual_edited"] = False
            lb["reason"] = lb.pop("ai_reason", "")
            lb["confidence"] = restored_conf
            lb["per_doc"] = lb.pop("ai_per_doc", [])
            lb["model_used"] = lb.pop("ai_model_used", None)
            lb.pop("ai_value", None)

            ok_conf = set(((cfg or {}).get("label") or {}).get("ok_confidence", ["cao"]))
            raw_lb = nfc(str(lb.get("model_label") or "")).strip()
            maj_lb = nfc(str(lb.get("computed_majority") or "")).strip()
            _remove_flag(st, LABEL_REVIEW_FLAG)
            if (restored_conf and restored_conf not in ok_conf) or (
                raw_lb in STYLES and maj_lb in STYLES and raw_lb != maj_lb
            ):
                _add_flag(st, LABEL_REVIEW_FLAG)
        else:
            lb["value"] = new_val
        return True

    if not lb.get("manual_edited") and (
        ai_val or lb.get("reason") or lb.get("confidence") or lb.get("model_used") or lb.get("per_doc")
    ):
        _snapshot_ai_label_fields(lb, ai_val or prev_val)

    ai_hint = nfc(str(lb.get("ai_value") or ai_val or "")).strip()
    lb["value"] = new_val
    lb["manual_edited"] = True
    lb["confidence"] = "thu_cong"
    lb["per_doc"] = []
    lb["model_used"] = None
    if ai_hint and ai_hint != new_val:
        lb["reason"] = (
            f"Người duyệt đã chỉnh sửa thủ công sang phong cách '{new_val}' "
            f"(trước đó AI gợi ý '{ai_hint}')."
        )
    else:
        lb["reason"] = f"Người duyệt đã chọn thủ công phong cách '{new_val}'."
    _remove_flag(st, LABEL_REVIEW_FLAG)
    return True


# ------------------------------------------------------------------ Bước 0: inspect

def step_inspect(ws: FileWorkspace, cfg: dict, st: FileState) -> UnitsData:
    sc = cfg.get("sentence_split", {})
    configure_textutil(sc.get("abbreviations"), sc.get("heading_words"))
    units_data = inspect_docx(ws.docx_path, cfg)
    ws.save_units(units_data)
    _clear_stale(st, "inspect")
    st["error_message"] = None

    # Kiểm tra quy ước đặt tên M/S
    if units_data.get("filename_mismatch"):
        _add_flag(st, units_data["filename_mismatch"])
        if cfg.get("layout", {}).get("on_mismatch", "stop") == "stop":
            st["status"] = STATUS_PARTIAL
    # Kiểm tra 3 hàng nhãn đã có nội dung
    if units_data["layout"].get("label_rows_with_content"):
        _add_flag(
            st,
            f"3 hàng nhãn đã có sẵn nội dung ở hàng {[i + 1 for i in units_data['layout']['label_rows_with_content']]}.",
        )
    for note in units_data["layout"].get("notes") or []:
        _add_flag(st, note)
    sync_suspicious_state(st, units_data, work_dir=ws.dir.parent)
    ws.save_state(st)
    return units_data


# ------------------------------------------------------------------ Bước 1: label

def step_label(ws: FileWorkspace, units_data: UnitsData, client: BaseClient,
               renderer: PromptRenderer, cfg: dict, st: FileState,
               user_note: str = "") -> None:
    src_for_label = source_text_for_label(units_data)
    prompt = renderer.render(
        "label.md",
        docs=units_data["docs"],
        source_text=src_for_label,
        learned_label_memory=format_label_memory(
            ws.dir.parent,
            query_text=src_for_label,
            exclude_stem=ws.stem,
        ),
        user_note=nfc(str(user_note or "")).strip(),
    )
    res = client.generate_json(
        "label",
        renderer.system(),
        prompt,
        LABEL_SCHEMA,
        log_dir=ws.logs_dir,
        attempt=1,
        context={"data": units_data},
    )
    out = res.data
    raw_label = nfc(out.get("label", "")).strip()
    per_doc_raw = out.get("per_doc") or []

    # Cộng số từ theo nhãn từng văn bản để tính nhãn chiếm đa số
    doc_words = {d["n"]: d["words"] for d in units_data["docs"]}
    style_words: dict[str, int] = {}
    per_doc_clean = []
    for item in per_doc_raw:
        dn = int(item.get("doc", 1))
        lb = nfc(item.get("label", "")).strip()
        w = doc_words.get(dn, 0)
        if lb in STYLES:
            style_words[lb] = style_words.get(lb, 0) + w
        per_doc_clean.append({
            "doc": dn,
            "label": lb,
            "words": w,
            "reason": nfc(item.get("reason", "")).strip(),
        })
    majority = max(style_words, key=style_words.get) if style_words else raw_label
    final_label = majority if majority in STYLES else (raw_label if raw_label in STYLES else STYLES[0])

    conf = nfc(out.get("confidence", "trung_binh")).strip()
    ok_conf = set(cfg.get("label", {}).get("ok_confidence", ["cao"]))
    _remove_flag(st, LABEL_REVIEW_FLAG)
    if conf not in ok_conf or (raw_label in STYLES and majority in STYLES and raw_label != majority):
        _add_flag(st, LABEL_REVIEW_FLAG)

    st["label"] = {
        "value": final_label,
        "model_label": raw_label,
        "computed_majority": majority,
        "per_doc": per_doc_clean,
        "confidence": conf,
        "reason": nfc(out.get("reason", "")).strip(),
        "model_used": res.model,
        "manual_edited": False,
    }
    st["model_used"] = res.model
    _sync_missing_reasoning_flag(
        st,
        "Gán nhãn",
        bool(getattr(res, "missing_reasoning", False)),
    )
    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    _clear_stale(st, "label")
    ws.save_state(st)


def _format_sequence_gap_problems(gaps: list[dict], budget: dict) -> list[str]:
    """Tạo phản hồi cụ thể gửi lại cho AI khi bản trích chọn bỏ sót mục đánh số mở đầu (1., 2.) hoặc nhảy cóc mục."""
    msgs: list[str] = []
    for g_item in gaps[:3]:
        if not g_item.get("severe"):
            continue
        m_open = g_item.get("missing_opening") or []
        m_mid = g_item.get("missing_internal") or []
        detail_parts: list[str] = []
        if m_open:
            detail_parts.append(
                f"bắt đầu từ mục {g_item['first_selected_label']} và bỏ sót mục mở đầu {', '.join(m_open[:5])}"
            )
        if m_mid:
            detail_parts.append(f"nhảy cóc bỏ sót mục {', '.join(m_mid[:5])}")
        if detail_parts:
            msgs.append(
                "Bản trích chọn bị đứt thứ tự mục đánh số (" + "; ".join(detail_parts) + "). "
                "Hãy chọn đầy đủ câu mở đầu/đề mục cốt lõi của các mục từ 1. trở đi (đặc biệt bổ sung các mục bị thiếu), "
                f"đồng thời bớt các câu giải thích/chi tiết phụ bên trong từng mục để tổng số từ nằm gọn trong "
                f"{budget['extract_target_low']}-{budget['extract_target_high']} từ (tối đa {budget['extract_max']} từ)."
            )
    return msgs


def step_label_and_extract(
    ws: FileWorkspace,
    units_data: UnitsData,
    client: BaseClient,
    renderer: PromptRenderer,
    cfg: dict,
    st: FileState,
    user_note: str = "",
) -> None:
    """Bước gộp 1+2: Gán nhãn phong cách chức năng + Trích chọn ID câu trong 1 lượt gọi AI duy nhất.

    Giảm 33% lượt gọi non-lite trên mỗi file (cắt 1 lượt đọc lặp lại văn bản gốc) trong khi giữ nguyên
    đầy đủ logic tính nhãn đa số theo số từ, cờ xem lại nhãn, chuẩn hóa & cắt tỉa cục bộ bản trích chọn.
    Nếu bản trích chọn lần 1 vi phạm ngưỡng cứng (vd quá ngắn < 10% hoặc nhiều ID lỗi) và `max_attempts >= 2`,
    chỉ gọi bổ sung riêng `step_extract` để sửa phần trích chọn mà không phải gán nhãn lại.
    """
    ext_cfg = cfg["extract"]
    g_cfg = cfg["grading"]
    max_attempts = int(ext_cfg.get("max_attempts", 2))
    from .units import compute_budget
    total = units_data["budget"]["total_words"]
    budget = compute_budget(total, cfg)
    units_data["budget"] = budget

    clean_note = nfc(str(user_note or "")).strip()
    src_for_label = source_text_for_label(units_data)
    prompt = renderer.render(
        "label_extract.md",
        docs=units_data["docs"],
        budget=budget,
        query=units_data.get("query", ""),
        units_listing=units_listing(units_data, with_words=True),
        learned_label_memory=format_label_memory(
            ws.dir.parent,
            query_text=src_for_label,
            exclude_stem=ws.stem,
        ),
        user_note=clean_note,
    )
    res = client.generate_json(
        "label_extract",
        renderer.system(),
        prompt,
        LABEL_EXTRACT_SCHEMA,
        log_dir=ws.logs_dir,
        attempt=1,
        context={"data": units_data, "target_ratio": ext_cfg["target"]},
    )
    out = res.data

    # 1. Xử lý phần nhãn (y hệt step_label)
    raw_label = nfc(out.get("label", "")).strip()
    per_doc_raw = out.get("per_doc") or []
    doc_words = {d["n"]: d["words"] for d in units_data["docs"]}
    style_words: dict[str, int] = {}
    per_doc_clean = []
    for item in per_doc_raw:
        dn = int(item.get("doc", 1))
        lb = nfc(item.get("label", "")).strip()
        w = doc_words.get(dn, 0)
        if lb in STYLES:
            style_words[lb] = style_words.get(lb, 0) + w
        per_doc_clean.append({
            "doc": dn,
            "label": lb,
            "words": w,
            "reason": nfc(item.get("reason", "")).strip(),
        })
    majority = max(style_words, key=style_words.get) if style_words else raw_label
    final_label = majority if majority in STYLES else (raw_label if raw_label in STYLES else STYLES[0])

    conf = nfc(out.get("confidence", "trung_binh")).strip()
    ok_conf = set(cfg.get("label", {}).get("ok_confidence", ["cao"]))
    _remove_flag(st, LABEL_REVIEW_FLAG)
    if conf not in ok_conf or (raw_label in STYLES and majority in STYLES and raw_label != majority):
        _add_flag(st, LABEL_REVIEW_FLAG)

    st["label"] = {
        "value": final_label,
        "model_label": raw_label,
        "computed_majority": majority,
        "per_doc": per_doc_clean,
        "confidence": conf,
        "reason": nfc(out.get("reason", "")).strip(),
        "model_used": res.model,
        "manual_edited": False,
    }
    _clear_stale(st, "label")

    # 2. Xử lý phần trích chọn (y hệt step_extract, hỗ trợ chọn trọn câu hoặc lọc phần ý chính `excerpts`)
    raw_sels = out.get("selections") or []
    sel_map, id_errors = normalize_selections(units_data, raw_sels)
    exc_map, _exc_warnings = normalize_excerpts(units_data, raw_sels)
    sel_map, _headings_added = ensure_extract_headings(units_data, sel_map)
    text, per_doc_words = assemble_extract(units_data, sel_map, excerpts=exc_map)
    n_ext = count_words(text)
    trimmed_local = False
    if n_ext > budget["extract_max"] and sel_map:
        sel_map, trimmed_local = trim_extract_selections(
            units_data,
            sel_map,
            max_words=budget["extract_max"],
            target_words=budget["extract_target_high"],
            min_words=budget["extract_min"],
            excerpts=exc_map,
        )
        if trimmed_local:
            exc_map = {
                dn: {uid: sps for uid, sps in umap.items() if uid in set(sel_map.get(dn) or ())}
                for dn, umap in exc_map.items()
            }
            exc_map = {dn: umap for dn, umap in exc_map.items() if umap}
            text, per_doc_words = assemble_extract(units_data, sel_map, excerpts=exc_map)
            n_ext = count_words(text)

    ratio = n_ext / total if total else 0.0
    r2_est = estimate_rouge2(units_data, text)
    r2_min = float(g_cfg.get("rouge2_min", 0.33)) * 100.0
    note = nfc(out.get("note", "")).strip()
    if trimmed_local:
        trim_tag = f"[Tự động cắt tỉa cục bộ về {n_ext}/{total} từ ({ratio:.1%}) để đạt ngưỡng ≤ 50%]"
        note = f"{note} {trim_tag}".strip() if note else trim_tag

    exc_serialized = {
        str(dn): {str(uid): sps for uid, sps in umap.items()}
        for dn, umap in exc_map.items()
        if umap
    }
    st["extract"] = {
        "selections": {str(k): v for k, v in sel_map.items()},
        **({"excerpts": exc_serialized} if exc_serialized else {}),
        "text": text,
        "words": n_ext,
        "ratio": round(ratio, 4),
        "per_doc_words": {str(k): v for k, v in per_doc_words.items()},
        "id_errors": id_errors,
        "attempts": 1,
        "note": note,
        "rouge2_est": r2_est,
        "model_used": res.model,
    }
    st["model_used"] = res.model
    _sync_missing_reasoning_flag(
        st,
        "Gán nhãn & Trích chọn",
        bool(getattr(res, "missing_reasoning", False)),
    )
    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    _clear_stale(st, "extract")
    ws.save_state(st)

    # Nếu trích chọn lần 1 vi phạm ngưỡng cứng (thiếu từ, vượt trần, rỗng, nhiều ID lỗi)
    # hoặc bị đứt thứ tự đề mục đánh số nghiêm trọng (vd bỏ mất mục 1., 2. và bắt đầu từ 3.)
    # và cho phép max_attempts >= 2 -> chỉ thử lại riêng phần extract kèm lý do cụ thể (không gán nhãn lại)
    seq_gaps = find_extract_numbered_sequence_gaps(units_data, sel_map, max_words=budget["extract_max"])
    gap_problems = _format_sequence_gap_problems(seq_gaps, budget)
    repair_problems: list[str] = list(id_errors) + list(gap_problems)
    if not text.strip():
        repair_problems.append("Bản trích chọn đang trống; hãy chọn các đơn vị câu quan trọng nhất.")
    elif n_ext < budget["extract_min"]:
        need = budget["extract_target_mid"] - n_ext
        repair_problems.append(
            f"Bản trích chọn hiện có {n_ext}/{total} từ ({ratio:.1%}), thấp hơn mức tối thiểu "
            f"{g_cfg['compress_min']:.0%} ({budget['extract_min']} từ). Hãy CHỌN THÊM khoảng "
            f"{max(need, budget['extract_min'] - n_ext)} từ để đạt khoảng {budget['extract_target_mid']} từ."
        )
    elif n_ext > budget["extract_max"]:
        cut = n_ext - budget["extract_target_mid"]
        repair_problems.append(
            f"Bản trích chọn hiện có {n_ext}/{total} từ ({ratio:.1%}), vượt quá mức tối đa "
            f"{g_cfg['compress_max']:.0%} ({budget['extract_max']} từ). Hãy BỚT các câu phụ khoảng "
            f"{max(cut, n_ext - budget['extract_max'])} từ để đưa về khoảng {budget['extract_target_mid']} từ."
        )
    if r2_est < r2_min and n_ext < budget["extract_target_low"]:
        repair_problems.append(
            f"Điểm ROUGE-2 ước lượng hiện chỉ đạt {r2_est:.2f}% (< ngưỡng {r2_min:.2f}%). "
            "Hãy chọn thêm các câu luận đề, sự kiện cốt lõi."
        )

    need_extract_repair = bool(
        max_attempts >= 2
        and (
            n_ext < budget["extract_min"]
            or n_ext > budget["extract_max"]
            or not text.strip()
            or bool(id_errors)
            or (r2_est < r2_min and n_ext < budget["extract_target_low"])
            or bool(gap_problems)
        )
    )
    if need_extract_repair:
        repair_cfg = copy.deepcopy(cfg)
        repair_cfg.setdefault("extract", {})["max_attempts"] = 1
        repair_msg = "\n".join(f"- {p}" for p in repair_problems)
        prev_ext_snapshot = copy.deepcopy(st["extract"])
        step_extract(
            ws,
            units_data,
            client,
            renderer,
            repair_cfg,
            st,
            initial_retry_message=repair_msg,
            user_note=clean_note,
        )
        # Nếu chỉ chạy sửa vì đứt thứ tự mục đánh số mà lượt sửa không khắc phục tốt hơn (hoặc làm hỏng ngưỡng cứng), giữ bản tốt hơn
        if gap_problems and n_ext >= budget["extract_min"] and n_ext <= budget["extract_max"] and text.strip() and not id_errors:
            new_ext = st.get("extract") or {}
            new_w = int(new_ext.get("words") or 0)
            new_sel = new_ext.get("selections") or {}
            new_gaps = [
                g for g in find_extract_numbered_sequence_gaps(units_data, new_sel, max_words=budget["extract_max"])
                if g.get("severe")
            ]
            new_in_hard = budget["extract_min"] <= new_w <= budget["extract_max"] and bool((new_ext.get("text") or "").strip())
            if not new_in_hard or len(new_gaps) > len([g for g in seq_gaps if g.get("severe")]):
                st["extract"] = prev_ext_snapshot
                ws.save_state(st)


# ------------------------------------------------------------------ Bước 2: extract

def step_extract(ws: FileWorkspace, units_data: UnitsData, client: BaseClient,
                 renderer: PromptRenderer, cfg: dict, st: FileState,
                 *, initial_retry_message: str = "", user_note: str = "") -> None:
    ext_cfg = cfg["extract"]
    g_cfg = cfg["grading"]
    max_attempts = int(ext_cfg.get("max_attempts", 2))
    from .units import compute_budget
    total = units_data["budget"]["total_words"]
    budget = compute_budget(total, cfg)
    units_data["budget"] = budget

    clean_note = nfc(str(user_note or "")).strip()
    retry_msg = initial_retry_message
    best = None
    best_dist = float("inf")
    best_missing_reasoning = False

    for attempt in range(1, max_attempts + 1):
        check_not_cancelled()
        prompt = renderer.render(
            "extract.md",
            docs=units_data["docs"],
            budget=budget,
            query=units_data.get("query", ""),
            units_listing=units_listing(units_data, with_words=True),
            retry_message=retry_msg,
            user_note=clean_note,
        )
        res = client.generate_json(
            "extract",
            renderer.system(),
            prompt,
            EXTRACT_SCHEMA,
            log_dir=ws.logs_dir,
            attempt=attempt,
            context={"data": units_data, "target_ratio": ext_cfg["target"]},
        )
        raw_sels = res.data.get("selections") or []
        sel_map, id_errors = normalize_selections(units_data, raw_sels)
        exc_map, _exc_warnings = normalize_excerpts(units_data, raw_sels)
        sel_map, _headings_added = ensure_extract_headings(units_data, sel_map)
        text, per_doc_words = assemble_extract(units_data, sel_map, excerpts=exc_map)
        n_ext = count_words(text)
        trimmed_local = False
        if n_ext > budget["extract_max"] and sel_map:
            sel_map, trimmed_local = trim_extract_selections(
                units_data,
                sel_map,
                max_words=budget["extract_max"],
                target_words=budget["extract_target_high"],
                min_words=budget["extract_min"],
                excerpts=exc_map,
            )
            if trimmed_local:
                exc_map = {
                    dn: {uid: sps for uid, sps in umap.items() if uid in set(sel_map.get(dn) or ())}
                    for dn, umap in exc_map.items()
                }
                exc_map = {dn: umap for dn, umap in exc_map.items() if umap}
                text, per_doc_words = assemble_extract(units_data, sel_map, excerpts=exc_map)
                n_ext = count_words(text)

        ratio = n_ext / total if total else 0.0
        r2_est = estimate_rouge2(units_data, text)
        r2_min = float(g_cfg.get("rouge2_min", 0.33)) * 100.0
        note = nfc(res.data.get("note", "")).strip()
        if trimmed_local:
            trim_tag = f"[Tự động cắt tỉa cục bộ về {n_ext}/{total} từ ({ratio:.1%}) để đạt ngưỡng ≤ 50%]"
            note = f"{note} {trim_tag}".strip() if note else trim_tag

        exc_serialized = {
            str(dn): {str(uid): sps for uid, sps in umap.items()}
            for dn, umap in exc_map.items()
            if umap
        }
        candidate = {
            "selections": {str(k): v for k, v in sel_map.items()},
            **({"excerpts": exc_serialized} if exc_serialized else {}),
            "per_doc_words": {str(k): v for k, v in per_doc_words.items()},
            "text": text,
            "words": n_ext,
            "compress": round(ratio, 4),
            "rouge2_est": r2_est,
            "note": note,
            "attempts": attempt,
            "trimmed_local": trimmed_local,
            "custom_edited": False,
            "model_used": res.model,
        }
        seq_gaps = find_extract_numbered_sequence_gaps(units_data, sel_map, max_words=budget["extract_max"])
        gap_problems = _format_sequence_gap_problems(seq_gaps, budget)
        in_hard = (
            g_cfg["compress_min"] <= ratio <= g_cfg["compress_max"]
            and r2_est >= r2_min
            and not id_errors
        )
        dist = (
            abs(ratio - ext_cfg["target"])
            + (0 if in_hard else 10)
            + (2.0 * len(gap_problems))
            - (r2_est / 1000.0)
        )
        if dist < best_dist:
            best = candidate
            best_dist = dist
            best_missing_reasoning = bool(getattr(res, "missing_reasoning", False))

        # Chỉ thử lại khi vi phạm ngưỡng CỨNG hoặc đứt thứ tự đề mục đánh số nghiêm trọng (không đốt RPD vì ngưỡng mềm 45%)
        problems = list(id_errors) + list(gap_problems)
        if r2_est < r2_min:
            problems.append(
                f"Điểm ROUGE-2 ước lượng hiện chỉ đạt {r2_est:.2f}% (< ngưỡng {r2_min:.2f}%). "
                "Hãy ưu tiên chọn các câu chứa luận đề, sự kiện cốt lõi và các câu sát với phần Gợi ý trích chọn tham chiếu."
            )
        if ratio < g_cfg["compress_min"]:
            need = budget["extract_target_mid"] - n_ext
            problems.append(
                f"Bản trích chọn hiện có {n_ext}/{total} từ ({ratio:.1%}), thấp hơn mức tối thiểu "
                f"{g_cfg['compress_min']:.0%} ({budget['extract_min']} từ). Hãy CHỌN THÊM các câu quan trọng "
                f"khoảng {max(need, budget['extract_min'] - n_ext)} từ nữa để đạt khoảng {budget['extract_target_mid']} từ."
            )
        elif ratio > g_cfg["compress_max"]:
            cut = n_ext - budget["extract_target_mid"]
            problems.append(
                f"Bản trích chọn hiện có {n_ext}/{total} từ ({ratio:.1%}), vượt quá mức tối đa "
                f"{g_cfg['compress_max']:.0%} ({budget['extract_max']} từ). Hãy BỚT các câu phụ khoảng "
                f"{max(cut, n_ext - budget['extract_max'])} từ để đưa về khoảng {budget['extract_target_mid']} từ."
            )
        if len(units_data["docs"]) > 1:
            missing_docs = [d["n"] for d in units_data["docs"] if not sel_map.get(d["n"])]
            if missing_docs:
                problems.append(f"Chưa chọn câu nào cho văn bản số {missing_docs}; mỗi văn bản phải có đại diện.")

        if not problems:
            break
        retry_msg = "\n".join(f"- {p}" for p in problems)

    st["extract"] = best or candidate
    st["model_used"] = (st["extract"] or {}).get("model_used") or st.get("model_used", "")
    _sync_missing_reasoning_flag(st, "Trích chọn", best_missing_reasoning)
    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    _clear_stale(st, "extract")
    ws.save_state(st)


# ------------------------------------------------------------------ Bước 3: abstract

def _build_compress_info(candidate_text: str, n_ext: int, targets: dict) -> dict:
    """Tính thông số nén định lượng cho chế độ rút gọn trực tiếp khi bản biên soạn vượt trần B/T."""
    prev_w = count_words(candidate_text)
    short_max = int(targets.get("short_max") or 0)
    short_low = int(targets.get("short_low") or 0)
    short_high = int(targets.get("short_high") or short_max)
    goal_low = max(round(n_ext * 0.44), short_low - round(n_ext * 0.04)) if n_ext else short_low
    goal_high = min(short_high, round(n_ext * 0.56)) if n_ext else short_high
    if goal_high < goal_low:
        goal_low = min(short_low, goal_high)
    goal_mid = max(1, (goal_low + goal_high) // 2)
    cut_pct = max(20, min(65, round((1.0 - (goal_mid / prev_w)) * 100))) if prev_w > 0 else 30
    non_empty_lines = [ln for ln in candidate_text.splitlines() if ln.strip()]
    line_count = max(1, len(non_empty_lines))
    avg_w = max(1, round(prev_w / line_count))
    return {
        "prev_words": prev_w,
        "prev_pct": f"{(prev_w / n_ext * 100.0):.1f}" if n_ext else "0.0",
        "excess_words": max(0, prev_w - short_max),
        "goal_low": goal_low,
        "goal_high": goal_high,
        "cut_pct": cut_pct,
        "line_count": line_count,
        "avg_words_per_line": avg_w,
    }


def _generate_abstract_loop(ws: FileWorkspace, units_data: dict, client: BaseClient,
                            renderer: PromptRenderer, cfg: dict, st: dict,
                            extra_errors: list[str] | None = None,
                            max_attempts: int | None = None,
                            user_note: str = "") -> None:
    abs_cfg = cfg["abstract"]
    clean_note = nfc(str(user_note or "")).strip()
    style = st["label"]["value"] or STYLES[0]
    extract_text = st["extract"]["text"]
    n_ext = count_words(extract_text)
    targets = abstract_targets(n_ext, cfg)
    target_mid = (
        (targets["short_low"] + targets["short_high"]) / 2
        if targets["direction"] == "shorter"
        else targets["long_target"]
    )
    limit_attempts = max_attempts or int(abs_cfg.get("max_attempts", 2))
    raw_prev_abstract = st.get("abstract", {}).get("text", "") if extra_errors else ""
    retry_errs = list(extra_errors or [])

    def _select_prev_abstract(
        candidate_text: str,
        errs: list[str],
        chk_obj=None,
    ) -> tuple[str, list[str], bool, dict | None]:
        """Chọn chiến lược retry tối ưu theo độ dài và chất lượng bám nguồn của bản nháp trước.

        - Nếu bản nháp quá dài (> 90% T): bỏ bản nháp cũ để tránh phình prompt và yêu cầu viết lại ngắn gọn từ đầu.
        - Nếu bản nháp vượt trần 70% nhưng <= 90% T và bám nguồn tốt (không có `bartscore_low`):
          bật chế độ `compress_only=True` (chỉ gửi bản nháp để nén trực tiếp, KHÔNG gửi lại cả bài gốc hàng vạn ký tự
          vốn hay kéo model diễn giải phình thêm ở lần thử sau).
        """
        if not candidate_text:
            return "", errs, False, None
        prev_w = count_words(candidate_text)
        err_codes = {i.code for i in chk_obj.errors} if chk_obj is not None else set()
        warn_codes = {i.code for i in chk_obj.warnings} if chk_obj is not None else set()
        if n_ext > 0 and (prev_w / n_ext) > 0.90:
            extra_note = (
                f"Bản nháp trước dài quá mức cho phép ({prev_w} tiếng = {prev_w / n_ext:.0%} bản trích chọn; "
                f"lưu ý hệ thống đếm theo từng TIẾNG tách bằng khoảng trắng nên bạn thường ước lượng thấp hơn thực tế ~40–50%). "
                f"Hãy BỎ bản nháp cũ và VIẾT LẠI NGẮN GỌN TỪ ĐẦU, gom nhóm mạnh các ý/danh mục/bài thuốc tương đồng "
                f"để gói gọn trong khoảng {targets['short_low']}-{targets['short_high']} tiếng "
                f"(tuyệt đối không vượt {targets['short_max']} tiếng)."
            )
            return "", [*errs, extra_note], False, None
        ratio_over = (
            ("ratio" in err_codes)
            or (n_ext > 0 and prev_w > targets["short_max"])
        )
        well_grounded = ("bartscore_low" not in err_codes) and ("low_coverage" not in warn_codes)
        if ratio_over and well_grounded:
            c_info = _build_compress_info(candidate_text, n_ext, targets)
            non_ratio_errs = [e for e in errs if "vượt " not in e and "G-Eval ước lượng" not in e]
            return candidate_text, non_ratio_errs, True, c_info
        return candidate_text, errs, False, None

    prev_abstract, retry_errs, compress_only, compress_info = _select_prev_abstract(
        raw_prev_abstract, retry_errs, chk_obj=None
    )

    merged_source = annotated_source_text(
        units_data,
        (st.get("extract") or {}).get("selections"),
        extract_text=extract_text,
        excerpts=(st.get("extract") or {}).get("excerpts"),
    )

    best_candidate = None
    best_check = None
    best_key = (999, 999, 999999.0)
    best_missing_reasoning = False
    from .checks import clean_abstract_text

    n_docs = len(units_data.get("docs", []))
    src_plain = nfc(" ".join(u["text"] for d in units_data.get("docs", []) for u in d.get("units", [])))

    def _run_one_attempt(
        attempt_idx: int,
        cur_prev: str,
        cur_errs: list[str],
        cur_compress_only: bool,
        cur_compress_info: dict | None,
    ):
        nonlocal best_candidate, best_check, best_key, best_missing_reasoning
        check_not_cancelled()
        prompt = renderer.render(
            "abstract.md",
            style=style,
            docs=units_data["docs"],
            extract=extract_text,
            extract_words=n_ext,
            targets=targets,
            ratio_limit=abs_cfg["ratio_limit"],
            style_guide=renderer.style_guide(style),
            retry_errors=cur_errs,
            previous_abstract=cur_prev,
            compress_only=cur_compress_only,
            compress_info=cur_compress_info,
            learned_style_memory=format_style_memory(
                ws.dir.parent,
                style,
                query_text=extract_text,
                exclude_stem=ws.stem,
                n_docs=n_docs,
            ),
            query=units_data.get("query", ""),
            source_text=source_text(units_data),
            merged_source=merged_source,
            user_note=clean_note,
        )
        res = client.generate_json(
            "abstract",
            renderer.system(),
            prompt,
            ABSTRACT_SCHEMA,
            log_dir=ws.logs_dir,
            attempt=attempt_idx,
            context={"data": units_data, "extract": extract_text, "targets": targets, "style": style},
        )
        abs_text = clean_abstract_text(
            res.data.get("abstract", ""),
            n_docs=n_docs,
            preserve_source=src_plain,
        )
        note = nfc(res.data.get("note", "")).strip()
        chk = run_checks(
            units_data,
            style,
            extract_text,
            abs_text,
            cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=ws.dir.parent,
            exclude_stem=ws.stem,
        )
        key = quality_key(chk, target_mid)
        if key < best_key:
            best_key = key
            best_check = chk
            best_missing_reasoning = bool(getattr(res, "missing_reasoning", False))
            best_candidate = {
                "text": abs_text,
                "words": count_words(abs_text),
                "note": note,
                "attempts": st.get("abstract", {}).get("attempts", 0) + attempt_idx,
                "model_used": res.model,
            }
        return abs_text, chk

    last_was_compress_only = False
    prev_attempt_words: int | None = None
    last_attempt_words: int | None = None
    for attempt in range(1, limit_attempts + 1):
        last_was_compress_only = bool(compress_only)
        abs_text, chk = _run_one_attempt(attempt, prev_abstract, retry_errs, compress_only, compress_info)
        prev_attempt_words = last_attempt_words
        last_attempt_words = count_words(abs_text)
        if not needs_retry(chk, cfg, target="abstract"):
            break
        next_errs = retry_feedback(chk, cfg, target="abstract")
        prev_abstract, retry_errs, compress_only, compress_info = _select_prev_abstract(
            abs_text, next_errs, chk_obj=chk
        )

    # Nhịp nén cứu hộ duy nhất (chỉ kích hoạt cho step_abstract thông thường khi sau max_attempts
    # bản tốt nhất đã bám nguồn tốt nhưng vẫn còn lỗi vượt trần B/T <= 70% trong dải <= 135% T,
    # và chỉ khi vòng cuối chưa từng nén compress_only hoặc việc nén đang thực sự co ngắn rõ rệt).
    if max_attempts is None and best_candidate is not None and best_check is not None:
        best_err_codes = {i.code for i in best_check.errors}
        best_warn_codes = {i.code for i in best_check.warnings}
        best_w = best_candidate.get("words", 0)
        compress_made_progress = (
            not last_was_compress_only
            or (
                prev_attempt_words is not None
                and last_attempt_words is not None
                and prev_attempt_words > 0
                and last_attempt_words < int(prev_attempt_words * 0.92)
            )
        )
        if (
            compress_made_progress
            and "ratio" in best_err_codes
            and "bartscore_low" not in best_err_codes
            and "low_coverage" not in best_warn_codes
            and n_ext > 0
            and best_w > targets["short_max"]
            and (best_w / n_ext) <= 1.35
        ):
            rescue_info = _build_compress_info(best_candidate["text"], n_ext, targets)
            rescue_fb = [
                e for e in retry_feedback(best_check, cfg, target="abstract")
                if "vượt " not in e and "G-Eval ước lượng" not in e
            ]
            _run_one_attempt(
                limit_attempts + 1,
                best_candidate["text"],
                rescue_fb,
                True,
                rescue_info,
            )

    if best_candidate is not None:
        st["abstract"] = best_candidate
        st["checks"] = best_check.to_dict()
        st["model_used"] = best_candidate.get("model_used") or st.get("model_used", "")
        _sync_missing_reasoning_flag(st, "Biên soạn", best_missing_reasoning)
    _clear_stale(st, "abstract")
    ws.save_state(st)


def step_abstract(ws: FileWorkspace, units_data: UnitsData, client: BaseClient,
                  renderer: PromptRenderer, cfg: dict, st: FileState,
                  user_note: str = "") -> None:
    st.setdefault("abstract", {})["attempts"] = 0
    _generate_abstract_loop(ws, units_data, client, renderer, cfg, st, user_note=user_note)


# ------------------------------------------------------------------ Bước 4: judge (tùy chọn)

def step_judge(ws: FileWorkspace, units_data: UnitsData, client: BaseClient,
               renderer: PromptRenderer, cfg: dict, st: FileState,
               allow_rewrite: bool = True,
               user_note: str = "") -> None:
    check_not_cancelled()
    j_cfg = cfg.get("judge", {})
    style = st["label"]["value"] or STYLES[0]
    extract_text = st["extract"]["text"]
    abstract_text = st["abstract"]["text"]

    merged_source = annotated_source_text(
        units_data,
        (st.get("extract") or {}).get("selections"),
        extract_text=extract_text,
        excerpts=(st.get("extract") or {}).get("excerpts"),
    )
    prompt = renderer.render(
        "judge.md",
        style=style,
        style_guide=renderer.style_guide(style),
        docs=units_data.get("docs") or [],
        query=(units_data.get("query") or "").strip(),
        extract=extract_text,
        abstract=abstract_text,
        abstract_words=count_words(abstract_text),
        source_text=source_text(units_data),
        merged_source=merged_source,
        user_note=nfc(str(user_note or "")).strip(),
    )
    res = client.generate_json(
        "judge",
        renderer.system(),
        prompt,
        JUDGE_SCHEMA,
        log_dir=ws.logs_dir,
        attempt=1,
        context={"data": units_data},
    )
    d = res.data
    scores = [
        round(max(1.0, min(5.0, float(d.get(k, 1.0)))), 2)
        for k in ("relevance", "coherence", "consistency", "fluency")
    ]
    avg = round(sum(scores) / 4.0, 2)
    issues = [nfc(x).strip() for x in (d.get("issues") or []) if str(x).strip()]
    st["judge"] = {
        "relevance": scores[0],
        "coherence": scores[1],
        "consistency": scores[2],
        "fluency": scores[3],
        "average": avg,
        "issues": issues,
        "summary": nfc(d.get("summary", "")).strip(),
        "rewritten": False,
        "model_used": res.model,
    }
    min_avg = float(j_cfg.get("min_average", 4.25))
    if allow_rewrite and j_cfg.get("rewrite_once_if_below", True) and avg < min_avg:
        fb = issues or [f"Điểm G-Eval trung bình {avg} < {min_avg}: {st['judge']['summary']}"]
        # Giữ bản cũ nếu lần viết lại bị lỗi cơ học nặng hơn
        old_abs = dict(st["abstract"])
        old_chk = st["checks"]
        _generate_abstract_loop(
            ws, units_data, client, renderer, cfg, st,
            extra_errors=[f"[G-Eval góp ý] {x}" for x in fb],
            max_attempts=1,
        )
        new_chk = st["checks"]
        if new_chk["n_errors"] > (old_chk or {}).get("n_errors", 0):
            st["abstract"] = old_abs
            st["checks"] = old_chk
        else:
            st["judge"]["rewritten"] = True
            step_judge(ws, units_data, client, renderer, cfg, st, allow_rewrite=False)
            st["judge"]["rewritten"] = True
            return

    st["flags"] = [
        f for f in st.get("flags", [])
        if not str(f).startswith("Điểm G-Eval tự chấm (")
        and not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
    ]
    if st["judge"]["average"] < min_avg:
        _add_flag(st, f"Điểm G-Eval tự chấm ({st['judge']['average']}) thấp hơn ngưỡng {min_avg}.")
    _clear_stale(st, "judge")
    ws.save_state(st)


# ------------------------------------------------------------------ Điều phối

def finalize_status(units_data: UnitsData, st: FileState, cfg: dict,
                    ignore_mismatch: bool = False,
                    work_dir: Path | None = None) -> FileState:
    """Chạy lại bộ kiểm tra và cập nhật trạng thái cuối của file."""
    chk = run_checks(
        units_data,
        st.get("label", {}).get("value", ""),
        st.get("extract", {}).get("text", ""),
        st.get("abstract", {}).get("text", ""),
        cfg,
        suspicious_decision=st.get("suspicious_decision"),
        suspicious_note=st.get("suspicious_note"),
        work_dir=work_dir,
        exclude_stem=str(st.get("stem") or ""),
    )
    st["checks"] = chk.to_dict()
    mismatch_stop = (
        bool(units_data.get("filename_mismatch"))
        and cfg.get("layout", {}).get("on_mismatch", "stop") == "stop"
        and not ignore_mismatch
    )
    if not chk.ok or mismatch_stop or not (st.get("abstract") or {}).get("text"):
        st["status"] = STATUS_PENDING
    else:
        st["status"] = STATUS_DRAFT
    return st


class Pipeline:
    """Điều phối toàn bộ quy trình AI xử lý file .docx:
    inspect -> label -> extract -> abstract -> judge.
    """

    def __init__(self, cfg: dict, client: BaseClient, renderer: PromptRenderer | None = None):
        self.cfg = cfg
        self.client = client
        self.renderer = renderer or PromptRenderer(cfg.prompts_dir if hasattr(cfg, "prompts_dir") else cfg["paths"]["prompts"])

    def process(
        self,
        docx_path: str | Path,
        *,
        force: bool = False,
        only_step: str | None = None,
        ignore_mismatch: bool = False,
        restart: bool = False,
        cancel_event: threading.Event | None = None,
        skip_suspicious: bool = False,
        allow_suspicious: bool = False,
        user_note: str = "",
        model_override: str | None = None,
    ) -> dict:
        """Xử lý một file .docx qua pipeline."""
        return process_file(
            Path(docx_path),
            self.cfg,
            self.client,
            force=force,
            only_step=only_step,
            ignore_mismatch=ignore_mismatch,
            restart=restart,
            renderer=self.renderer,
            cancel_event=cancel_event,
            skip_suspicious=skip_suspicious,
            allow_suspicious=allow_suspicious,
            user_note=user_note,
            model_override=model_override,
        )

    async def process_async(
        self,
        docx_path: str | Path,
        *,
        force: bool = False,
        only_step: str | None = None,
        ignore_mismatch: bool = False,
        restart: bool = False,
        cancel_event: threading.Event | None = None,
        skip_suspicious: bool = False,
        allow_suspicious: bool = False,
        user_note: str = "",
        model_override: str | None = None,
    ) -> dict:
        """Xử lý bất đồng bộ (asyncio) một file .docx qua pipeline."""
        import asyncio

        return await asyncio.to_thread(
            self.process,
            docx_path,
            force=force,
            only_step=only_step,
            ignore_mismatch=ignore_mismatch,
            restart=restart,
            cancel_event=cancel_event,
            skip_suspicious=skip_suspicious,
            allow_suspicious=allow_suspicious,
            user_note=user_note,
            model_override=model_override,
        )

    async def process_batch_async(
        self,
        docx_paths: list[str | Path],
        *,
        max_concurrency: int = 4,
        force: bool = False,
        only_step: str | None = None,
        skip_suspicious: bool = True,
        allow_suspicious: bool = False,
    ) -> list[dict]:
        """Xử lý bất đồng bộ nhiều file .docx song song với giới hạn concurrency."""
        import asyncio

        if not docx_paths:
            return []
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def _one(p: str | Path) -> dict:
            async with sem:
                return await self.process_async(
                    p,
                    force=force,
                    only_step=only_step,
                    skip_suspicious=skip_suspicious,
                    allow_suspicious=allow_suspicious,
                )

        return list(await asyncio.gather(*(_one(p) for p in docx_paths)))


def _blocked_suspicious_result(ws: FileWorkspace, st: FileState, susp_info: dict) -> dict:
    """Dừng chạy tự động khi file nghi hủy chưa được người dùng xác nhận hợp lệ."""
    st["current_step"] = None
    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    ws.save_state(st)
    return {
        "skipped": True,
        "suspicious_blocked": True,
        "suspicious_reasons": list(susp_info.get("suspicious_reasons") or []),
        "state": st,
    }


def _clear_judge_skip_flags(st: dict) -> None:
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
    ]


def _clear_judge_state(st: dict) -> None:
    """Xóa điểm G-Eval cũ cùng các cờ G-Eval cũ khi bản trích chọn/biên soạn vừa thay đổi."""
    st["judge"] = None
    _clear_stale(st, "judge")
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if not str(f).startswith("Điểm G-Eval tự chấm (")
        and not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
    ]


class _LinkedCancelEvent:
    """Sự kiện hủy kết hợp: bật khi người dùng bấm Dừng (parent) hoặc luồng anh em thất bại (local)."""

    def __init__(self, parent: threading.Event | None, local: threading.Event):
        self._parent = parent
        self._local = local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._parent is not None and self._parent.is_set())

    def set(self) -> None:
        self._local.set()

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._parent is None:
            return self._local.wait(timeout=timeout)
        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        while True:
            if self.is_set():
                return True
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.05, rem)
            else:
                step = 0.05
            if self._local.wait(timeout=step):
                return True
            if self._parent.is_set():
                return True


class _NoSaveWorkspaceProxy:
    """Proxy trỏ tới FileWorkspace thật nhưng trì hoãn save_state khi chạy song song label + extract."""

    def __init__(self, ws: FileWorkspace):
        self._ws = ws

    def save_state(self, state: dict) -> None:
        return None

    def __getattr__(self, name: str):
        return getattr(self._ws, name)


def _run_label_and_extract_parallel(
    ws: FileWorkspace,
    units_data: UnitsData,
    client: BaseClient,
    renderer: PromptRenderer,
    cfg: dict,
    st: FileState,
    eff_cancel: threading.Event | None,
    *,
    user_note: str = "",
    model_override: str | None = None,
) -> None:
    """Chạy song song bước Gán nhãn (label) và Trích chọn (extract) vì 2 bước hoàn toàn độc lập.

    - Dùng 2 bản sao state độc lập + proxy không ghi đè state.json giữa chừng.
    - Nếu một bước lỗi hoặc người dùng bấm Dừng -> phát hủy ngay cho bước anh em.
    - Nếu 1 bước kịp xong và bước kia lỗi (không phải người dùng hủy) -> vẫn lưu lại bước đã xong
      để lần chạy nối tiếp không phải gọi lại tốn RPD.
    """
    st_lb = copy.deepcopy(st)
    st_ex = copy.deepcopy(st)
    proxy_ws = _NoSaveWorkspaceProxy(ws)
    pair_cancel = threading.Event()
    linked_ev = _LinkedCancelEvent(eff_cancel, pair_cancel)
    errs: dict[str, BaseException | None] = {"label": None, "extract": None}

    def _run_label_worker() -> None:
        try:
            with bind_cancel_event(linked_ev), bind_model_override(model_override):
                step_label(proxy_ws, dict(units_data), client, renderer, cfg, st_lb, user_note=user_note)
        except BaseException as exc:  # noqa: BLE001
            errs["label"] = exc
            pair_cancel.set()

    def _run_extract_worker() -> None:
        try:
            with bind_cancel_event(linked_ev), bind_model_override(model_override):
                step_extract(proxy_ws, units_data, client, renderer, cfg, st_ex, user_note=user_note)
        except BaseException as exc:  # noqa: BLE001
            errs["extract"] = exc
            pair_cancel.set()

    t_lb = threading.Thread(target=_run_label_worker, name=f"tomtat_par_label_{ws.stem}", daemon=True)
    t_ex = threading.Thread(target=_run_extract_worker, name=f"tomtat_par_extract_{ws.stem}", daemon=True)
    t_lb.start()
    t_ex.start()
    t_lb.join()
    t_ex.join()

    # Hợp nhất trước bất kỳ bước anh em nào đã kịp hoàn tất sạch (kể cả khi người dùng bấm Dừng hoặc bước kia lỗi)
    # để không làm mất lượt RPD đã trả về kết quả hợp lệ.
    any_completed = False
    if errs["label"] is None:
        st["label"] = st_lb["label"]
        _remove_flag(st, LABEL_REVIEW_FLAG)
        if LABEL_REVIEW_FLAG in (st_lb.get("flags") or []):
            _add_flag(st, LABEL_REVIEW_FLAG)
        _clear_stale(st, "label")
        any_completed = True
    if errs["extract"] is None:
        st["extract"] = st_ex["extract"]
        _clear_stale(st, "extract")
        any_completed = True

    merged_model = (
        ((st.get("extract") or {}).get("model_used") if errs["extract"] is None else "")
        or ((st.get("label") or {}).get("model_used") if errs["label"] is None else "")
    )
    if merged_model:
        st["model_used"] = merged_model

    if eff_cancel is not None and eff_cancel.is_set():
        if any_completed:
            ws.save_state(st)
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")

    if errs["label"] is not None or errs["extract"] is not None:
        if any_completed:
            ws.save_state(st)
        # Ưu tiên ném lại lỗi gốc (không phải LLMCancelledError phát sinh do hủy luồng anh em)
        primary_err = None
        for key_name in ("label", "extract"):
            e = errs[key_name]
            if e is not None and not isinstance(e, LLMCancelledError):
                primary_err = e
                break
        if primary_err is None:
            primary_err = errs["label"] or errs["extract"]
        raise primary_err

    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    ws.save_state(st)


def _run_judge_if_eligible(
    ws: FileWorkspace,
    units_data: UnitsData,
    client: BaseClient,
    renderer: PromptRenderer,
    cfg: dict,
    st: FileState,
    *,
    ignore_mismatch: bool,
    eff_cancel: threading.Event | None,
    backup_cb,
    force_check: bool = False,
) -> tuple[bool, str | None]:
    """Chạy bước G-Eval khi judge.enabled=True và vượt qua gatekeeper only_if_checks_ok.

    Trả về `(ran_judge, skipped_reason)`:
    - Nếu bị chặn bởi `only_if_checks_ok`, ghi cờ giải thích rõ lý do lên `st["flags"]`
      để người dùng không nhầm tưởng pipeline bỏ sót bước chấm G-Eval.
    """
    j_cfg = cfg.get("judge", {})
    if not j_cfg.get("enabled", False):
        return False, None

    _clear_judge_skip_flags(st)
    chk_cur = st.get("checks")
    if chk_cur is None or force_check:
        chk_cur = finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent).get("checks")
    checks_passed = bool((chk_cur or {}).get("ok"))
    if j_cfg.get("only_if_checks_ok", True) and not checks_passed:
        n_err = int((chk_cur or {}).get("n_errors") or 0)
        err_part = f"còn {n_err} lỗi cơ học" if n_err > 0 else "chưa đạt kiểm tra cơ học"
        reason = (
            f"Bỏ qua bước tự chấm G-Eval vì bản nháp {err_part} "
            "(đang bật only_if_checks_ok để tiết kiệm RPD; bạn vẫn có thể bấm 'AI: Chấm G-Eval' để chấm thủ công)."
        )
        _add_flag(st, reason)
        return False, reason

    try:
        check_not_cancelled(eff_cancel)
        backup_cb("judge")
        st["current_step"] = "judge"
        ws.save_state(st)
        # Bước judge tự động trong chuỗi chạy lại luôn dùng chuỗi Flash-Lite cấu hình riêng (BUG-032),
        # tránh tiêu tốn RPD của model 20 RPD/key mà người dùng khóa cho bước trích chọn/biên soạn.
        with bind_model_override(None):
            step_judge(ws, units_data, client, renderer, cfg, st)
        return True, None
    except LLMError as judge_exc:
        reason = f"Bỏ qua bước tự chấm G-Eval ({judge_exc})."
        _add_flag(st, reason)
        return False, reason


def process_file(docx_path: Path, cfg: dict, client: BaseClient, *,
                 force: bool = False, only_step: str | None = None,
                 ignore_mismatch: bool = False, restart: bool = False,
                 renderer: PromptRenderer | None = None,
                 cancel_event: threading.Event | None = None,
                 skip_suspicious: bool = False,
                 allow_suspicious: bool = False,
                 user_note: str = "",
                 model_override: str | None = None) -> dict:
    """Xử lý một file .docx (toàn bộ pipeline hoặc chỉ một bước / chạy nối tiếp từ một bước)."""
    ws = FileWorkspace(cfg.work_dir, docx_path)
    st = ws.load_state()
    if not force and not only_step and st["status"] in DONE_STATUSES:
        return {"skipped": True, "state": st}

    eff_cancel = cancel_event if cancel_event is not None else get_active_cancel_event()
    clean_note = nfc(str(user_note or "")).strip()[:1000]
    clean_model = normalize_model_override(model_override)
    ai_ver_note = _format_ai_version_note(clean_note, clean_model)
    prev_status = st.get("status")
    had_local_edits = ws.differs_from_latest_version(st)
    mutated_by_ai = False

    if renderer is None:
        renderer = PromptRenderer(cfg.prompts_dir)
    # Kiểm tra trước bước hợp lệ và điều kiện tiên quyết của chế độ chạy từ một bước
    # trước khi chạm vào state/flags để tránh làm hỏng trạng thái nếu thiếu dữ liệu đầu vào.
    valid_only_steps = (*STEPS_ORDER, "label_extract", "extract_abstract", "from_extract", "from_abstract")
    if only_step and only_step not in valid_only_steps:
        raise ValueError(f"Bước không hợp lệ: {only_step}. Chọn: {valid_only_steps}")
    if only_step in ("from_extract", "from_abstract"):
        cur_lb = nfc(str((st.get("label") or {}).get("value") or "")).strip()
        if cur_lb not in STYLES:
            target_vi = "Trích chọn" if only_step == "from_extract" else "Biên soạn"
            return {
                "skipped": True,
                "validation_error": True,
                "error": (
                    f"Chưa có nhãn phong cách hợp lệ để chạy từ bước {target_vi}. "
                    "Hãy chọn phong cách hoặc chạy AI Gán nhãn trước."
                ),
                "state": st,
            }
        if only_step == "from_abstract":
            cur_ext = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
            if not cur_ext:
                return {
                    "skipped": True,
                    "validation_error": True,
                    "error": (
                        "Chưa có Bản trích chọn để chạy từ bước Biên soạn. "
                        "Hãy chọn câu hoặc chạy bước Trích chọn trước."
                    ),
                    "state": st,
                }

    # Xóa thông báo lỗi cũ trong flags mỗi khi bắt đầu chạy lại
    old_err = st.get("error_message")
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if f != old_err
        and not f.startswith("Gọi Gemini thất bại")
        and not f.startswith("Gọi Gemini tạm nghỉ")
        and not f.startswith("Bỏ qua bước tự chấm G-Eval")
        and "UndefinedError" not in f
        and "APITimeoutError" not in f
        and "TimeoutError" not in f
        and "ReadTimeout" not in f
        and "ConnectTimeout" not in f
        and "InternalServerError" not in f
        and "RateLimitError" not in f
        and "Error:" not in f
        and "Exception:" not in f
    ]
    st["error_message"] = None
    if st.get("status") == STATUS_ERROR:
        st["status"] = STATUS_PENDING
    init_step_map = {
        "extract_abstract": "extract",
        "from_extract": "extract",
        "from_abstract": "abstract",
    }
    st["current_step"] = init_step_map.get(only_step, only_step) if only_step else "inspect"
    ws.save_state(st)
    pre_ai_backed_up = False

    def _backup_before_ai(step_label: str) -> None:
        nonlocal pre_ai_backed_up
        if pre_ai_backed_up:
            return
        pre_ai_backed_up = True
        if ws.differs_from_latest_version(st):
            ws.save_draft_version(
                st,
                source="auto:before_ai",
                note=f"Tự động lưu trước khi AI chạy lại ({step_label})",
            )

    try:
        with bind_cancel_event(eff_cancel), bind_model_override(clean_model):
            check_not_cancelled(eff_cancel)
            if only_step:
                units_data = ws.load_units()
                if only_step == "inspect" or units_data is None:
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "inspect"
                    ws.save_state(st)
                    units_data = step_inspect(ws, cfg, st)
                if only_step != "inspect":
                    susp_info = sync_suspicious_state(st, units_data, work_dir=ws.dir.parent)
                    if skip_suspicious and susp_info["blocked_auto"] and not allow_suspicious:
                        return _blocked_suspicious_result(ws, st, susp_info)
                    check_not_cancelled(eff_cancel)
                    if only_step in ("extract", "extract_abstract", "from_extract", "abstract", "from_abstract", "judge"):
                        sync_manual_label_metadata(
                            st,
                            (st.get("label") or {}).get("value", ""),
                            cfg,
                        )
                    _backup_before_ai(only_step)
                prev_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                label_changed = False
                new_label = prev_label
                judge_skipped_reason: str | None = None
                if only_step == "label":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "label"
                    ws.save_state(st)
                    step_label(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    new_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                    differs = new_label != prev_label
                    newly_marked: list[str] = []
                    if differs:
                        reason = (
                            f"Nhãn phong cách đã thay đổi từ '{prev_label}' sang '{new_label}'"
                            if prev_label
                            else f"Đã gán nhãn phong cách '{new_label}'"
                        )
                        newly_marked = _mark_stale_after(st, "label", reason=reason)
                    label_changed = bool(differs and (prev_label or newly_marked))
                elif only_step == "label_extract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "label_extract"
                    ws.save_state(st)
                    step_label_and_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    new_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                    differs = new_label != prev_label
                    label_changed = bool(differs and prev_label)
                    reason = (
                        f"Nhãn phong cách đã đổi sang '{new_label}' và Bản trích chọn vừa được AI tạo lại"
                        if label_changed
                        else "Bản trích chọn vừa được AI tạo lại"
                    )
                    _mark_stale_after(st, "extract", reason=reason)
                elif only_step == "extract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _mark_stale_after(st, "extract", reason="Bản trích chọn vừa được AI tạo lại")
                elif only_step == "extract_abstract":
                    if not (st.get("label") or {}).get("value"):
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "label"
                        ws.save_state(st)
                        step_label(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    _mark_stale_after(st, "abstract", reason="Bản trích chọn và Bản biên soạn vừa được AI tạo lại")
                elif only_step == "from_extract":
                    # Ghi đè an toàn từng bước: chỉ cập nhật state khi bước hoàn tất,
                    # xóa điểm G-Eval cũ & đánh dấu stale bước sau phòng khi lỗi/dừng giữa chừng.
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _clear_judge_state(st)
                    _mark_stale_after(st, "extract", reason="Bản trích chọn vừa được AI tạo lại")
                    ws.save_state(st)

                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    _clear_judge_state(st)
                    ws.save_state(st)

                    _, judge_skipped_reason = _run_judge_if_eligible(
                        ws,
                        units_data,
                        client,
                        renderer,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        eff_cancel=eff_cancel,
                        backup_cb=_backup_before_ai,
                        force_check=True,
                    )
                elif only_step == "from_abstract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _clear_judge_state(st)
                    ws.save_state(st)

                    _, judge_skipped_reason = _run_judge_if_eligible(
                        ws,
                        units_data,
                        client,
                        renderer,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        eff_cancel=eff_cancel,
                        backup_cb=_backup_before_ai,
                        force_check=True,
                    )
                elif only_step == "abstract":
                    if not st["label"]["value"]:
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "label"
                        ws.save_state(st)
                        step_label(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    if not st["extract"]["text"]:
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "extract"
                        ws.save_state(st)
                        step_extract(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _mark_stale_after(st, "abstract", reason="Bản biên soạn vừa được AI viết lại")
                elif only_step == "judge":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "judge"
                    ws.save_state(st)
                    step_judge(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _mark_stale_after(st, "judge")
                else:
                    _mark_stale_after(st, only_step)
                if (st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text"):
                    finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
                st["current_step"] = None
                if only_step != "inspect":
                    ws.save_draft_version(st, source=f"ai:{only_step}", note=ai_ver_note)
                ws.save_state(st)
                res_out: dict = {"skipped": False, "state": st}
                if judge_skipped_reason:
                    res_out["judge_skipped_reason"] = judge_skipped_reason
                if only_step in ("label", "label_extract"):
                    res_out.update({
                        "label_changed": label_changed,
                        "previous_label": prev_label,
                        "new_label": new_label,
                    })
                return res_out

            # Kiểm tra dấu hiệu nghi hủy TRƯỚC khi xóa state cũ (restart) hoặc gọi bất kỳ AI nào
            if skip_suspicious and not allow_suspicious and restart and ws.docx_path.exists():
                check_not_cancelled(eff_cancel)
                peek_units = inspect_docx(ws.docx_path, cfg)
                peek_susp = resolve_suspicious_status(st, peek_units, work_dir=ws.dir.parent)
                if peek_susp["blocked_auto"]:
                    ws.save_units(peek_units)
                    sync_suspicious_state(st, peek_units, work_dir=ws.dir.parent)
                    return _blocked_suspicious_result(ws, st, peek_susp)

            # Chạy toàn bộ pipeline: tự động kế thừa thông minh những bước đã làm xong đạt chuẩn,
            # chỉ gọi AI cho những bước còn thiếu hoặc cần sửa, trừ khi có yêu cầu restart từ đầu.
            if restart:
                _backup_before_ai("cả bài")
                mutated_by_ai = True
                defaults = ws.default_state()
                st["status"] = STATUS_PENDING
                st["label"] = defaults["label"]
                st["extract"] = defaults["extract"]
                st["abstract"] = defaults["abstract"]
                st["judge"] = None
                st["checks"] = None
                st["flags"] = []
                st["stale_steps"] = []
                st["stale_reason"] = None
                st["model_used"] = ""
                ws.save_state(st)

            # Tải units_data đã tách câu (nếu chưa có hoặc đang restart từ đầu thì gọi step_inspect)
            units_data = None if (restart and ws.docx_path.exists()) else ws.load_units()
            if units_data is None:
                check_not_cancelled(eff_cancel)
                st["current_step"] = "inspect"
                ws.save_state(st)
                units_data = step_inspect(ws, cfg, st)

            susp_info = sync_suspicious_state(st, units_data, work_dir=ws.dir.parent)
            if skip_suspicious and susp_info["blocked_auto"] and not allow_suspicious:
                return _blocked_suspicious_result(ws, st, susp_info)

            if (
                units_data.get("filename_mismatch")
                and cfg.get("layout", {}).get("on_mismatch", "stop") == "stop"
                and not ignore_mismatch
            ):
                st["status"] = STATUS_PENDING
                st["current_step"] = None
                ws.save_state(st)
                return {"skipped": False, "state": st}

            ran_ai = False

            # Kiểm tra trạng thái hiện có của Bước 1 (label) và Bước 2 (extract)
            has_valid_label = bool(
                (st.get("label") or {}).get("value") in STYLES
                and (st.get("label") or {}).get("confidence")
            )
            prev_ext_text = (st.get("extract") or {}).get("text", "")
            prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
            prev_ext_words = (st.get("extract") or {}).get("words", 0)
            has_valid_extract = False
            if prev_ext_text and prev_ext_sels and prev_ext_words > 0:
                chk_prev = run_checks(
                    units_data,
                    (st.get("label") or {}).get("value") or STYLES[0],
                    prev_ext_text,
                    "ok.",
                    cfg,
                    suspicious_decision=st.get("suspicious_decision"),
                    suspicious_note=st.get("suspicious_note"),
                    work_dir=ws.dir.parent,
                    exclude_stem=ws.stem,
                )
                has_valid_extract = len(chk_prev.of(level="error", target="extract")) == 0

            need_label = restart or not has_valid_label
            need_extract = restart or not has_valid_extract

            from .llm import GeminiClient
            can_combine_le = bool(cfg.get("combine_label_extract", False))
            can_parallel_le = bool(
                not can_combine_le
                and cfg.get("parallel_label_extract", True)
                and (isinstance(client, GeminiClient) or getattr(client, "supports_parallel_steps", False))
            )

            if need_label and need_extract and can_combine_le:
                # Gộp Bước 1 & 2 thành 1 lượt gọi AI duy nhất để tiết kiệm 33% RPD non-lite & giảm rủi ro QPS
                check_not_cancelled(eff_cancel)
                _backup_before_ai("label_extract")
                st["label"] = {}
                st["extract"] = {}
                mutated_by_ai = True
                st["current_step"] = "label_extract"
                ws.save_state(st)
                step_label_and_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                ran_ai = True
                has_valid_label = bool(
                    (st.get("label") or {}).get("value") in STYLES
                    and (st.get("label") or {}).get("confidence")
                )
                prev_ext_text = (st.get("extract") or {}).get("text", "")
                prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                prev_ext_words = (st.get("extract") or {}).get("words", 0)
                has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)
            elif need_label and need_extract and can_parallel_le:
                # Bước 1 & 2 độc lập nhau -> chạy song song để rút ngắn gần một nửa thời gian chờ
                check_not_cancelled(eff_cancel)
                _backup_before_ai("label_extract")
                st["label"] = {}
                st["extract"] = {}
                mutated_by_ai = True
                st["current_step"] = "label_extract"
                ws.save_state(st)
                _run_label_and_extract_parallel(
                    ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st,
                    eff_cancel,
                    user_note=clean_note,
                    model_override=clean_model,
                )
                ran_ai = True
                has_valid_label = bool(
                    (st.get("label") or {}).get("value") in STYLES
                    and (st.get("label") or {}).get("confidence")
                )
                prev_ext_text = (st.get("extract") or {}).get("text", "")
                prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                prev_ext_words = (st.get("extract") or {}).get("words", 0)
                has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)
            else:
                # Bước 1: Gán nhãn phong cách chức năng (label)
                if need_label:
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("label")
                    st["label"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                    mutated_by_ai = True
                    st["current_step"] = "label"
                    ws.save_state(st)
                    step_label(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    ran_ai = True
                    has_valid_label = bool(
                        (st.get("label") or {}).get("value") in STYLES
                        and (st.get("label") or {}).get("confidence")
                    )

                # Bước 2: Trích chọn câu (extract)
                # 100% hoàn thành nghĩa là: có text, selections hợp lệ, words > 0, và không có lỗi error
                if need_extract:
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("extract")
                    st["extract"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                    mutated_by_ai = True
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    ran_ai = True
                    prev_ext_text = (st.get("extract") or {}).get("text", "")
                    prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                    prev_ext_words = (st.get("extract") or {}).get("words", 0)
                    has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)

            # Bước 3: Biên soạn tóm tắt (abstract)
            # 100% hoàn thành nghĩa là: có text, words > 0, và chk_abs.ok
            prev_abs_text = (st.get("abstract") or {}).get("text", "")
            prev_abs_words = (st.get("abstract") or {}).get("words", 0)
            has_valid_abstract = False
            abstract_regenerated = False
            if prev_abs_text and prev_abs_words > 0 and has_valid_label and has_valid_extract:
                chk_abs = run_checks(
                    units_data,
                    st["label"]["value"],
                    st["extract"]["text"],
                    prev_abs_text,
                    cfg,
                    suspicious_decision=st.get("suspicious_decision"),
                    suspicious_note=st.get("suspicious_note"),
                    work_dir=ws.dir.parent,
                    exclude_stem=ws.stem,
                )
                has_valid_abstract = chk_abs.ok
                if not has_valid_abstract:
                    # Nếu abstract cũ có lỗi cơ học, gửi lỗi cũ để AI sửa
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("abstract")
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    fb = retry_feedback(chk_abs, cfg, target="abstract")
                    err_list = fb or [i.message for i in chk_abs.errors]
                    _generate_abstract_loop(
                        ws, units_data, client, renderer, cfg, st,
                        extra_errors=err_list,
                        user_note=clean_note,
                    )
                    _clear_judge_state(st)
                    mutated_by_ai = True
                    ran_ai = True
                    abstract_regenerated = True
                else:
                    st["checks"] = chk_abs.to_dict()
            else:
                check_not_cancelled(eff_cancel)
                _backup_before_ai("abstract")
                st["abstract"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                _clear_judge_state(st)
                mutated_by_ai = True
                st["current_step"] = "abstract"
                ws.save_state(st)
                step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                ran_ai = True
                abstract_regenerated = True

            # Bước 4: Tự chấm G-Eval (nếu được bật, chưa có điểm và đạt ngưỡng kiểm tra cơ học khi bật gatekeeper)
            judge_skipped_reason: str | None = None
            if restart or abstract_regenerated or not st.get("judge"):
                ran_judge, judge_skipped_reason = _run_judge_if_eligible(
                    ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st,
                    ignore_mismatch=ignore_mismatch,
                    eff_cancel=eff_cancel,
                    backup_cb=_backup_before_ai,
                    force_check=abstract_regenerated,
                )
                if ran_judge:
                    mutated_by_ai = True
                    ran_ai = True

            finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
            st["current_step"] = None
            if ran_ai or ws.differs_from_latest_version(st):
                ws.save_draft_version(st, source="ai:pipeline", note=ai_ver_note)
            ws.save_state(st)
            res_full: dict = {"skipped": False, "state": st}
            if judge_skipped_reason:
                res_full["judge_skipped_reason"] = judge_skipped_reason
            return res_full
    except LLMCancelledError:
        st["current_step"] = None
        st["error_message"] = None
        if not mutated_by_ai and not had_local_edits and prev_status in (STATUS_APPROVED, STATUS_EXPORTED):
            st["status"] = prev_status
        elif (st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text"):
            u_cur = ws.load_units()
            if u_cur:
                finalize_status(u_cur, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
            else:
                st["status"] = STATUS_PENDING
        else:
            st["status"] = STATUS_PENDING
        ws.save_state(st)
        return {"skipped": False, "cancelled": True, "state": st}
    except (DocxError, LLMError) as exc:
        failed_step = st.get("current_step")
        st["status"] = STATUS_PENDING if isinstance(exc, DocxError) else STATUS_ERROR
        st["current_step"] = None
        st["error_message"] = str(exc)
        _add_flag(st, str(exc))
        ws.save_state(st)
        res_err: dict = {"skipped": False, "state": st, "error": str(exc)}
        if failed_step:
            res_err["failed_step"] = failed_step
        if isinstance(exc, LLMAllModelsOutageError):
            res_err["all_models_outage"] = True
            res_err["outage_retry_after_s"] = float(getattr(exc, "retry_after_s", 0.0) or 0.0)
            res_err["outage_models"] = list(getattr(exc, "outage_models", []) or [])
        return res_err
    except Exception as exc:  # noqa: BLE001
        st["status"] = STATUS_ERROR
        st["current_step"] = None
        st["error_message"] = f"{type(exc).__name__}: {exc}"
        _add_flag(st, st["error_message"])
        ws.save_state(st)
        return {"skipped": False, "state": st, "error": st["error_message"]}
