"""Các bước xử lý cốt lõi của pipeline: inspect, label, extract, label_extract, abstract, judge."""
from __future__ import annotations

import copy

from .. import STYLES
from ..checks import (
    estimate_rouge2,
    needs_retry,
    quality_key,
    retry_feedback,
    run_checks,
    sync_suspicious_state,
)
from ..llm import (
    BaseClient,
    LLMCancelledError,
    LLMError,
    bind_judge_all_accounts_context,
    check_not_cancelled,
    is_judge_all_accounts_context,
)
from ..memory import format_label_memory, format_style_memory
from ..models import AbstractStep, ExtractStep, FileState, JudgeStep, LabelStep, UnitsData
from ..prompts import (
    ABSTRACT_SCHEMA,
    EXTRACT_SCHEMA,
    JUDGE_SCHEMA,
    LABEL_EXTRACT_SCHEMA,
    LABEL_SCHEMA,
    PromptRenderer,
)
from ..state import (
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
from ..textutil import configure as configure_textutil, count_words, nfc
from ..units import (
    abstract_targets,
    annotated_source_text,
    assemble_extract,
    ensure_excerpt_terminal_punctuation,
    ensure_extract_headings,
    find_extract_numbered_sequence_gaps,
    find_extract_ocr_glued_noise,
    inspect_docx,
    normalize_excerpts,
    normalize_selections,
    source_text,
    source_text_for_label,
    trim_extract_selections,
    units_listing,
)
from .stale import (
    JUDGE_EXTRACT_FLAG_PREFIX,
    LABEL_REVIEW_FLAG,
    _add_flag,
    _clear_stale,
    _remove_flag,
    _snapshot_ai_label_fields,
    _sync_missing_reasoning_flag,
)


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
    """Tạo phản hồi cụ thể gửi lại cho AI khi bản trích chọn bỏ sót mục mở đầu, nhảy cóc hoặc cắt cụt đuôi chuỗi."""
    msgs: list[str] = []
    for g_item in gaps[:3]:
        if not g_item.get("severe"):
            continue
        m_open = g_item.get("missing_opening") or []
        m_mid = g_item.get("missing_internal") or []
        m_tail = g_item.get("missing_trailing") or []
        detail_parts: list[str] = []
        if m_open:
            detail_parts.append(
                f"bắt đầu từ mục {g_item['first_selected_label']} và bỏ sót mục mở đầu {', '.join(m_open[:5])}"
            )
        if m_mid:
            detail_parts.append(f"nhảy cóc bỏ sót mục {', '.join(m_mid[:5])}")
        if m_tail:
            tail_preview = ", ".join(m_tail[:6]) + ("..." if len(m_tail) > 6 else "")
            detail_parts.append(
                f"dừng sớm ở {g_item.get('last_selected_label') or g_item['first_selected_label']} "
                f"và bỏ sót các mục/khoản sau: {tail_preview}"
            )
        if detail_parts:
            msgs.append(
                "Bản trích chọn bị thiếu/đứt chuỗi mục đánh số (" + "; ".join(detail_parts) + "). "
                "Hãy chọn phủ đều các mục/khoản cốt lõi trong chuỗi (bổ sung các mục/khoản bị thiếu); "
                "nếu chọn trọn câu tất cả các mục/khoản làm vượt trần 50% từ, HÃY DÙNG `excerpts` để trích lọc "
                "nguyên văn vế ý chính ngắn gọn của TỪNG mục/khoản thay vì chỉ chọn trọn vài mục đầu rồi bỏ hết phần sau, "
                f"sao cho tổng số từ nằm gọn trong {budget['extract_target_low']}-{budget['extract_target_high']} từ "
                f"(tối đa {budget['extract_max']} từ)."
            )
    return msgs


def _format_ocr_noise_problems(ocr_hits: list[dict], *, multi_doc: bool = False) -> list[str]:
    """Tạo phản hồi cụ thể gửi lại cho AI khi bản trích chọn còn dính số trang/chú thích/tiêu đề OCR gắn liền từ."""
    if not ocr_hits:
        return []
    items = []
    for h in ocr_hits[:6]:
        prefix = f"VB {h['doc']} " if multi_doc else ""
        items.append(f"{prefix}[{h['id']}]: '{h['token']}'")
    extra = f" (+{len(ocr_hits) - 6} vị trí khác)" if len(ocr_hits) > 6 else ""
    return [
        "Bản trích chọn còn dính nhiễu số trang/số chú thích/tiêu đề đầu trang sách in OCR ("
        + "; ".join(items)
        + extra
        + "). HÃY bỏ đơn vị chỉ chứa số trang đứng lẻ hoặc DÙNG `excerpts` tách `spans` nguyên văn ngay trước và sau phần nhiễu "
        "(vd. `'87 Trải qua ... địch1.'` -> `[\"Trải qua ... địch\", \".\"]`; `'đã69 họp'` -> `[\"... đã\", \"họp ...\"]`; "
        "`'Cờ giải phóng2, cơ quan...'` -> `[\"... Cờ giải phóng\", \", cơ quan...\"]`; `'2013.79'` -> `[\"... 2013.\"]`; "
        "`'công tácKỶ YẾU...'` -> `[\"... công tác\"]`; `'Phù hợp với sựChương 2: NGHIÊN CỨU...'` -> `[\"... Phù hợp với sự\"]` "
        "— hệ thống tự ghép dính dấu câu kết/ngắt nên không bị thừa khoảng trắng) mà vẫn giữ trọn ý chính."
    ]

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
    from ..units import compute_budget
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
    exc_map, exc_warnings = normalize_excerpts(units_data, raw_sels)
    exc_map = ensure_excerpt_terminal_punctuation(units_data, sel_map, excerpts=exc_map)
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
    ocr_noise = find_extract_ocr_glued_noise(units_data, sel_map, excerpts=exc_map)
    ocr_problems = _format_ocr_noise_problems(ocr_noise, multi_doc=len(units_data["docs"]) > 1)
    repair_problems: list[str] = list(id_errors) + list(gap_problems) + list(ocr_problems)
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
    exc_trim_problem = bool(trimmed_local and exc_warnings)
    if exc_warnings and (repair_problems or exc_trim_problem):
        sample_warns = "; ".join(exc_warnings[:3])
        repair_problems.append(
            f"Một số `excerpts` bị từ chối do không khớp nguyên văn 100% với đơn vị gốc ({sample_warns}), "
            "khiến hệ thống phải lùi về giữ trọn câu gốc. Hãy chép chính xác từng ký tự nguyên văn (hoặc tách thành các span nhỏ quanh ký tự đặc biệt/nhiễu OCR)."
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
            or bool(ocr_problems)
            or exc_trim_problem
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
        # Nếu chỉ chạy sửa vì đứt thứ tự mục đánh số, dính nhiễu OCR hoặc bị cắt tỉa do từ chối excerpt
        # mà lượt sửa không cải thiện (hoặc làm hỏng ngưỡng cứng), giữ bản tốt hơn
        if (gap_problems or ocr_problems or exc_trim_problem) and n_ext >= budget["extract_min"] and n_ext <= budget["extract_max"] and text.strip() and not id_errors:
            new_ext = st.get("extract") or {}
            new_w = int(new_ext.get("words") or 0)
            new_sel = new_ext.get("selections") or {}
            new_exc = new_ext.get("excerpts") or {}
            new_gaps = [
                g for g in find_extract_numbered_sequence_gaps(units_data, new_sel, max_words=budget["extract_max"])
                if g.get("severe")
            ]
            old_severe_gaps = len([g for g in seq_gaps if g.get("severe")])
            new_ocr = find_extract_ocr_glued_noise(units_data, new_sel, excerpts=new_exc)
            new_in_hard = budget["extract_min"] <= new_w <= budget["extract_max"] and bool((new_ext.get("text") or "").strip())
            if (
                not new_in_hard
                or len(new_gaps) > old_severe_gaps
                or (ocr_problems and not gap_problems and not exc_trim_problem and len(new_ocr) >= len(ocr_noise))
                or (exc_trim_problem and not gap_problems and not ocr_problems and bool(new_ext.get("trimmed_local")))
            ):
                st["extract"] = prev_ext_snapshot
                ws.save_state(st)

def step_extract(ws: FileWorkspace, units_data: UnitsData, client: BaseClient,
                 renderer: PromptRenderer, cfg: dict, st: FileState,
                 *, initial_retry_message: str = "", user_note: str = "") -> None:
    ext_cfg = cfg["extract"]
    g_cfg = cfg["grading"]
    max_attempts = int(ext_cfg.get("max_attempts", 2))
    from ..units import compute_budget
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
        exc_map, exc_warnings = normalize_excerpts(units_data, raw_sels)
        exc_map = ensure_excerpt_terminal_punctuation(units_data, sel_map, excerpts=exc_map)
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
        ocr_noise = find_extract_ocr_glued_noise(units_data, sel_map, excerpts=exc_map)
        ocr_problems = _format_ocr_noise_problems(ocr_noise, multi_doc=len(units_data["docs"]) > 1)
        in_hard = (
            g_cfg["compress_min"] <= ratio <= g_cfg["compress_max"]
            and r2_est >= r2_min
            and not id_errors
        )
        exc_trim_problem = bool(trimmed_local and exc_warnings)
        dist = (
            abs(ratio - ext_cfg["target"])
            + (0 if in_hard else 10)
            + (2.0 * len(gap_problems))
            + (1.0 * len(ocr_noise))
            + (0.5 if exc_trim_problem else 0.0)
            - (r2_est / 1000.0)
        )
        if dist < best_dist:
            best = candidate
            best_dist = dist
            best_missing_reasoning = bool(getattr(res, "missing_reasoning", False))

        # Chỉ thử lại khi vi phạm ngưỡng CỨNG, đứt thứ tự đề mục đánh số nghiêm trọng, dính nhiễu OCR gắn liền từ,
        # hoặc bị cắt tỉa cục bộ do excerpts bị từ chối không khớp nguyên văn
        problems = list(id_errors) + list(gap_problems) + list(ocr_problems)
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
        if exc_warnings and (problems or exc_trim_problem):
            sample_warns = "; ".join(exc_warnings[:3])
            problems.append(
                f"Một số `excerpts` bị từ chối do không khớp nguyên văn 100% với đơn vị gốc ({sample_warns}), "
                "khiến hệ thống phải lùi về giữ trọn câu gốc. Hãy chép chính xác từng ký tự nguyên văn (hoặc tách thành các span nhỏ quanh ký tự đặc biệt/nhiễu OCR)."
            )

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
    from ..checks import clean_abstract_text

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
            extract_selections=(st.get("extract") or {}).get("selections"),
            extract_excerpts=(st.get("extract") or {}).get("excerpts"),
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

def _judge_quality_rank(j: dict) -> tuple[int, float, float]:
    """Khóa so sánh chất lượng kết quả G-Eval (lớn hơn = tốt hơn)."""
    ext_ok_int = 0 if j.get("extract_ok") is False else 1
    return (ext_ok_int, float(j.get("average", 0.0)), float(j.get("consistency", 0.0)))


JUDGE_STOPPED_FLAG = "Bỏ qua bước tự chấm G-Eval (đã dừng thủ công)."
JUDGE_REWRITE_STOPPED_FLAG = (
    "Đã dừng thủ công trong lúc tự sửa lại theo góp ý G-Eval (giữ bản nháp vòng 1)."
)
JUDGE_REWRITE_REJECTED_PREFIX = "Bản tự sửa lại theo góp ý G-Eval bị loại"


def _strip_judge_flags(st: FileState) -> None:
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if not str(f).startswith("Điểm G-Eval tự chấm (")
        and not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
        and not str(f).startswith("Đã dừng thủ công trong lúc tự sửa lại theo góp ý G-Eval")
        and not str(f).startswith(JUDGE_REWRITE_REJECTED_PREFIX)
        and not str(f).startswith("Độ nhất quán G-Eval (")
        and not str(f).startswith("G-Eval phát hiện Bản trích chọn")
    ]


def _sync_judge_flags(st: FileState, min_avg: float, min_cons: float) -> None:
    _strip_judge_flags(st)
    j = st.get("judge") or {}
    if float(j.get("average", 5.0)) < min_avg:
        _add_flag(st, f"Điểm G-Eval tự chấm ({j.get('average')}) thấp hơn ngưỡng {min_avg}.")
    if float(j.get("consistency", 5.0)) < min_cons:
        _add_flag(
            st,
            f"Độ nhất quán G-Eval ({j.get('consistency')}) thấp hơn ngưỡng {min_cons} — cần rà soát nguy cơ lệch nghĩa bản gốc.",
        )
    if j.get("extract_ok") is False:
        ext_msg = nfc(str(j.get("extract_issue") or "")).strip()
        suffix = f": {ext_msg}" if ext_msg else "."
        _add_flag(st, f"{JUDGE_EXTRACT_FLAG_PREFIX}{suffix}")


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
    # BUG-145: Chốt trạng thái động `allow_all_accounts` ngay trước MỖI lượt gọi `judge`
    # (cả vòng 1 lẫn vòng 2 sau tự sửa, và hoàn toàn ngoài mọi `_pool_lock`) để không đảo thứ tự lock
    # mà vẫn phản ánh tức thì nếu TK Edu vừa rơi vào cooldown giữa chừng.
    with bind_judge_all_accounts_context(is_judge_all_accounts_context()):
        res = client.generate_json(
            "judge",
            renderer.system(),
            prompt,
            JUDGE_SCHEMA,
            log_dir=ws.logs_dir,
            attempt=1,
            context={"data": units_data},
        )
    # BUG-128: Phòng thủ chiều sâu — tuyệt đối không lưu điểm G-Eval mất Thinking
    # (và không kích hoạt rewrite_once_if_below trên kết quả 0-Thinking).
    if getattr(res, "missing_reasoning", False):
        raise LLMError(
            str(getattr(res, "missing_reasoning_warning", "") or "").strip()
            or f"Kết quả chấm G-Eval từ '{res.model}' bị mất pha suy luận (Thinking) nên không được chấp nhận."
        )
    d = res.data
    scores = [
        round(max(1.0, min(5.0, float(d.get(k, 1.0)))), 2)
        for k in ("relevance", "coherence", "consistency", "fluency")
    ]
    avg = round(sum(scores) / 4.0, 2)
    issues = [nfc(x).strip() for x in (d.get("issues") or []) if str(x).strip()]
    raw_ext_ok = d.get("extract_ok", True)
    extract_ok = True if raw_ext_ok is None else bool(raw_ext_ok)
    extract_issue = nfc(str(d.get("extract_issue") or "")).strip() if not extract_ok else ""
    st["judge"] = {
        "relevance": scores[0],
        "coherence": scores[1],
        "consistency": scores[2],
        "fluency": scores[3],
        "average": avg,
        "issues": issues,
        "summary": nfc(d.get("summary", "")).strip(),
        "extract_ok": extract_ok,
        "extract_issue": extract_issue,
        "rewritten": False,
        "model_used": res.model,
    }
    min_avg = float(j_cfg.get("min_average", 4.25))
    min_cons = float(j_cfg.get("min_consistency", 4.25))
    needs_auto_rewrite = (
        avg < min_avg
        or scores[2] < min_cons
        or (extract_ok is False)
    )
    rewrite_rejected_note: str | None = None
    if allow_rewrite and j_cfg.get("rewrite_once_if_below", False) and needs_auto_rewrite:
        old_ext = copy.deepcopy(st["extract"])
        old_abs = copy.deepcopy(st["abstract"])
        old_chk = copy.deepcopy(st.get("checks"))
        old_judge = copy.deepcopy(st["judge"])
        old_n_err = int((old_chk or {}).get("n_errors", 0))
        fb = list(issues) or [f"Điểm G-Eval trung bình {avg} < {min_avg}: {st['judge']['summary']}"]
        rewritten_ready = False
        try:
            if extract_ok is False:
                ext_repair_cfg = copy.deepcopy(cfg)
                ext_repair_cfg.setdefault("extract", {})["max_attempts"] = 1
                ext_hint = extract_issue or (
                    "Bản trích chọn bỏ sót điều/khoản hoặc ý trọng tâm của văn bản gốc; "
                    "hãy dùng `excerpts` trích lọc ngắn gọn từng khoản/mục để phủ đều toàn bài trong trần 50% từ."
                )
                step_extract(
                    ws,
                    units_data,
                    client,
                    renderer,
                    ext_repair_cfg,
                    st,
                    initial_retry_message=f"- [G-Eval góp ý Bản trích chọn] {ext_hint}",
                )
                # Xác nhận bản trích chọn mới không vi phạm lỗi cơ học nghiêm trọng trước khi biên soạn lại
                ext_chk = run_checks(
                    units_data,
                    style,
                    (st.get("extract") or {}).get("text", ""),
                    "ok.",
                    cfg,
                    suspicious_decision=st.get("suspicious_decision"),
                    suspicious_note=st.get("suspicious_note"),
                    work_dir=ws.dir.parent,
                    exclude_stem=ws.stem,
                    extract_selections=(st.get("extract") or {}).get("selections"),
                    extract_excerpts=(st.get("extract") or {}).get("excerpts"),
                )
                if ext_chk.of(level="error", target="extract"):
                    st["extract"] = old_ext
                else:
                    fb.insert(0, f"Bản trích chọn đã được bổ sung đầy đủ hơn ({ext_hint}); hãy biên soạn lại đồng bộ đủ các ý mới.")

            _generate_abstract_loop(
                ws, units_data, client, renderer, cfg, st,
                extra_errors=[f"[G-Eval góp ý] {x}" for x in fb],
                max_attempts=1,
            )
            new_chk = st.get("checks") or {}
            new_n_err = int(new_chk.get("n_errors", 0))
            if new_n_err > old_n_err:
                st["extract"] = old_ext
                st["abstract"] = old_abs
                st["checks"] = old_chk
                st["judge"] = old_judge
                rewrite_rejected_note = (
                    f"{JUDGE_REWRITE_REJECTED_PREFIX} do còn {new_n_err} lỗi cơ học "
                    "(giữ nguyên bản nháp vòng 1 và điểm G-Eval cũ)."
                )
            else:
                rewritten_ready = True
                step_judge(ws, units_data, client, renderer, cfg, st, allow_rewrite=False)
                if _judge_quality_rank(st["judge"]) < _judge_quality_rank(old_judge):
                    st["extract"] = old_ext
                    st["abstract"] = old_abs
                    st["checks"] = old_chk
                    st["judge"] = old_judge
                else:
                    st["judge"]["rewritten"] = True
                    _sync_judge_flags(st, min_avg, min_cons)
                    _clear_stale(st, "judge")
                    ws.save_state(st)
                    return
        except LLMCancelledError:
            # BUG-128 / BUG-147:
            # - Nếu dừng trước khi bản sửa vòng 2 hoàn tất: hoàn tác sạch về bản nháp vòng 1 + giữ điểm vòng 1.
            # - Nếu bản sửa vòng 2 đã hoàn tất & đạt kiểm tra cơ học (`rewritten_ready=True`) và chỉ bị dừng
            #   ở lượt chấm lại G-Eval vòng 2: giữ bản biên soạn mới, xóa điểm G-Eval cũ để tự vào chấm bù G-Eval.
            if rewritten_ready:
                st["judge"] = None
                _strip_judge_flags(st)
                _add_flag(
                    st,
                    "Bỏ qua bước tự chấm G-Eval sau khi tự sửa lại bản biên soạn (đã dừng thủ công) "
                    "— đã xóa điểm cũ để chờ chấm bù G-Eval.",
                )
                _clear_stale(st, "judge")
                ws.save_state(st)
                raise
            st["extract"] = old_ext
            st["abstract"] = old_abs
            st["checks"] = old_chk
            st["judge"] = old_judge
            _sync_judge_flags(st, min_avg, min_cons)
            _add_flag(st, JUDGE_REWRITE_STOPPED_FLAG)
            _clear_stale(st, "judge")
            ws.save_state(st)
            raise
        except LLMError as rejudge_exc:
            if rewritten_ready:
                # BUG-147: Bản biên soạn tự sửa vòng 2 đã hoàn tất & đạt kiểm tra cơ học
                # nhưng lượt chấm lại G-Eval gặp lỗi (tài khoản chấm G-Eval lỗi/từ chối/quá hạn/cooldown).
                # Giữ bản biên soạn mới, xóa `st["judge"] = None` cùng các cờ điểm cũ để không hiển thị
                # nhầm điểm G-Eval cũ và tự động đưa bài vào danh sách chấm bù G-Eval.
                st["judge"] = None
                _strip_judge_flags(st)
                _add_flag(
                    st,
                    f"Bỏ qua bước tự chấm G-Eval sau khi tự sửa lại bản biên soạn ({rejudge_exc}) "
                    "— đã xóa điểm cũ để chờ chấm bù G-Eval.",
                )
                _clear_stale(st, "judge")
                ws.save_state(st)
                return
            st["extract"] = old_ext
            st["abstract"] = old_abs
            st["checks"] = old_chk
            st["judge"] = old_judge

    _sync_judge_flags(st, min_avg, min_cons)
    if rewrite_rejected_note:
        _add_flag(st, rewrite_rejected_note)
    _clear_stale(st, "judge")
    ws.save_state(st)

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
        extract_selections=(st.get("extract") or {}).get("selections"),
        extract_excerpts=(st.get("extract") or {}).get("excerpts"),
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
