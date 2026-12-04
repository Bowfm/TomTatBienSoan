"""Phân vai & chính sách theo từng tài khoản Proxy Web (`openai_compat.endpoint_policies`, BUG-123).

Cho phép khai thác song song các tài khoản không chạy được model chính qua HTTP Proxy
(ví dụ tài khoản Google Workspace for Education `.edu` bị Google chặn `inner[49]=40` bằng
`BardErrorInfo 1061` đối với `gemini-deeper-analysis`) cùng với cụm tài khoản Google AI Pro:
- `full` (mặc định): chạy mọi bước, mọi model.
- `extract_helper` (khuyên dùng cho `.edu`): bỏ qua model chính (`disabled_models`), chỉ nhận
  `label`, `extract`, `label_extract`, `judge` bằng model dự phòng (vd `gemini-everyday-help` mức `high`),
  ưu tiên gánh các bước này khi đang rảnh (`prefer_for_allowed_steps=true`) để giữ **100% `abstract`**
  trên `gemini-deeper-analysis` và tiết kiệm quota Pro.
- `judge_only` (chuyên chấm G-Eval bằng TK `.edu`): bỏ qua model dùng cờ `40` (`disabled_models`),
  CHỈ nhận bước `judge` và giữ **độc quyền** bước `judge` (`exclusive_for_allowed_steps=true`)
  để 100% G-Eval chạy riêng trên TK `.edu` và tuyệt đối không đốt quota các tài khoản Pro.
- `fallback_all`: bỏ qua model chính, nhận mọi bước (kể cả `abstract`) bằng model dự phòng khi các
  tài khoản Pro đều đang bận để đạt tốc độ tối đa.
- `custom`: tùy chỉnh tường minh `allowed_steps`, `disabled_models`, `prefer_for_allowed_steps`,
  `exclusive_for_allowed_steps`.
"""
from __future__ import annotations

from .json_repair import _strip_model_prefix
from .locks import normalize_proxy_url

VALID_POLICY_STEPS: tuple[str, ...] = (
    "label",
    "extract",
    "label_extract",
    "abstract",
    "judge",
    "distill_rules",
)
_VALID_POLICY_STEPS_SET: frozenset[str] = frozenset(VALID_POLICY_STEPS)

EXTRACT_HELPER_STEPS: tuple[str, ...] = (
    "label",
    "extract",
    "label_extract",
    "judge",
)

JUDGE_ONLY_STEPS: tuple[str, ...] = ("judge",)

VALID_POLICY_ROLES: tuple[str, ...] = (
    "full",
    "extract_helper",
    "judge_only",
    "fallback_all",
    "custom",
)
_VALID_POLICY_ROLES_SET: frozenset[str] = frozenset(VALID_POLICY_ROLES)

POLICY_ROLE_LABELS: dict[str, str] = {
    "full": "Đầy đủ",
    "extract_helper": "Phụ Trích chọn",
    "judge_only": "Chuyên Chấm G-Eval",
    "fallback_all": "Dự phòng toàn phần",
    "custom": "Tùy chỉnh",
}

POLICY_ROLE_BADGES: dict[str, str] = {
    "full": "",
    "extract_helper": "🎓 Trích chọn",
    "judge_only": "🎯 Chấm G-Eval",
    "fallback_all": "⚡ Dự phòng",
    "custom": "⚙️ Tùy chỉnh",
}

_STEP_NAMES_SHORT_VI: dict[str, str] = {
    "label": "Gán nhãn",
    "extract": "Trích chọn",
    "label_extract": "Nhãn+Trích chọn",
    "abstract": "Biên soạn",
    "judge": "Chấm điểm",
    "distill_rules": "Đúc kết quy tắc",
}

_TOOL40_MODEL_TOKENS: tuple[str, ...] = (
    "deeper-analysis",
    "4-neon",
    "neon",
    "code-complex",
    "4-carbon",
    "carbon",
)


def model_requires_anti_hang_tool40(model_name: str | None) -> bool:
    """Trả True nếu model Gemini Web dùng cờ `inner[49]=40` (4 Neon / 4 Carbon, dễ gặp 1061 trên `.edu`)."""
    norm = _strip_model_prefix(str(model_name or "")).strip().lower()
    if not norm:
        return False
    return any(tok in norm for tok in _TOOL40_MODEL_TOKENS)


def _clean_steps(raw: object, *, strict: bool = False) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip().lower() for p in raw.replace("\n", ",").split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(p or "").strip().lower() for p in raw if str(p or "").strip()]
    else:
        if strict:
            raise ValueError("allowed_steps phải là danh sách tên bước hợp lệ.")
        return []
    out: list[str] = []
    for s in parts:
        if s not in _VALID_POLICY_STEPS_SET:
            if strict:
                raise ValueError(
                    f"Bước '{s}' không hợp lệ (hỗ trợ: {', '.join(VALID_POLICY_STEPS)})."
                )
            continue
        if s not in out:
            out.append(s)
    return out


