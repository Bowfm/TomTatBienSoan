"""Quản lý cờ trạng thái, đồ thị phụ thuộc bước cũ (stale_steps) và đồng bộ nhãn sửa thủ công."""
from __future__ import annotations

import copy

from .. import STYLES
from ..llm import normalize_model_override
from ..textutil import nfc

STEPS_ORDER = ("inspect", "label", "extract", "abstract", "judge")
STALE_DEPENDENTS: dict[str, tuple[str, ...]] = {
    "inspect": ("extract", "abstract", "judge"),
    "label": ("abstract", "judge"),
    "extract": ("abstract", "judge"),
    "abstract": ("judge",),
    "judge": (),
}
LABEL_REVIEW_FLAG = "Cần xem kỹ nhãn phong cách (mức chắc chắn thấp/trung bình hoặc lệch đa số)."
JUDGE_EXTRACT_FLAG_PREFIX = "G-Eval phát hiện Bản trích chọn chưa đạt"


def expand_truncated_judge_extract_flags(st: dict | None) -> list[str]:
    """Khôi phục nội dung đầy đủ cho cờ `G-Eval phát hiện Bản trích chọn chưa đạt` từng bị cắt `[:220]` ở state cũ."""
    if not isinstance(st, dict):
        return []
    flags = [str(f) for f in (st.get("flags") or [])]
    j = st.get("judge") or {}
    if not flags or not isinstance(j, dict) or j.get("extract_ok") is not False:
        return flags
    full_msg = nfc(str(j.get("extract_issue") or "")).strip()
    if not full_msg:
        return flags
    colon_prefix = f"{JUDGE_EXTRACT_FLAG_PREFIX}: "
    out: list[str] = []
    for f in flags:
        f_nfc = nfc(f)
        if f_nfc.startswith(colon_prefix):
            part = f_nfc[len(colon_prefix):]
            if part and len(full_msg) > len(part) and full_msg.startswith(part):
                out.append(f"{colon_prefix}{full_msg}")
                continue
        out.append(f)
    return out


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


def needs_abstract_rerun(st: dict | None) -> bool:
    """Trả True nếu file đang có cờ stale cần chạy lại bước Biên soạn (đổi phong cách / sửa Bản trích chọn)."""
    if not isinstance(st, dict):
        return False
    stale = st.get("stale_steps") or []
    return "abstract" in stale


def is_stale_abstract_only(st: dict | None) -> bool:
    """Trả True khi file chỉ cần chạy lại từ Biên soạn (`abstract` stale, `extract` không stale)
    và đã sẵn có nhãn phong cách hợp lệ cùng Bản trích chọn không rỗng."""
    if not isinstance(st, dict):
        return False
    stale = set(st.get("stale_steps") or [])
    if "abstract" not in stale or "extract" in stale:
        return False
    cur_lb = nfc(str((st.get("label") or {}).get("value") or "")).strip()
    cur_ext = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
    return cur_lb in STYLES and bool(cur_ext)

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