def _clean_models(raw: object, *, strict: bool = False) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(p or "").strip() for p in raw if str(p or "").strip()]
    else:
        if strict:
            raise ValueError("disabled_models phải là danh sách tên model hợp lệ.")
        return []
    out: list[str] = []
    seen_low: set[str] = set()
    for m in parts:
        key = _strip_model_prefix(m).lower()
        if not key or key in seen_low:
            continue
        seen_low.add(key)
        out.append(m)
    return out


def _clean_label(raw: object) -> str:
    txt = str(raw or "").strip()
    if len(txt) > 40:
        txt = txt[:40].strip()
    return txt


def normalize_endpoint_policy(
    raw: object,
    *,
    primary_model: str = "",
    strict: bool = False,
) -> dict | None:
    """Chuẩn hóa chính sách 1 endpoint Proxy; trả `None` nếu là mặc định `full` (không hạn chế)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        role_str = raw.strip().lower()
        if not role_str or role_str == "full":
            return None
        raw = {"role": role_str}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("Chính sách tài khoản Proxy phải là object (dict) hoặc tên vai trò.")
        return None

    pm = str(primary_model or "").strip()
    raw_role = str(raw.get("role") or "").strip().lower()
    if raw_role and raw_role not in _VALID_POLICY_ROLES_SET:
        if strict:
            raise ValueError(
                f"Vai trò '{raw_role}' không hợp lệ (chỉ hỗ trợ: {', '.join(VALID_POLICY_ROLES)})."
            )
        raw_role = ""

    label = _clean_label(raw.get("label"))
    has_steps_key = "allowed_steps" in raw and raw.get("allowed_steps") is not None
    has_models_key = "disabled_models" in raw and raw.get("disabled_models") is not None
    has_prefer_key = "prefer_for_allowed_steps" in raw and raw.get("prefer_for_allowed_steps") is not None
    has_exclusive_key = (
        "exclusive_for_allowed_steps" in raw and raw.get("exclusive_for_allowed_steps") is not None
    )

    explicit_steps = _clean_steps(raw.get("allowed_steps"), strict=strict) if has_steps_key else []
    explicit_models = _clean_models(raw.get("disabled_models"), strict=strict) if has_models_key else []

    if not raw_role:
        if (
            explicit_steps
            or explicit_models
            or bool(raw.get("prefer_for_allowed_steps", False))
            or bool(raw.get("exclusive_for_allowed_steps", False))
        ):
            raw_role = "custom"
        else:
            raw_role = "full"

    if raw_role == "full":
        if not label:
            return None
        return {
            "role": "full",
            "label": label,
            "allowed_steps": [],
            "disabled_models": [],
            "prefer_for_allowed_steps": False,
            "exclusive_for_allowed_steps": False,
        }

    if raw_role == "extract_helper":
        steps = explicit_steps if explicit_steps else list(EXTRACT_HELPER_STEPS)
        disabled = explicit_models if explicit_models else ([pm] if pm else [])
        prefer = bool(raw.get("prefer_for_allowed_steps")) if has_prefer_key else True
        exclusive = bool(raw.get("exclusive_for_allowed_steps")) if has_exclusive_key else False
        return {
            "role": "extract_helper",
            "label": label,
            "allowed_steps": steps,
            "disabled_models": disabled,
            "prefer_for_allowed_steps": prefer,
            "exclusive_for_allowed_steps": exclusive,
        }

    if raw_role == "judge_only":
        steps = explicit_steps if explicit_steps else list(JUDGE_ONLY_STEPS)
        disabled = (
            explicit_models
            if has_models_key
            else ([pm] if (pm and model_requires_anti_hang_tool40(pm)) else [])
        )
        prefer = bool(raw.get("prefer_for_allowed_steps")) if has_prefer_key else True
        exclusive = bool(raw.get("exclusive_for_allowed_steps")) if has_exclusive_key else True
        return {
            "role": "judge_only",
            "label": label,
            "allowed_steps": steps,
            "disabled_models": disabled,
            "prefer_for_allowed_steps": prefer,
            "exclusive_for_allowed_steps": exclusive,
        }

    if raw_role == "fallback_all":
        disabled = explicit_models if explicit_models else ([pm] if pm else [])
        prefer = bool(raw.get("prefer_for_allowed_steps")) if has_prefer_key else False
        return {
            "role": "fallback_all",
            "label": label,
            "allowed_steps": [],
            "disabled_models": disabled,
            "prefer_for_allowed_steps": prefer,
            "exclusive_for_allowed_steps": False,
        }

    # custom
    prefer = bool(raw.get("prefer_for_allowed_steps", False)) if explicit_steps else False
    exclusive = bool(raw.get("exclusive_for_allowed_steps", False)) if explicit_steps else False
    if not explicit_steps and not explicit_models and not label:
        return None
    return {
        "role": "custom",
        "label": label,
        "allowed_steps": explicit_steps,
        "disabled_models": explicit_models,
        "prefer_for_allowed_steps": prefer,
        "exclusive_for_allowed_steps": exclusive,
    }


def normalize_endpoint_policies_map(
    raw: object,
    *,
    primary_model: str = "",
    strict: bool = False,
) -> dict[str, dict]:
    """Chuẩn hóa bảng `base_url -> policy` (bỏ qua mục rỗng hoặc `full` mặc định)."""
    if not isinstance(raw, dict):
        if strict and raw is not None:
            raise ValueError("endpoint_policies phải là dictionary ánh xạ base_url -> cấu hình vai trò.")
        return {}
    out: dict[str, dict] = {}
    for raw_url, raw_pol in raw.items():
        u = normalize_proxy_url(str(raw_url or ""))
        if not u:
            continue
        norm = normalize_endpoint_policy(raw_pol, primary_model=primary_model, strict=strict)
        if norm is not None:
            out[u] = norm
    return out


def build_policy_for_role(
    role: str,
    *,
    primary_model: str = "",
    label: str = "",
    allowed_steps: object = None,
    disabled_models: object = None,
    prefer_for_allowed_steps: bool | None = None,
    exclusive_for_allowed_steps: bool | None = None,
) -> dict | None:
    """Tạo dict policy chuẩn từ tham số API (strict validation)."""
    r = str(role or "full").strip().lower()
    if r not in _VALID_POLICY_ROLES_SET:
        raise ValueError(
            f"Vai trò '{r}' không hợp lệ (chỉ hỗ trợ: {', '.join(VALID_POLICY_ROLES)})."
        )
    raw: dict = {"role": r}
    if label is not None:
        raw["label"] = str(label)
    if allowed_steps is not None:
        raw["allowed_steps"] = allowed_steps
    if disabled_models is not None:
        raw["disabled_models"] = disabled_models
    if prefer_for_allowed_steps is not None:
        raw["prefer_for_allowed_steps"] = bool(prefer_for_allowed_steps)
    if exclusive_for_allowed_steps is not None:
        raw["exclusive_for_allowed_steps"] = bool(exclusive_for_allowed_steps)
    return normalize_endpoint_policy(raw, primary_model=primary_model, strict=True)


def format_policy_summary_vi(policy: dict | None) -> str:
    """Mô tả ngắn gọn tiếng Việt cho tooltip và hộp thoại quản lý tài khoản Proxy."""
    if not policy:
        return "Đầy đủ — chạy mọi bước & mọi model"
    role = str(policy.get("role") or "full")
    steps = list(policy.get("allowed_steps") or [])
    dis = list(policy.get("disabled_models") or [])
    prefer = bool(policy.get("prefer_for_allowed_steps", False))
    exclusive = bool(policy.get("exclusive_for_allowed_steps", False))
    parts: list[str] = []
    if role == "extract_helper":
        parts.append("Phụ Trích chọn (giữ 100% Biên soạn cho TK Pro)")
    elif role == "judge_only":
        parts.append("Chuyên Chấm G-Eval (độc quyền bước judge, không tốn quota Pro)")
    elif role == "fallback_all":
        parts.append("Dự phòng toàn phần (chạy mọi bước bằng model dự phòng)")
    elif role == "full":
        parts.append("Đầy đủ — chạy mọi bước & mọi model")
    else:
        parts.append("Tùy chỉnh")
    if steps:
        names = [_STEP_NAMES_SHORT_VI.get(s, s) for s in steps]
        parts.append(f"Bước: {', '.join(names)}")
    if dis:
        parts.append(f"Bỏ qua model: {', '.join(dis)}")
    if exclusive and steps:
        parts.append("Độc quyền bước (không tràn sang TK khác)")
    elif prefer and steps:
        parts.append("Ưu tiên nhận việc khi rảnh")
    return " · ".join(parts)


def policy_to_status_fields(policy: dict | None, *, tool40_rejected: bool = False) -> dict:
    """Chuyển policy sang tập trường phẳng thống nhất cho `get_endpoints_status()` & snapshot."""
    if not isinstance(policy, dict):
        return {
            "policy_role": "full",
            "policy_label": "",
            "policy_display_name": POLICY_ROLE_LABELS["full"],
            "policy_short_badge": "",
            "policy_allowed_steps": [],
            "policy_disabled_models": [],
            "policy_prefer_for_allowed_steps": False,
            "policy_exclusive_for_allowed_steps": False,
            "policy_summary_vi": format_policy_summary_vi(None),
            "tool40_rejected": bool(tool40_rejected),
        }
    role = str(policy.get("role") or "full")
    if role not in _VALID_POLICY_ROLES_SET:
        role = "custom"
    label = _clean_label(policy.get("label"))
    steps = list(policy.get("allowed_steps") or [])
    dis = list(policy.get("disabled_models") or [])
    prefer = bool(policy.get("prefer_for_allowed_steps", False))
    exclusive = bool(policy.get("exclusive_for_allowed_steps", False)) and bool(steps)
    base_badge = POLICY_ROLE_BADGES.get(role, "")
    if label:
        if role == "extract_helper":
            short_badge = f"🎓 {label}"
        elif role == "judge_only":
            short_badge = f"🎯 {label}"
        elif role == "fallback_all":
            short_badge = f"⚡ {label}"
        elif role == "custom":
            short_badge = f"⚙️ {label}"
        else:
            short_badge = label
    else:
        short_badge = base_badge
    return {
        "policy_role": role,
        "policy_label": label,
        "policy_display_name": label or POLICY_ROLE_LABELS.get(role, "Tùy chỉnh"),
        "policy_short_badge": short_badge,
        "policy_allowed_steps": steps,
        "policy_disabled_models": dis,
        "policy_prefer_for_allowed_steps": prefer,
        "policy_exclusive_for_allowed_steps": exclusive,
        "policy_summary_vi": format_policy_summary_vi(policy),
        "tool40_rejected": bool(tool40_rejected),
    }


def list_policy_presets_meta(
    primary_model: str = "",
    fallback_models: list[str] | None = None,
    judge_model: str = "",
) -> list[dict]:
    """Danh sách mô tả các preset vai trò tài khoản Proxy phục vụ Web UI."""
    pm = str(primary_model or "").strip() or "model chính"
    fbs = [str(m).strip() for m in (fallback_models or []) if str(m or "").strip()]
    fb_txt = fbs[0] if fbs else "model dự phòng"
    jm = str(judge_model or "").strip() or fb_txt
    judge_disabled = [pm] if (primary_model and model_requires_anti_hang_tool40(primary_model)) else []
    return [
        {
            "role": "full",
            "title": "Đầy đủ (mặc định)",
            "badge": "",
            "description": f"Chạy mọi bước (kể cả Biên soạn) và dùng {pm} bình thường (dành cho tài khoản Pro).",
            "allowed_steps": [],
            "disabled_models": [],
            "prefer_for_allowed_steps": False,
            "exclusive_for_allowed_steps": False,
        },
        {
            "role": "extract_helper",
            "title": "🎓 Phụ Trích chọn (khuyên dùng cho TK Edu)",
            "badge": "🎓 Trích chọn",
            "description": (
                f"Bỏ qua {pm} (0 lỗi 1061/504), ưu tiên gánh Gán nhãn + Trích chọn & Chấm điểm bằng "
                f"{fb_txt} khi rảnh — giữ 100% Biên soạn trên {pm} và tiết kiệm quota Pro."
            ),
            "allowed_steps": list(EXTRACT_HELPER_STEPS),
            "disabled_models": [pm] if primary_model else [],
            "prefer_for_allowed_steps": True,
            "exclusive_for_allowed_steps": False,
        },
        {
            "role": "judge_only",
            "title": "🎯 Chuyên Chấm G-Eval (độc quyền cho TK Edu)",
            "badge": "🎯 Chấm G-Eval",
            "description": (
                f"CHỈ chấm G-Eval (judge) bằng {jm} — tuyệt đối không chạy Trích chọn/Biên soạn, "
                "đồng thời giữ độc quyền bước G-Eval để 0 lượt nào bị tràn sang tốn quota TK Pro."
            ),
            "allowed_steps": list(JUDGE_ONLY_STEPS),
            "disabled_models": judge_disabled,
            "prefer_for_allowed_steps": True,
            "exclusive_for_allowed_steps": True,
        },
        {
            "role": "fallback_all",
            "title": "⚡ Dự phòng toàn phần (tốc độ tối đa)",
            "badge": "⚡ Dự phòng",
            "description": (
                f"Bỏ qua {pm}, tự động phụ chạy mọi bước (cả Trích chọn lẫn Biên soạn) bằng "
                f"{fb_txt} khi các tài khoản Pro đều đang bận."
            ),
            "allowed_steps": [],
            "disabled_models": [pm] if primary_model else [],
            "prefer_for_allowed_steps": False,
            "exclusive_for_allowed_steps": False,
        },
    ]
