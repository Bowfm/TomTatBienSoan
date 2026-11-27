"""OpenAICompatClient — gọi endpoint chuẩn OpenAI (/chat/completions) như gemini-web-to-api.

Thiết kế tương thích hoàn toàn với giao diện `BaseClient.generate_json(...)` của TomTatBienSoan:
- Không cần gói `openai`: dùng trực tiếp `requests` đã có trong `.venv`.
- Bù đắp JSON mode dạng best-effort của Gemini Web bằng bộ trích xuất JSON bền bỉ, kiểm tra
  hợp đồng schema cục bộ (required keys, enum phong cách, kiểu trường) và tự thử lại có hướng dẫn sửa.
- Phát hiện hạ cấp model âm thầm (`requested_model` vs `model`) với xử lý thông minh cho alias
  như `gemini-pro` / `gemini-advanced` và hỗ trợ khóa cứng `strict_model`.
- Giãn nhịp an toàn (`min_interval_s` + `jitter_s`), hỗ trợ hủy giữa chừng (`cancel_ev`) và
  ghi log đầy đủ tương thích hộp thoại Xem log AI (`modals.js`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import random
import re
import threading
import time
from urllib.parse import urlparse

import requests

from ..config import get_openai_compat_config
from ..textutil import nfc
from .base import (
    BaseClient,
    LLMCancelledError,
    LLMError,
    LLMResult,
    _is_connection_error,
    _is_timeout_error,
    _parse_json,
    _status_of,
    check_not_cancelled,
    get_active_cancel_event,
    get_active_model_override,
    normalize_model_override,
    sleep_with_cancel,
    write_log,
)

_CITE_ARTIFACT_RE = re.compile(r"\[cite(?:_start|_end|:\s*[\d,\s-]+)\]", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_PRO_CATEGORY_ALIASES = frozenset({"gemini-pro", "gemini-advanced"})
_LOWER_TIER_TOKEN_RE = re.compile(
    r"(?:^|[-_.\s/])(?:flash|lite|nano|mini)(?:$|[-_.\s/])",
    re.IGNORECASE,
)
_CANNED_REFUSAL_PATTERNS = (
    # Mẫu từ chối tiếng Việt cố định của Gemini Web (đã ghi nhận thực tế trong log S100089, S100084, S100157)
    "tôi chỉ là một mô hình ngôn ngữ",
    "tôi chỉ là một công nghệ trí tuệ nhân tạo",
    "tôi chỉ là một ai dựa trên văn bản",
    "tôi chỉ là một trợ lý ai",
    "tôi là một mô hình ngôn ngữ lớn",
    "tôi là một mô hình ngôn ngữ nên không",
    "là một mô hình ngôn ngữ, tôi không",
    "tôi không được thiết kế để",
    "tôi không được lập trình để làm điều đó",
    "tôi không được lập trình để hỗ trợ",
    "tôi không được lập trình để giúp",
    "tôi không thể giúp bạn việc đó",
    "tôi không thể giúp bạn với yêu cầu",
    "tôi không thể trợ giúp về điều đó",
    "tôi không thể hỗ trợ yêu cầu này",
    "tôi không thể hỗ trợ về điều đó",
    "tôi không thể đáp ứng yêu cầu này",
    "tôi không thể đáp ứng yêu cầu đó",
    "tôi không thể thực hiện yêu cầu này",
    "tôi không thể thực hiện yêu cầu đó",
    "tôi không có khả năng hiểu cũng như trả lời yêu cầu đó",
    "nằm ngoài khả năng của tôi",
    "nằm ngoài khả năng tôi được lập trình",
    "nằm ngoài khả năng được lập trình",
    "tôi chỉ có thể tạo văn bản",
    "tôi chỉ có thể tạo ra văn bản",
    # Mẫu từ chối tiếng Anh cố định của Gemini Web
    "i'm just a language model",
    "i am just a language model",
    "i'm a text-based ai",
    "i am a text-based ai",
    "i'm not programmed to",
    "i am not programmed to",
    "i'm not designed to",
    "i am not designed to",
    "outside what i'm programmed",
    "outside what i am programmed",
    "beyond what i'm programmed",
    "beyond what i am programmed",
    "i can only generate text",
    "i can only produce text",
    "i can only create text",
    "i can't help with that",
    "i cannot help with that",
    "i can't assist with that",
    "i cannot assist with that",
    "i can't fulfill this request",
    "i cannot fulfill this request",
    "i'm unable to help with that",
    "i'm unable to assist with that",
    "outside of my capabilities",
    "outside my capabilities",
    "as a language model, i can't",
    "as a language model, i cannot",
    "as an ai language model, i can't",
    "as an ai language model, i cannot",
)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_VALID_JSON_SIMPLE_ESCAPES = frozenset(('"', "\\", "/", "b", "f", "n", "r", "t"))


def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def _proxy_label(base_url: str) -> str:
    try:
        parsed = urlparse(base_url)
        host = parsed.netloc or parsed.path or base_url
    except Exception:
        host = base_url
    return f"Proxy ({host})"


def _proxy_short_tag(base_url: str, index: int) -> str:
    try:
        parsed = urlparse(base_url)
        port_or_host = f":{parsed.port}" if parsed.port else (parsed.netloc or parsed.path or base_url)
    except Exception:
        port_or_host = base_url
    return f"TK#{index} {port_or_host}"


def _normalize_reasoning_effort(raw: object) -> str | None:
    s = str(raw or "").strip().lower()
    if not s or s in ("none", "off", "disabled", "false"):
        return None
    if s in ("minimal", "low"):
        return "low"
    if s in ("medium", "med"):
        return "medium"
    if s in ("high", "xhigh"):
        return "high"
    return None


def _is_proxy_rate_limit_error(status_code: int | None, msg: str) -> bool:
    """Nhận diện lỗi giới hạn tốc độ từ Google Web / Proxy (HTTP 429 hoặc BardErrorInfo 1155 'Too many requests')."""
    if status_code == 429:
        return True
    low = (msg or "").lower()
    return any(
        tok in low
        for tok in (
            "too many requests",
            "barderrorinfo code [13 1155]",
            "try again later. (1155)",
            "rate_limit_error",
            "rate limit exceeded",
        )
    )


def _is_proxy_deadline_error(status_code: int | None, msg: str) -> bool:
    """Nhận diện lỗi hết hạn thời gian chờ phía proxy (vd trần 5 phút `context deadline exceeded` của gemini-web-to-api)."""
    if status_code in (408, 504):
        return True
    low = (msg or "").lower()
    return any(
        tok in low
        for tok in (
            "context deadline exceeded",
            "deadline exceeded",
            "deadline_exceeded",
            "gemini stream stalled",
            "stream stalled",
            "gateway timeout",
            "request timed out",
            "timed out",
        )
    )


def _is_transient_connection_drop(exc: BaseException) -> bool:
    """Phân biệt đứt kết nối tạm thời giữa chừng (`RemoteDisconnected`, `ConnectionResetError`)
    với lỗi máy chủ Proxy chưa chạy (`ConnectionRefusedError` / `NewConnectionError`)."""
    low = str(exc or "").lower()
    if any(
        hard in low
        for hard in (
            "connection refused",
            "actively refused",
            "failed to establish a new connection",
            "newconnectionerror",
            "name or service not known",
            "getaddrinfo failed",
        )
    ):
        return False
    return any(
        soft in low
        for soft in (
            "remotedisconnected",
            "remote end closed connection",
            "connection aborted",
            "connection reset",
            "broken pipe",
            "chunkedencodingerror",
            "protocolerror",
        )
    )


def _format_inline_schema_instruction(schema: dict) -> str:
    """Tạo chỉ dẫn JSON Schema gọn đặt cuối prompt khi không gửi `response_format` tới proxy."""
    schema_json = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    req_keys = [str(k) for k in (schema.get("required") or []) if str(k)]
    req_note = f" Bắt buộc có đủ các khóa: {', '.join(req_keys)}." if req_keys else ""
    return (
        "---\n"
        "ĐỊNH DẠNG ĐẦU RA JSON (BẮT BUỘC):\n"
        "- Trả về DUY NHẤT 1 đối tượng JSON hợp lệ, KHÔNG thêm chữ giải thích ngoài JSON và KHÔNG bọc ```json.\n"
        "- Trong chuỗi JSON, ngắt đoạn bằng ký tự escape chuẩn `\\n` (1 dấu gạch chéo ngược) để JSON giải mã thành "
        "xuống dòng thực sự; TUYỆT ĐỐI KHÔNG nhân đôi thành `\\\\n`.\n"
        f"- Phải khớp đúng JSON Schema sau:{req_note}\n"
        f"{schema_json}"
    )


def _snippet(text: str, limit: int = 160) -> str:
    """Rút gọn chuỗi phản hồi thành 1 dòng ngắn gọn để hiển thị trong thông báo lỗi/log."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _is_canned_refusal(raw_text: str) -> bool:
    """Nhận diện các câu từ chối mẫu có sẵn (canned refusal) của Gemini Web.

    Chỉ khớp với phản hồi ngắn, không chứa JSON object `{...}`, trùng mẫu từ chối chuẩn
    của bộ lọc an toàn/bản quyền/chính sách phía máy chủ `gemini.google.com`.
    """
    cleaned = _CITE_ARTIFACT_RE.sub("", str(raw_text or "")).strip()
    if not cleaned or len(cleaned) > 600:
        return False
    if "{" in cleaned and "}" in cleaned:
        return False
    low = re.sub(r"\s+", " ", nfc(cleaned)).lower()
    return any(pat in low for pat in _CANNED_REFUSAL_PATTERNS)


def _escape_json_control_chars(raw: str) -> str:
    """Escape các ký tự điều khiển thô (`\\n`, `\\r`, `\\t`, `< 0x20`) nằm bên trong chuỗi JSON (lỗi hay gặp ở Gemini Web)."""
    out: list[str] = []
    in_str = False
    escaped = False
    for ch in raw:
        if in_str:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_str = True
            out.append(ch)
    return "".join(out)


def _fix_invalid_json_escapes(raw: str) -> str:
    """Sửa các chuỗi escape không hợp lệ trong string JSON (vd `\\_`, `\\*`, `\\'`) thành `\\\\` hợp lệ."""
    out: list[str] = []
    n = len(raw)
    i = 0
    in_str = False
    while i < n:
        ch = raw[i]
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = False
            out.append(ch)
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                out.append("\\\\")
                i += 1
                continue
            nxt = raw[i + 1]
            if nxt in _VALID_JSON_SIMPLE_ESCAPES:
                out.append(raw[i : i + 2])
                i += 2
                continue
            if nxt == "u" and i + 6 <= n and all(c in _HEX_DIGITS for c in raw[i + 2 : i + 6]):
                out.append(raw[i : i + 6])
                i += 6
                continue
            out.append("\\\\")
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_trailing_commas(raw: str) -> str:
    """Loại bỏ dấu phẩy thừa ngay trước `}` hoặc `]` ở ngoài chuỗi JSON."""
    out: list[str] = []
    n = len(raw)
    i = 0
    in_str = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in ("}", "]"):
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_unescaped_quotes_for_schema(raw: str, schema: dict | None) -> str | None:
    """Sửa dấu ngoặc kép `\"` chưa escape bên trong giá trị chuỗi của các khóa cấp 1 theo `schema`.

    Chỉ dùng ở tầng dự phòng cuối cùng khi `json.loads` chuẩn đã thất bại (hay xảy ra trên Gemini Web
    khi văn bản tiếng Việt chứa nhiều trích dẫn `\"...\"` và `use_response_format=false`).
    """
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return None
    all_keys = [str(k) for k in props.keys() if str(k)]
    str_keys = {
        str(k)
        for k, spec in props.items()
        if str(k) and isinstance(spec, dict) and str(spec.get("type") or "").strip().lower() == "string"
    }
    if not all_keys or not str_keys:
        return None

    key_alt = "|".join(re.escape(k) for k in sorted(all_keys, key=len, reverse=True))
    key_re = re.compile(rf'"({key_alt})"\s*:')
    close_re = re.compile(rf'\s*(?:,?\s*\}}|,\s*"(?:{key_alt})"\s*:)')

    out: list[str] = []
    n = len(raw)
    i = 0
    depth_brace = 0
    depth_bracket = 0
    in_str = False
    escaped = False

    while i < n:
        if not in_str and depth_brace == 1 and depth_bracket == 0 and raw[i] == '"':
            m = key_re.match(raw, i)
            if m:
                key_name = m.group(1)
                out.append(raw[i : m.end()])
                i = m.end()
                while i < n and raw[i] in " \t\r\n":
                    out.append(raw[i])
                    i += 1
                if key_name in str_keys and i < n and raw[i] == '"':
                    out.append('"')
                    i += 1
                    while i < n:
                        c = raw[i]
                        if c == "\\" and i + 1 < n:
                            out.append(raw[i : i + 2])
                            i += 2
                            continue
                        if c == '"':
                            if close_re.match(raw, i + 1):
                                out.append('"')
                                i += 1
                                break
                            out.append('\\"')
                            i += 1
                            continue
                        out.append(c)
                        i += 1
                continue

        ch = raw[i]
        out.append(ch)
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth_brace += 1
            elif ch == "}":
                depth_brace = max(0, depth_brace - 1)
            elif ch == "[":
                depth_bracket += 1
            elif ch == "]":
                depth_bracket = max(0, depth_bracket - 1)
        i += 1

    repaired = "".join(out)
    return repaired if repaired != raw else None


def _extract_top_level_json_objects(text: str) -> list[str]:
    """Trích danh sách các đối tượng `{...}` cân bằng ngoặc (tôn trọng chuỗi và escape).

    Nếu dấu `{` đầu tiên thuộc bản nháp bị cắt cụt giữa chừng không đóng được (vd Gemini Web
    nối JSON hoàn chỉnh ngay sau chuỗi nháp dở `{"label":...,"reason{"label":...}`), KHÔNG
    dừng bỏ cuộc mà tiếp tục quét các dấu `{` kế tiếp để cứu khối JSON hoàn chỉnh phía sau.
    """
    objs: list[str] = []
    n = len(text)
    i = 0
    unmatched_starts = 0
    while i < n:
        start = text.find("{", i)
        if start < 0:
            break
        depth = 0
        in_str = False
        escaped = False
        end = -1
        for j in range(start, n):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = j + 1
                        break
        if end < 0:
            unmatched_starts += 1
            if unmatched_starts >= 64:
                break
            i = start + 1
            continue
        objs.append(text[start:end])
        i = end
    return objs


def _unwrap_json_dict(parsed: object) -> dict | None:
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        return parsed[0]
    return None


def _try_parse_json_dict(raw_text: str, schema: dict | None = None) -> dict | None:
    """Thử giải mã chuỗi phản hồi sang JSON object `dict` qua nhiều lớp làm sạch bền bỉ.

    Khi cung cấp `schema` và văn bản có nhiều khối `{...}`, ưu tiên đối tượng đầu tiên khớp `schema`
    thay vì dừng sớm ở một khối `{...}` không liên quan trong lời dẫn.
    """
    cleaned = _CITE_ARTIFACT_RE.sub("", str(raw_text or "")).strip()
    if not cleaned:
        return None

    candidates: list[str] = [cleaned]
    for m in _CODE_FENCE_RE.finditer(cleaned):
        inner = m.group(1).strip()
        if inner and inner not in candidates:
            candidates.append(inner)

    for cand in list(candidates):
        for obj in _extract_top_level_json_objects(cand):
            if obj not in candidates:
                candidates.append(obj)
        # Dự phòng khối `{...}` ngoài cùng nhất (hữu ích khi dấu `"` chưa escape làm lệch bộ đếm ngoặc)
        first_b = cand.find("{")
        last_b = cand.rfind("}")
        if first_b >= 0 and last_b > first_b:
            span = cand[first_b : last_b + 1].strip()
            if span and span not in candidates:
                candidates.append(span)
        # Dự phòng khi đầu phản hồi dính nháp JSON cắt cụt và phần JSON thật nằm sau nhưng vẫn cần sửa nhẹ
        if last_b > 0 and isinstance(schema, dict):
            req_keys = [str(k) for k in (schema.get("required") or []) if str(k)]
            if req_keys:
                key_pat = re.compile(
                    r'\{\s*"(?:' + "|".join(re.escape(k) for k in req_keys) + r')"\s*:'
                )
                for km in key_pat.finditer(cand):
                    pos_k = km.start()
                    if 0 < pos_k < last_b:
                        tail_span = cand[pos_k : last_b + 1].strip()
                        if tail_span and tail_span not in candidates:
                            candidates.append(tail_span)

    first_parsed: dict | None = None
    for cand in candidates:
        esc_ctrl = _escape_json_control_chars(cand)
        soft_repaired = _strip_trailing_commas(_fix_invalid_json_escapes(esc_ctrl))
        variants: list[str] = [cand]
        if esc_ctrl != cand:
            variants.append(esc_ctrl)
        if soft_repaired not in variants:
            variants.append(soft_repaired)

        parsed_from_cand: dict | None = None
        for variant in variants:
            try:
                obj = _unwrap_json_dict(_parse_json(variant))
                if obj is not None:
                    parsed_from_cand = obj
                    break
            except Exception:
                continue

        if parsed_from_cand is None and schema is not None:
            q_repaired = _repair_unescaped_quotes_for_schema(soft_repaired, schema)
            if q_repaired:
                try:
                    parsed_from_cand = _unwrap_json_dict(_parse_json(q_repaired))
                except Exception:
                    parsed_from_cand = None

        if parsed_from_cand is not None:
            if schema is None:
                return parsed_from_cand
            validated, _ = _validate_and_normalize_schema(parsed_from_cand, schema)
            if validated is not None:
                return parsed_from_cand
            if first_parsed is None:
                first_parsed = parsed_from_cand

    return first_parsed


def _match_enum_value(val: object, enum_values: list) -> tuple[bool, object]:
    """Kiểm tra giá trị khớp danh sách enum (chuẩn hóa NFC và chịu sai khác chữ hoa/khoảng trắng cho str)."""
    if val in enum_values:
        return True, val
    if isinstance(val, str):
        v_norm = nfc(val).strip().lower()
        for allowed in enum_values:
            if isinstance(allowed, str) and nfc(allowed).strip().lower() == v_norm:
                return True, allowed
    return False, val


def _validate_and_normalize_schema(data: dict, schema: dict | None) -> tuple[dict | None, str | None]:
    """Kiểm tra hợp đồng JSON cục bộ theo `schema` (required keys, kiểu cơ bản và enum)."""
    if not isinstance(data, dict):
        return None, "Phản hồi JSON phải là một đối tượng (JSON object)."
    if not isinstance(schema, dict):
        return data, None

    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []

    missing = [k for k in required if k not in data or data.get(k) is None]
    if missing:
        return None, f"Thiếu trường bắt buộc: {', '.join(missing)}."

    out = dict(data)
    for key, spec in props.items():
        if key not in out or out[key] is None or not isinstance(spec, dict):
            continue
        val = out[key]
        want_type = str(spec.get("type") or "").strip().lower()

        if want_type == "string":
            if not isinstance(val, str):
                return None, f"Trường '{key}' phải là chuỗi (string)."
            if key == "abstract" and not val.strip():
                return None, "Trường 'abstract' bị rỗng."
            if isinstance(spec.get("enum"), list):
                ok_enum, matched = _match_enum_value(val, spec["enum"])
                if not ok_enum:
                    return None, f"Trường '{key}'='{val}' không thuộc danh sách cho phép {spec['enum']}."
                out[key] = matched

        elif want_type == "array":
            if not isinstance(val, list):
                return None, f"Trường '{key}' phải là danh sách (array)."
            item_spec = spec.get("items") if isinstance(spec.get("items"), dict) else None
            if item_spec and item_spec.get("type") == "object":
                item_props = item_spec.get("properties") if isinstance(item_spec.get("properties"), dict) else {}
                normalized_items = []
                for idx, item in enumerate(val):
                    if not isinstance(item, dict):
                        return None, f"Phần tử #{idx + 1} của '{key}' phải là đối tượng (object)."
                    item_copy = dict(item)
                    if "label" in item_props and isinstance(item_props["label"].get("enum"), list) and "label" in item_copy:
                        ok_e, matched_e = _match_enum_value(item_copy["label"], item_props["label"]["enum"])
                        if not ok_e:
                            return None, (
                                f"Phần tử #{idx + 1} của '{key}' có label='{item_copy['label']}' "
                                f"không hợp lệ."
                            )
                        item_copy["label"] = matched_e
                    normalized_items.append(item_copy)
                out[key] = normalized_items

        elif want_type == "number":
            if isinstance(val, bool):
                return None, f"Trường '{key}' phải là số (number)."
            if isinstance(val, str):
                try:
                    out[key] = float(val.strip().replace(",", "."))
                except ValueError:
                    return None, f"Trường '{key}'='{val}' không phải số hợp lệ."
            elif not isinstance(val, (int, float)):
                return None, f"Trường '{key}' phải là số (number)."

        elif want_type == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                return None, f"Trường '{key}' phải là số nguyên (integer)."

        elif want_type == "object":
            if not isinstance(val, dict):
                return None, f"Trường '{key}' phải là đối tượng (object)."

    return out, None


def _strip_model_prefix(name: str) -> str:
    s = str(name or "").strip().lower()
    if s.startswith("models/"):
        s = s[len("models/"):]
    return s


def _detect_model_downgrade(requested_model: str, actual_model: str) -> tuple[bool, str]:
    """Phát hiện xem phản hồi từ proxy có bị Google Web hạ cấp model âm thầm hay không.

    - `gemini-auto`: là bộ định tuyến tự động -> không coi là hạ cấp.
    - `gemini-pro` / `gemini-advanced`: alias hạng Pro -> chỉ coi là hạ cấp nếu model thực tế
      thuộc nhóm thấp hơn (`flash` / `lite` / `nano` / `mini`), còn việc phân giải sang tên Pro
      chính thức (vd `gemini-4-neon`, `gemini-3.1-pro`) được coi là hợp lệ.
    - Model phiên bản cụ thể (vd `gemini-4-neon`, `gemini-3.1-pro`, `gemini-3.6-flash`): bất kỳ
      sai lệch tên nào với `actual_model` đều bị coi là đổi/hạ cấp model.
    """
    req = _strip_model_prefix(requested_model)
    act = _strip_model_prefix(actual_model)
    if not req or not act or req == act:
        return False, ""
    if req == "gemini-auto":
        return False, ""
    if req in _PRO_CATEGORY_ALIASES:
        if _LOWER_TIER_TOKEN_RE.search(act):
            return True, (
                f"Proxy báo model yêu cầu '{requested_model}' đã bị Google Web hạ cấp âm thầm "
                f"xuống '{actual_model}'."
            )
        return False, ""
    return True, (
        f"Proxy báo model yêu cầu '{requested_model}' đã bị Google Web chuyển/hạ cấp âm thầm "
        f"sang '{actual_model}'."
    )


def _detect_missing_reasoning(
    model: str,
    reasoning_effort: str | None,
    reasoning_text: str,
) -> tuple[bool, str]:
    """Phát hiện phản hồi từ Proxy bị mất pha suy luận (Thinking) dù đang yêu cầu `medium`/`high`.

    Trên `gemini-web-to-api`, khi tài khoản chạm ngưỡng Thinking của `gemini-deeper-analysis`,
    Google Web có thể vẫn giữ nguyên tên model nhưng bỏ qua pha suy luận (trả `reasoning_content`
    rỗng và hoàn thành trong 4–10s thay vì 60–200s), làm giảm rõ rệt chất lượng trích chọn/biên soạn.
    """
    eff = _normalize_reasoning_effort(reasoning_effort)
    if eff not in ("medium", "high"):
        return False, ""
    if (reasoning_text or "").strip():
        return False, ""
    m_name = str(model or "").strip() or "model"
    return True, (
        f"Proxy trả về 0 ký tự suy luận (reasoning_text trống) cho '{m_name}' dù đang yêu cầu "
        f"reasoning_effort='{eff}' — nhiều khả năng phiên đăng nhập Gemini Web đã hết hạn (rơi về "
        "chế độ khách ẩn danh) hoặc tài khoản đã hết hạn mức Thinking / bị hạ ngầm sang chế độ Fast."
    )


def _extract_error_message(resp: requests.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("error") or "").strip()
                if msg:
                    return msg
            elif isinstance(err, str) and err.strip():
                return err.strip()
            msg = str(body.get("message") or "").strip()
            if msg:
                return msg
    except Exception:
        pass
    txt = (resp.text or "").strip()
    return txt[:400] if txt else f"HTTP {resp.status_code}"


def _extract_choice_content(body: dict) -> tuple[str, str]:
    """Trích `(content_text, reasoning_text)` từ payload OpenAI Chat Completion."""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    raw_content = msg.get("content")
    if isinstance(raw_content, list):
        parts = []
        for item in raw_content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        content = "\n".join(parts)
    else:
        content = str(raw_content or "")
    reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
    return content, reasoning


def _normalize_usage(raw_usage: object) -> dict:
    if not isinstance(raw_usage, dict):
        return {}
    prompt_tok = raw_usage.get("prompt_tokens")
    comp_tok = raw_usage.get("completion_tokens")
    total_tok = raw_usage.get("total_tokens")
    return {
        "total_input_tokens": prompt_tok,
        "total_output_tokens": comp_tok,
        "total_thought_tokens": None,
        "total_tokens": total_tok,
    }


def _is_session_expired_error(status_code: int | None, msg: str) -> bool:
    low = (msg or "").lower()
    if status_code in (401, 503) and any(
        tok in low
        for tok in (
            "no gemini models available",
            "refresh the authenticated session",
            "cookie",
            "invalid or expired",
            "client not initialized",
            "session expired",
            "signed out",
            "logged-out guest",
            "authentication failed",
        )
    ):
        return True
    if any(
        tok in low
        for tok in (
            "gemini_cookies is invalid or expired",
            "no gemini models available",
            "snlm0e not found",
            "gemini web session expired",
            "signed out (gemini_cookies",
        )
    ):
        return True
    return False


def _is_unsupported_model_error(status_code: int | None, msg: str) -> bool:
    low = (msg or "").lower()
    if status_code == 400 and any(
        tok in low for tok in ("unsupported gemini model", "ambiguous gemini model", "model")
    ):
        return True
    return False


def _probe_single_openai_endpoint(
    base_url: str,
    *,
    api_key: str,
    configured_model: str,
    hidden_set: set[str],
    timeout_s: float = 5.0,
) -> dict:
    """Kiểm tra kết nối thực tế tới 1 endpoint OpenAI-compatible bằng `GET {base_url}/models`."""
    label = _proxy_label(base_url)
    url = f"{base_url}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.monotonic()
    sess = requests.Session()
    if _is_local_url(base_url):
        sess.trust_env = False
    try:
        resp = sess.get(url, headers=headers, timeout=(min(3.0, timeout_s), timeout_s))
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if resp.status_code == 200:
            payload = resp.json() if resp.content else {}
            raw_list = payload.get("data") if isinstance(payload, dict) else []
            models: list[str] = []
            filtered_out: list[str] = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict) and item.get("id"):
                        mid = str(item["id"]).strip()
                        if not mid:
                            continue
                        if mid.lower() in hidden_set:
                            if mid not in filtered_out:
                                filtered_out.append(mid)
                            continue
                        if mid not in models:
                            models.append(mid)
            if not models:
                return {
                    "ok": False,
                    "reachable": True,
                    "base_url": base_url,
                    "label": label,
                    "configured_model": configured_model,
                    "remote_models": [],
                    "hidden_models": filtered_out,
                    "status_code": 200,
                    "latency_ms": latency_ms,
                    "error": (
                        "Proxy đang chạy nhưng danh sách model trống — nhiều khả năng Cookie Gemini Web "
                        "chưa hợp lệ hoặc đã hết hạn."
                    ),
                }
            model_matched = (
                configured_model in models
                or configured_model.lower() in {m.lower() for m in models}
                or (
                    configured_model.lower() in _PRO_CATEGORY_ALIASES
                    and any("pro" in m.lower() or "neon" in m.lower() for m in models)
                )
            )
            return {
                "ok": True,
                "reachable": True,
                "base_url": base_url,
                "label": label,
                "configured_model": configured_model,
                "model_matched": model_matched,
                "remote_models": models,
                "hidden_models": filtered_out,
                "status_code": 200,
                "latency_ms": latency_ms,
                "error": "",
            }

        err_msg = _extract_error_message(resp)
        if _is_session_expired_error(resp.status_code, err_msg):
            err_msg = f"Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi ({err_msg})."
        return {
            "ok": False,
            "reachable": True,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}: {err_msg}",
        }
    except requests.ConnectionError:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": (
                f"Không kết nối được tới máy chủ OpenAI-compatible tại {base_url}. "
                "Hãy kiểm tra dịch vụ gemini-web-to-api đã được khởi động chưa."
            ),
        }
    except requests.Timeout:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": f"Quá thời gian chờ ({timeout_s}s) khi kiểm tra {url}.",
        }
    except Exception as exc:
        return {
            "ok": False,
            "reachable": False,
            "base_url": base_url,
            "label": label,
            "configured_model": configured_model,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000)),
            "error": str(exc),
        }
    finally:
        try:
            sess.close()
        except Exception:
            pass


def probe_openai_compat(cfg: dict, timeout_s: float = 5.0) -> dict:
    """Kiểm tra kết nối thực tế tới một hoặc nhiều máy chủ OpenAI-compatible bằng `GET {base_url}/models`."""
    oc = get_openai_compat_config(cfg)
    urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    api_key = oc["api_key"]
    configured_model = oc["model"]
    hidden_set = {m.lower() for m in (oc.get("hidden_models") or []) if m}

    if not urls:
        return {
            "ok": False,
            "all_ok": False,
            "reachable": False,
            "base_url": "",
            "base_urls": [],
            "configured_model": configured_model,
            "model_matched": False,
            "remote_models": [],
            "hidden_models": [],
            "status_code": None,
            "latency_ms": 0,
            "error": "Chưa cấu hình openai_compat.base_url.",
            "partial_warning": "",
            "endpoints": [],
            "healthy_endpoints": 0,
            "total_endpoints": 0,
        }

    if len(urls) == 1:
        single = _probe_single_openai_endpoint(
            urls[0],
            api_key=api_key,
            configured_model=configured_model,
            hidden_set=hidden_set,
            timeout_s=timeout_s,
        )
        single["base_urls"] = list(urls)
        single["all_ok"] = bool(single["ok"])
        single["partial_warning"] = ""
        single["endpoints"] = [dict(single)]
        single["healthy_endpoints"] = 1 if single["ok"] else 0
        single["total_endpoints"] = 1
        return single

    with ThreadPoolExecutor(max_workers=min(8, len(urls))) as ex:
        futs = [
            ex.submit(
                _probe_single_openai_endpoint,
                u,
                api_key=api_key,
                configured_model=configured_model,
                hidden_set=hidden_set,
                timeout_s=timeout_s,
            )
            for u in urls
        ]
        endpoints = [f.result() for f in futs]

    healthy = [ep for ep in endpoints if ep.get("ok")]
    failed = [ep for ep in endpoints if not ep.get("ok")]
    all_models: list[str] = []
    hidden_out: list[str] = []
    for ep in healthy:
        for m in ep.get("remote_models") or []:
            if m not in all_models:
                all_models.append(m)
    for ep in endpoints:
        for hm in ep.get("hidden_models") or []:
            if hm not in hidden_out:
                hidden_out.append(hm)

    model_matched = bool(healthy) and all(bool(ep.get("model_matched")) for ep in healthy)
    latency_ms = max((int(ep.get("latency_ms") or 0) for ep in (healthy or endpoints)), default=0)
    err_str = ""
    partial_warn = ""
    if not healthy:
        err_str = " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
    elif failed:
        partial_warn = (
            f"{len(failed)}/{len(endpoints)} tài khoản Proxy lỗi: "
            + " | ".join(f"{ep['label']}: {ep['error']}" for ep in failed)
        )

    return {
        "ok": bool(healthy),
        "all_ok": len(healthy) == len(endpoints),
        "reachable": any(bool(ep.get("reachable")) for ep in endpoints),
        "base_url": urls[0],
        "base_urls": list(urls),
        "configured_model": configured_model,
        "model_matched": model_matched,
        "remote_models": all_models,
        "hidden_models": hidden_out,
        "status_code": 200 if healthy else (endpoints[0].get("status_code") if endpoints else None),
        "latency_ms": latency_ms,
        "error": err_str,
        "partial_warning": partial_warn,
        "endpoints": endpoints,
        "healthy_endpoints": len(healthy),
        "total_endpoints": len(endpoints),
    }


@dataclass
class _ProxyEndpointState:
    base_url: str
    label: str
    in_flight: int = 0
    active_stem: str = ""
    active_step: str = ""
    active_model: str = ""
    next_dispatch_ts: float = 0.0
    rate_limited_until: float = 0.0
    disabled_reason: str = ""
    disabled_kind: str = ""
    disabled_at: float = 0.0
    disabled_models: set[str] = field(default_factory=set)


class OpenAICompatClient(BaseClient):
    """LLM Client chuẩn OpenAI (`/chat/completions`) dành cho `gemini-web-to-api` (hỗ trợ 1 hoặc nhiều tài khoản Proxy song song)."""

    provider = "openai_compat"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self._pool_lock = threading.Lock()
        self._pool_cond = threading.Condition(self._pool_lock)
        self._pace_lock = self._pool_lock
        self._endpoints: list[_ProxyEndpointState] = []
        self._rr_cursor: int = 0
        self._next_global_dispatch_ts: float = 0.0
        self._prev_strict_model: bool | None = None
        self._prev_require_reasoning: bool | None = None
        self.sync_config(cfg)

    def sync_config(self, cfg: dict | None = None) -> None:
        if cfg is not None:
            self.cfg = cfg
        oc = get_openai_compat_config(self.cfg)
        urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
        self.base_url: str = oc["base_url"]
        self.base_urls: list[str] = urls
        self.api_key: str = oc["api_key"]
        self.model: str = oc["model"]
        self.fallback_models: list[str] = list(oc["fallback_models"])
        self.model_by_step: dict[str, str] = {
            str(k).strip(): str(v).strip()
            for k, v in (oc.get("model_by_step") or {}).items()
            if str(k).strip() and str(v or "").strip()
        }
        self.fallback_models_by_step: dict[str, list[str]] = {
            str(k).strip(): [str(m).strip() for m in v if str(m or "").strip()]
            for k, v in (oc.get("fallback_models_by_step") or {}).items()
            if str(k).strip() and isinstance(v, (list, tuple))
        }
        self.reasoning_effort_map: dict[str, str] = dict(oc.get("reasoning_effort") or {})
        self.reasoning_effort_by_model: dict[str, str | dict[str, str]] = {}
        raw_rem = oc.get("reasoning_effort_by_model")
        if isinstance(raw_rem, dict):
            for mk, mv in raw_rem.items():
                mks = _strip_model_prefix(mk)
                if not mks:
                    continue
                if isinstance(mv, str) and mv.strip():
                    self.reasoning_effort_by_model[mks] = mv.strip().lower()
                elif isinstance(mv, dict):
                    sub = {
                        str(sk).strip(): str(sv).strip().lower()
                        for sk, sv in mv.items()
                        if str(sk).strip() and sv is not None
                    }
                    if sub:
                        self.reasoning_effort_by_model[mks] = sub
        self.timeout_s: float = float(oc["timeout_s"])
        self.min_interval_s: float = float(oc["min_interval_s"])
        self.jitter_s: list[float] = list(oc["jitter_s"])
        self.max_retries: int = int(oc["max_retries"])
        self.max_deadline_retries: int = int(oc.get("max_deadline_retries", 1))
        self.backoff_base: float = float(oc["backoff_base_s"])
        self.backoff_max: float = float(oc["backoff_max_s"])
        self.use_response_format: bool = bool(oc["use_response_format"])
        self.strict_model: bool = bool(oc["strict_model"])
        self.require_reasoning: bool = bool(oc.get("require_reasoning", False))
        self.fallback_on_transient_errors: bool = bool(oc.get("fallback_on_transient_errors", True))
        self.send_system_as_user: bool = bool(oc["send_system_as_user"])
        self.temperature = oc.get("temperature")
        self.max_tokens = oc.get("max_tokens")
        self.key_label: str = _proxy_label(self.base_url)

        with self._pool_lock:
            existing_map = {ep.base_url: ep for ep in self._endpoints}
            new_eps: list[_ProxyEndpointState] = []
            for u in urls:
                if u in existing_map:
                    ep = existing_map[u]
                    if self._prev_strict_model and not self.strict_model and ep.disabled_kind == "downgrade":
                        ep.disabled_kind = ""
                        ep.disabled_reason = ""
                        ep.disabled_at = 0.0
                        ep.disabled_models.clear()
                    if self._prev_require_reasoning and not self.require_reasoning and ep.disabled_kind == "missing_reasoning":
                        ep.disabled_kind = ""
                        ep.disabled_reason = ""
                        ep.disabled_at = 0.0
                        ep.disabled_models.clear()
                    new_eps.append(ep)
                else:
                    new_eps.append(_ProxyEndpointState(base_url=u, label=_proxy_label(u)))
            self._endpoints = new_eps
            if self._endpoints:
                self._rr_cursor %= len(self._endpoints)
            else:
                self._rr_cursor = 0
            self._prev_strict_model = self.strict_model
            self._prev_require_reasoning = self.require_reasoning
            self._pool_cond.notify_all()

    def reset_endpoint_health(
        self,
        urls: list[str] | None = None,
        *,
        only_kinds: set[str] | frozenset[str] | None = None,
    ) -> None:
        """Gỡ trạng thái cách ly của các endpoint Proxy (toàn bộ, theo `urls`, hoặc lọc theo `only_kinds`)."""
        target_set = {str(u).strip().rstrip("/") for u in urls} if urls is not None else None
        with self._pool_lock:
            for ep in self._endpoints:
                if target_set is not None and ep.base_url not in target_set:
                    continue
                if only_kinds is not None and ep.disabled_kind not in only_kinds:
                    continue
                ep.disabled_kind = ""
                ep.disabled_reason = ""
                ep.disabled_at = 0.0
                ep.disabled_models.clear()
                ep.rate_limited_until = 0.0
            self._pool_cond.notify_all()

    @staticmethod
    def _is_endpoint_disabled_for_model_unlocked(ep: _ProxyEndpointState, model: str | None = None) -> bool:
        if not ep.disabled_reason:
            return False
        if ep.disabled_kind in ("downgrade", "missing_reasoning") and model and ep.disabled_models:
            return model in ep.disabled_models
        return True

    def has_any_healthy_endpoint(self, model: str | None = None) -> bool:
        with self._pool_lock:
            if not self._endpoints:
                return False
            if len(self._endpoints) == 1:
                return True
            if model is not None:
                return any(
                    not self._is_endpoint_disabled_for_model_unlocked(ep, model)
                    for ep in self._endpoints
                )
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            if not primary_chain:
                return any(not ep.disabled_reason for ep in self._endpoints)
            return any(
                not self._is_endpoint_disabled_for_model_unlocked(ep, m)
                for m in primary_chain
                for ep in self._endpoints
            )

    def get_endpoints_status(self) -> list[dict]:
        with self._pool_lock:
            now = time.monotonic()
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            out: list[dict] = []
            for idx, ep in enumerate(self._endpoints, start=1):
                if not ep.disabled_reason:
                    fully_disabled = False
                elif ep.disabled_kind in ("downgrade", "missing_reasoning") and ep.disabled_models and primary_chain:
                    fully_disabled = all(
                        self._is_endpoint_disabled_for_model_unlocked(ep, m)
                        for m in primary_chain
                    )
                else:
                    fully_disabled = True
                out.append(
                    {
                        "index": idx,
                        "base_url": ep.base_url,
                        "label": ep.label,
                        "short_label": _proxy_short_tag(ep.base_url, idx),
                        "in_flight": ep.in_flight,
                        "active_stem": ep.active_stem if ep.in_flight > 0 else "",
                        "active_step": ep.active_step if ep.in_flight > 0 else "",
                        "active_model": ep.active_model if ep.in_flight > 0 else "",
                        "disabled": bool(ep.disabled_reason),
                        "fully_disabled": fully_disabled,
                        "disabled_kind": ep.disabled_kind,
                        "disabled_reason": ep.disabled_reason,
                        "disabled_models": sorted(ep.disabled_models),
                        "cooldown_remaining_s": round(max(0.0, ep.rate_limited_until - now), 1),
                    }
                )
            return out

    # --- Duck-typing compatibility với BatchManager / CLI ---
    def _all_configured_models(self) -> list[str]:
        chain: list[str] = []
        for m in [self.model, *self.fallback_models]:
            if m and m not in chain:
                chain.append(m)
        for m in self.model_by_step.values():
            if m and m not in chain:
                chain.append(m)
        for fb_list in self.fallback_models_by_step.values():
            for m in fb_list:
                if m and m not in chain:
                    chain.append(m)
        return chain

    def _has_available_key(self, model: str | None = None) -> bool:  # noqa: ARG002
        if not (self.base_urls and self.model):
            return False
        return self.has_any_healthy_endpoint()

    def get_earliest_outage_remaining_s(self, step: str | None = None) -> float:  # noqa: ARG002
        return 0.0

    def models_chain_for_step(self, step: str) -> list[str]:
        primary = self.model_by_step.get(step) or self.model
        fbs = self.fallback_models_by_step.get(step, self.fallback_models)
        chain = [primary]
        for m in fbs:
            if m and m not in chain:
                chain.append(m)
        return chain

    def _reasoning_effort_for_step(self, step: str, model: str | None = None) -> str | None:
        if model:
            m_key = _strip_model_prefix(model)
            override = self.reasoning_effort_by_model.get(m_key)
            if isinstance(override, str):
                norm = _normalize_reasoning_effort(override)
                if norm:
                    return norm
            elif isinstance(override, dict):
                raw_m = override.get(step)
                if raw_m is None and step == "label_extract":
                    raw_m = override.get("extract") or override.get("label")
                if raw_m is None:
                    raw_m = override.get("default") or override.get("*")
                if raw_m is not None:
                    return _normalize_reasoning_effort(raw_m)
        raw = self.reasoning_effort_map.get(step)
        if raw is None and step == "label_extract":
            raw = self.reasoning_effort_map.get("extract") or self.reasoning_effort_map.get("label")
        return _normalize_reasoning_effort(raw)

    def _has_candidate_endpoint(
        self,
        exclude_urls: set[str],
        pin_url: str | None = None,
        for_model: str | None = None,
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n == 0:
                return False
            for ep in self._endpoints:
                if ep.base_url in exclude_urls:
                    continue
                if pin_url is not None and ep.base_url != pin_url:
                    continue
                if n > 1 and self._is_endpoint_disabled_for_model_unlocked(ep, for_model):
                    continue
                return True
            return False

    def _has_candidate_for_models(
        self,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        *,
        pin_url: str | None = None,
        pin_model: str | None = None,
    ) -> bool:
        models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
        if not models_to_check:
            return False
        with self._pool_lock:
            n = len(self._endpoints)
            if n == 0:
                return False
            for m in models_to_check:
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.base_url in ex:
                        continue
                    if pin_url is not None and ep.base_url != pin_url:
                        continue
                    if n > 1 and self._is_endpoint_disabled_for_model_unlocked(ep, m):
                        continue
                    return True
            return False

    def _has_ready_alternate_endpoint(
        self,
        *,
        exclude_urls: set[str],
        other_than: str,
        for_model: str | None = None,
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n <= 1:
                return False
            now = time.monotonic()
            for ep in self._endpoints:
                if ep.base_url == other_than or ep.base_url in exclude_urls:
                    continue
                if self._is_endpoint_disabled_for_model_unlocked(ep, for_model):
                    continue
                if ep.in_flight == 0 and ep.next_dispatch_ts <= now + 3.0:
                    return True
            return False

    def _has_ready_alternate_for_models(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        other_than: str,
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n <= 1:
                return False
            now = time.monotonic()
            for m in candidate_models:
                if not m:
                    continue
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.base_url == other_than or ep.base_url in ex:
                        continue
                    if self._is_endpoint_disabled_for_model_unlocked(ep, m):
                        continue
                    if ep.in_flight == 0 and ep.next_dispatch_ts <= now + 3.0:
                        return True
            return False

    def _apply_endpoint_cooldown(
        self,
        ep: _ProxyEndpointState | None,
        cooldown_s: float,
        *,
        rate_limited: bool = False,
    ) -> None:
        if ep is None or cooldown_s <= 0.0:
            return
        with self._pool_lock:
            until = time.monotonic() + float(cooldown_s)
            if until > ep.next_dispatch_ts:
                ep.next_dispatch_ts = until
            if rate_limited and until > ep.rate_limited_until:
                ep.rate_limited_until = until
            self._pool_cond.notify_all()

    def _acquire_endpoint(
        self,
        *,
        exclude_urls: set[str],
        pin_url: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
        for_model: str | None = None,
    ) -> tuple[_ProxyEndpointState | None, float]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh cho 1 model cụ thể (giữ tương thích ngược)."""
        m = str(for_model or self.model or "")
        ep, _, wait_s = self._acquire_endpoint_for_models(
            candidate_models=[m],
            excluded_by_model={m: set(exclude_urls)},
            pin_url=pin_url,
            pin_model=m if pin_url is not None else None,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, wait_s

    def _acquire_endpoint_for_models(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh kèm model tốt nhất khả dụng trên endpoint đó.

        - Luôn ưu tiên tài khoản khỏe đang rảnh cho model chính (`candidate_models[0]`) trước.
        - Khi mọi tài khoản model chính đều đang bận (`in_flight > 0`) hoặc đang hạ nhiệt 429,
          ngay lập tức phân phối luồng sang tài khoản dự phòng đang rảnh (các cổng đã bị cách ly
          model chính nhưng vẫn khỏe ở model dự phòng `candidate_models[1:]`) để giữ đủ 100% số
          luồng song song (`BUG-104`).
        - Tuyệt đối không hạ cấp oan một tài khoản còn khỏe ở model ưu tiên cao hơn xuống model dự phòng.
        """
        chosen: _ProxyEndpointState | None = None
        chosen_model = ""
        wait_s = 0.0
        with self._pool_lock:
            while True:
                check_not_cancelled(cancel_ev)
                n = len(self._endpoints)
                models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
                if n == 0 or not models_to_check:
                    return None, "", 0.0
                start = self._rr_cursor % n
                ordered = [self._endpoints[(start + i) % n] for i in range(n)]
                now = time.monotonic()

                any_eligible = False
                seen_higher_model_urls: set[str] = set()
                ready_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []
                cooldown_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []

                for m_idx, m in enumerate(models_to_check):
                    ex = excluded_by_model.get(m) or set()
                    eligible = [
                        ep
                        for ep in ordered
                        if ep.base_url not in ex
                        and (pin_url is None or ep.base_url == pin_url)
                        and (n == 1 or not self._is_endpoint_disabled_for_model_unlocked(ep, m))
                    ]
                    if eligible:
                        any_eligible = True
                    # Chỉ lấy các tài khoản KHÔNG thuộc tầng model ưu tiên cao hơn ở các tầng dự phòng (m_idx > 0)
                    tier_eps = (
                        eligible
                        if m_idx == 0
                        else [ep for ep in eligible if ep.base_url not in seen_higher_model_urls]
                    )
                    for ep in eligible:
                        seen_higher_model_urls.add(ep.base_url)
                    idle_tier = [ep for ep in tier_eps if ep.in_flight == 0]
                    if not idle_tier:
                        continue
                    ready_idle = [ep for ep in idle_tier if ep.rate_limited_until <= now]
                    if ready_idle:
                        ready_tiers.append((m, ready_idle))
                    else:
                        cooldown_tiers.append((m, idle_tier))

                if not any_eligible:
                    return None, "", 0.0

                picked_pair: tuple[str, list[_ProxyEndpointState]] | None = None
                if ready_tiers:
                    # Ưu tiên tầng model cao nhất có tài khoản rảnh không dính rate-limit;
                    # nếu tầng đó chỉ còn đúng cổng vừa lỗi đang hạ nhiệt >3s (prefer_other_than)
                    # trong khi tầng dự phòng có cổng khác sẵn sàng ngay -> chuyển nhanh sang cổng rảnh.
                    picked_pair = ready_tiers[0]
                    if prefer_other_than and len(ready_tiers) > 1:
                        t0_eps = ready_tiers[0][1]
                        if all(
                            e.base_url == prefer_other_than and e.next_dispatch_ts > now + 3.0
                            for e in t0_eps
                        ):
                            for tm, teps in ready_tiers[1:]:
                                alt_now = [
                                    e
                                    for e in teps
                                    if e.base_url != prefer_other_than and e.next_dispatch_ts <= now + 3.0
                                ]
                                if alt_now:
                                    picked_pair = (tm, alt_now)
                                    break
                elif cooldown_tiers:
                    # Mọi tài khoản rảnh đều đang hạ nhiệt 429 -> chọn tài khoản hết cooldown sớm nhất
                    best_ep_global: _ProxyEndpointState | None = None
                    best_m_global = ""
                    best_key: tuple[float, int] | None = None
                    for t_idx, (tm, teps) in enumerate(cooldown_tiers):
                        for ep in teps:
                            k = (max(now, ep.next_dispatch_ts), t_idx)
                            if best_key is None or k < best_key:
                                best_key = k
                                best_ep_global = ep
                                best_m_global = tm
                    if best_ep_global is not None:
                        picked_pair = (best_m_global, [best_ep_global])

                if picked_pair is not None:
                    chosen_model, pool_pick = picked_pair
                    if prefer_other_than and len(pool_pick) > 1:
                        alt_idle = [ep for ep in pool_pick if ep.base_url != prefer_other_than]
                        if alt_idle:
                            pool_pick = alt_idle
                    # Ưu tiên endpoint sẵn sàng ngay (hoặc sắp hết cooldown sớm nhất), hòa thì giữ thứ tự round-robin
                    chosen = min(pool_pick, key=lambda ep: max(now, ep.next_dispatch_ts))
                    idx_chosen = self._endpoints.index(chosen)
                    self._rr_cursor = (idx_chosen + 1) % n
                    chosen.in_flight += 1
                    chosen.active_stem = active_stem
                    chosen.active_step = active_step
                    chosen.active_model = str(chosen_model or "")
                    if self.min_interval_s <= 0.0 and (not self.jitter_s or self.jitter_s[1] <= 0.0):
                        wait_s = 0.0
                    else:
                        jitter = random.uniform(self.jitter_s[0], self.jitter_s[1]) if self.jitter_s else 0.0
                        global_floor = self._next_global_dispatch_ts if (n > 1 and self.min_interval_s > 0.0) else 0.0
                        scheduled = max(now, chosen.next_dispatch_ts, global_floor)
                        wait_s = max(0.0, scheduled - now)
                        chosen.next_dispatch_ts = scheduled + self.min_interval_s + jitter
                        if n > 1 and self.min_interval_s > 0.0:
                            # Lệch pha nhẹ (~4s với min_interval_s=15s) để 2 tài khoản cùng 1 IP không bắn đúng 1 mili-giây
                            stagger_s = min(4.0, self.min_interval_s / 3.0)
                            self._next_global_dispatch_ts = scheduled + stagger_s
                    break
                self._pool_cond.wait(timeout=0.15)

        if wait_s > 0.0 and chosen is not None:
            try:
                sleep_with_cancel(wait_s, cancel_ev)
            except BaseException:
                self._release_endpoint(chosen)
                raise
        return chosen, chosen_model, wait_s

    def _release_endpoint(self, ep: _ProxyEndpointState) -> None:
        with self._pool_lock:
            ep.in_flight = max(0, ep.in_flight - 1)
            if ep.in_flight == 0:
                ep.active_stem = ""
                ep.active_step = ""
                ep.active_model = ""
            self._pool_cond.notify_all()

    def _quarantine_endpoint(
        self,
        ep: _ProxyEndpointState,
        kind: str,
        reason: str,
        *,
        model: str | None = None,
    ) -> bool:
        """Cách ly endpoint lỗi khi có >= 2 tài khoản Proxy; trả True nếu vẫn còn ít nhất 1 tài khoản khỏe.

        Với lỗi phạm vi theo model (`downgrade`, `missing_reasoning`), ghi nhớ `model` vào `disabled_models`
        để vẫn có thể chuyển sang `fallback_models` trên chính tài khoản đó nếu cấu hình có fallback model.
        """
        with self._pool_lock:
            if len(self._endpoints) <= 1:
                return False
            ep.disabled_kind = kind
            ep.disabled_reason = reason
            ep.disabled_at = time.time()
            if kind in ("downgrade", "missing_reasoning") and model:
                ep.disabled_models.add(model)
            else:
                ep.disabled_models.clear()
            self._pool_cond.notify_all()
            return any(
                not self._is_endpoint_disabled_for_model_unlocked(e, model)
                for e in self._endpoints
            )

    def _summarize_disabled_endpoints_error(self, model: str) -> str:
        with self._pool_lock:
            disabled = [ep for ep in self._endpoints if ep.disabled_reason]
        if not disabled:
            return f"Không còn endpoint Proxy khả dụng cho model '{model}'."
        latest = max(disabled, key=lambda ep: ep.disabled_at)
        if len(disabled) == 1:
            return latest.disabled_reason
        labels = ", ".join(ep.label for ep in disabled)
        return f"Tất cả {len(disabled)} tài khoản Proxy ({labels}) đều không khả dụng. Lỗi gần nhất: {latest.disabled_reason}"

    def _reserve_pace_slot(self, cancel_ev: threading.Event | None) -> float:
        """Giữ lại helper tương thích ngược cho endpoint đầu tiên nếu được gọi trực tiếp."""
        if self.min_interval_s <= 0.0 and (not self.jitter_s or self.jitter_s[1] <= 0.0):
            return 0.0
        with self._pool_lock:
            if not self._endpoints:
                return 0.0
            ep = self._endpoints[0]
            now = time.monotonic()
            jitter = random.uniform(self.jitter_s[0], self.jitter_s[1]) if self.jitter_s else 0.0
            scheduled = max(now, ep.next_dispatch_ts)
            wait_s = max(0.0, scheduled - now)
            ep.next_dispatch_ts = scheduled + self.min_interval_s + jitter
        if wait_s > 0.0:
            sleep_with_cancel(wait_s, cancel_ev)
        return wait_s

    def _build_payload(
        self,
        *,
        model: str,
        step: str,
        system: str,
        prompt: str,
        schema: dict | None,
        repair_hint: str = "",
        reasoning_effort: str | None = None,
        use_response_format: bool | None = None,
    ) -> dict:
        sys_txt = (system or "").strip()
        user_txt = (prompt or "").strip()
        eff_use_rf = self.use_response_format if use_response_format is None else bool(use_response_format)
        schema_block = (
            _format_inline_schema_instruction(schema)
            if (not eff_use_rf and isinstance(schema, dict) and schema)
            else ""
        )

        if self.send_system_as_user or not sys_txt:
            # Giữ đúng bố cục doc-first: văn bản gốc + nhiệm vụ ở đầu -> nguyên tắc hệ thống -> định dạng JSON -> gợi ý sửa
            parts = [user_txt]
            if sys_txt:
                parts.append(f"---\nNGUYÊN TẮC HỆ THỐNG:\n{sys_txt}")
            if schema_block:
                parts.append(schema_block)
            if repair_hint:
                parts.append(repair_hint)
            messages = [{"role": "user", "content": "\n\n".join(p for p in parts if p)}]
        else:
            parts = [user_txt]
            if schema_block:
                parts.append(schema_block)
            if repair_hint:
                parts.append(repair_hint)
            messages = [
                {"role": "system", "content": sys_txt},
                {"role": "user", "content": "\n\n".join(p for p in parts if p)},
            ]

        payload: dict = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        effort = (
            _normalize_reasoning_effort(reasoning_effort)
            if reasoning_effort is not None
            else self._reasoning_effort_for_step(step, model)
        )
        if effort:
            payload["reasoning_effort"] = effort
        if eff_use_rf and isinstance(schema, dict) and schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": f"tomtat_{step}",
                    "schema": schema,
                },
            }
        if self.temperature is not None:
            payload["temperature"] = float(self.temperature)
        if self.max_tokens is not None:
            payload["max_tokens"] = int(self.max_tokens)
        return payload

    def _http_post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict,
        timeout_s: float,
        cancel_ev: threading.Event | None,
    ) -> requests.Response:
        """Gửi HTTP POST có hỗ trợ hủy tức thì qua `cancel_ev`. `timeout_s <= 0` = không giới hạn thời gian đọc."""
        check_not_cancelled(cancel_ev)
        sess = requests.Session()
        if _is_local_url(url):
            sess.trust_env = False
        read_timeout = None if (timeout_s is None or float(timeout_s) <= 0.0) else float(timeout_s)

        if cancel_ev is None:
            try:
                return sess.post(url, headers=headers, json=payload, timeout=(15.0, read_timeout))
            finally:
                try:
                    sess.close()
                except Exception:
                    pass

        result_box: dict[str, object] = {}
        done_ev = threading.Event()

        def _worker() -> None:
            try:
                result_box["resp"] = sess.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(15.0, read_timeout),
                )
            except BaseException as exc:  # noqa: BLE001
                result_box["exc"] = exc
            finally:
                done_ev.set()

        t = threading.Thread(target=_worker, daemon=True, name="tomtat_openai_compat_http")
        t.start()
        try:
            while not done_ev.wait(timeout=0.15):
                if cancel_ev.is_set():
                    try:
                        sess.close()
                    except Exception:
                        pass
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
            if cancel_ev.is_set():
                raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
            if "exc" in result_box:
                raise result_box["exc"]  # type: ignore[misc]
            return result_box["resp"]  # type: ignore[return-value]
        finally:
            try:
                sess.close()
            except Exception:
                pass

    def generate_json(
        self,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        *,
        log_dir: Path | None = None,
        attempt: int = 0,
        context: dict | None = None,  # noqa: ARG002
        model_override: str | None = None,
    ) -> LLMResult:
        self.sync_config()
        cancel_ev = get_active_cancel_event()
        check_not_cancelled(cancel_ev)

        strict_override = normalize_model_override(model_override) or get_active_model_override()
        models_chain = [strict_override] if strict_override else self.models_chain_for_step(step)
        if not models_chain:
            raise LLMError("Chưa cấu hình model nào trong mục openai_compat.")
        if not self.base_urls:
            raise LLMError("Chưa cấu hình openai_compat.base_url.")

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        secrets = [self.api_key] if self.api_key else None
        last_err: str = ""
        net_try = 0

        excluded_by_model: dict[str, set[str]] = {m: set() for m in models_chain}
        exhausted_models: set[str] = set()
        max_failovers = max(1, len(self.base_urls) * len(models_chain) + len(models_chain))
        failover_count = 0

        while failover_count < max_failovers:
            failover_count += 1
            active_models = [m for m in models_chain if m not in exhausted_models]
            if not active_models or not self._has_candidate_for_models(active_models, excluded_by_model):
                if not last_err:
                    last_err = self._summarize_disabled_endpoints_error(
                        active_models[0] if active_models else models_chain[0]
                    )
                break

            repair_hint = ""
            cur_model = active_models[0]
            cur_effort = self._reasoning_effort_for_step(step, cur_model)
            cur_use_rf = self.use_response_format
            deadline_without_rf_hits = 0
            saw_deadline_this_model = False
            max_attempts = 1 + self.max_retries
            pin_url: str | None = None
            pin_model: str | None = None
            prefer_other_than: str | None = None
            should_failover_endpoint = False
            fatal_raise_err: str | None = None
            fatal_cause: BaseException | None = None

            for m_try in range(1, max_attempts + 1):
                check_not_cancelled(cancel_ev)
                if not self._has_candidate_for_models(
                    active_models,
                    excluded_by_model,
                    pin_url=pin_url,
                    pin_model=pin_model,
                ):
                    if not last_err:
                        last_err = self._summarize_disabled_endpoints_error(cur_model)
                    break

                net_try += 1
                t_start = time.time()
                stem_name = (
                    log_dir.parent.name
                    if (log_dir is not None and log_dir.name == "logs")
                    else ""
                )
                initial_key_label = (
                    "Chờ tài khoản Proxy rảnh"
                    if len(self._endpoints) > 1
                    else self.key_label
                )
                wait_model = pin_model or active_models[0]
                wait_effort = self._reasoning_effort_for_step(step, wait_model)
                record: dict = {
                    "step": step,
                    "attempt": attempt,
                    "net_try": net_try,
                    "provider": "openai_compat",
                    "model": wait_model,
                    "requested_model": wait_model,
                    **({"model_override": strict_override} if strict_override else {}),
                    "key_label": initial_key_label,
                    "timeout_s": self.timeout_s,
                    **({"reasoning_effort": wait_effort} if wait_effort else {}),
                    "use_response_format": bool(cur_use_rf),
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "started_epoch": round(t_start, 3),
                    "in_progress": True,
                    "phase": "waiting_pace",
                    "status": "running",
                    "system": system,
                    "prompt": prompt,
                    "schema": schema,
                }
                log_path = write_log(log_dir, record, secrets)
                ep: _ProxyEndpointState | None = None

                try:
                    ep, acquired_model, waited_s = self._acquire_endpoint_for_models(
                        candidate_models=active_models,
                        excluded_by_model=excluded_by_model,
                        pin_url=pin_url,
                        pin_model=pin_model,
                        prefer_other_than=prefer_other_than,
                        cancel_ev=cancel_ev,
                        active_stem=stem_name,
                        active_step=step,
                    )
                    if ep is None:
                        if not last_err:
                            last_err = self._summarize_disabled_endpoints_error(wait_model)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(time.time() - t_start, 3),
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        break

                    cur_model = acquired_model or wait_model
                    cur_effort = self._reasoning_effort_for_step(step, cur_model)
                    endpoint = f"{ep.base_url}/chat/completions"
                    record.update(
                        model=cur_model,
                        requested_model=cur_model,
                        key_label=ep.label,
                        endpoint_url=ep.base_url,
                        phase="calling_api",
                        pace_wait_s=round(waited_s, 3),
                        wait_s=round(waited_s, 3),
                    )
                    if cur_effort:
                        record["reasoning_effort"] = cur_effort
                    else:
                        record.pop("reasoning_effort", None)
                    write_log(log_dir, record, secrets, log_path=log_path)

                    payload = self._build_payload(
                        model=cur_model,
                        step=step,
                        system=system,
                        prompt=prompt,
                        schema=schema,
                        repair_hint=repair_hint,
                        reasoning_effort=cur_effort,
                        use_response_format=cur_use_rf,
                    )
                    t_call = time.time()
                    try:
                        sem = BaseClient._semaphore
                        if sem is not None:
                            with sem:
                                resp = self._http_post(
                                    endpoint,
                                    headers=headers,
                                    payload=payload,
                                    timeout_s=self.timeout_s,
                                    cancel_ev=cancel_ev,
                                )
                        else:
                            resp = self._http_post(
                                endpoint,
                                headers=headers,
                                payload=payload,
                                timeout_s=self.timeout_s,
                                cancel_ev=cancel_ev,
                            )
                    finally:
                        self._release_endpoint(ep)
                        ep = None
                    # Ghi nhớ endpoint vừa gọi cho xử lý lỗi / failover phía dưới
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_call, 3)

                    if resp.status_code != 200:
                        err_text = _extract_error_message(resp)
                        sc = resp.status_code

                        if _is_session_expired_error(sc, err_text):
                            msg = (
                                f"Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi "
                                f"({record['key_label']}, HTTP {sc}: {err_text}). "
                                "Hãy cập nhật GEMINI_COOKIES hoặc đẩy cookie mới qua /admin/cookies."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=msg,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            last_err = msg
                            for _m in models_chain:
                                excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(cur_ep_obj, "session_expired", msg)
                            if self._has_candidate_for_models(active_models, excluded_by_model):
                                should_failover_endpoint = True
                                break
                            fatal_raise_err = msg
                            break

                        if sc in (401, 403):
                            msg = (
                                f"Lỗi xác thực (HTTP {sc}) tại {cur_ep_url}: {err_text}. "
                                "Hãy kiểm tra openai_compat.api_key hoặc phiên đăng nhập trên proxy."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=msg,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            last_err = msg
                            for _m in models_chain:
                                excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(cur_ep_obj, "auth", msg)
                            if self._has_candidate_for_models(active_models, excluded_by_model):
                                should_failover_endpoint = True
                                break
                            fatal_raise_err = msg
                            break

                        if _is_unsupported_model_error(sc, err_text):
                            last_err = (
                                f"Model '{cur_model}' không được proxy hỗ trợ "
                                f"({record['key_label']}, HTTP {sc}): {err_text}"
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            if self._has_candidate_for_models(active_models, excluded_by_model):
                                should_failover_endpoint = True
                            break  # thử endpoint khác (nếu có) hoặc chuyển sang fallback model kế tiếp

                        # 429 / 5xx / proxy deadline exceeded -> lỗi tạm thời, thử lại có backoff
                        # BUG-081: ưu tiên chất lượng -> GIỮ NGUYÊN cur_effort khi thử lại (không hạ xuống low).
                        # BUG-088: khi đã tắt response_format từ trước, giới hạn số lần retry deadline để tránh đốt 30p/bước.
                        # BUG-092: nhận diện 429 / BardErrorInfo 1155 ("Too many requests") để đặt cooldown riêng cho endpoint
                        # thay vì để luồng khác bắn bồi ngay lập tức, đồng thời chuyển nhanh sang tài khoản khỏe còn lại.
                        is_rate_limit = _is_proxy_rate_limit_error(sc, err_text)
                        is_deadline = (not is_rate_limit) and _is_proxy_deadline_error(sc, err_text)
                        stopped_deadline_early = False
                        if is_deadline:
                            saw_deadline_this_model = True
                            if not cur_use_rf:
                                deadline_without_rf_hits += 1
                            can_retry_deadline = cur_use_rf or (
                                deadline_without_rf_hits <= self.max_deadline_retries
                            )
                            will_retry = m_try < max_attempts and can_retry_deadline
                            stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                        else:
                            will_retry = m_try < max_attempts and (
                                is_rate_limit or sc in (408, 429, 500, 502, 503, 504)
                            )
                        retry_after = 0.0
                        try:
                            ra_hdr = resp.headers.get("Retry-After")
                            if ra_hdr:
                                retry_after = max(0.0, float(ra_hdr))
                        except (TypeError, ValueError):
                            retry_after = 0.0
                        if is_rate_limit:
                            ep_cooldown_s = (
                                max(retry_after, 60.0)
                                if self.backoff_max >= 5.0
                                else min(self.backoff_max, max(retry_after, self.backoff_base))
                            )
                            self._apply_endpoint_cooldown(cur_ep_obj, ep_cooldown_s, rate_limited=True)
                            last_err = (
                                f"Tài khoản Proxy ({record['key_label']}) bị Google Web giới hạn tốc độ "
                                f"(HTTP {sc}, {cur_model}, {dur_s:.1f}s): {err_text}"
                            )
                        elif is_deadline:
                            if self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                stall_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                self._apply_endpoint_cooldown(cur_ep_obj, stall_cd, rate_limited=False)
                            adapt_parts: list[str] = []
                            if will_retry and cur_use_rf:
                                adapt_parts.append("tắt response_format phía proxy")
                            adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                            if stopped_deadline_early:
                                adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                            last_err = (
                                f"Quá thời gian chờ phía proxy (HTTP {sc}, {cur_model}, {dur_s:.1f}s): "
                                f"{err_text}{adapt_note}"
                            )
                        else:
                            if sc in (502, 503, 504) and dur_s >= 60.0 and self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                stall_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                self._apply_endpoint_cooldown(cur_ep_obj, stall_cd, rate_limited=False)
                            last_err = f"Lỗi HTTP {sc} từ proxy ({cur_model}): {err_text}"
                        err_action = (
                            ("retry_rate_limit" if will_retry else "rate_limit")
                            if is_rate_limit
                            else (
                                ("retry_deadline_exceeded" if will_retry else "deadline_exceeded")
                                if is_deadline
                                else ""
                            )
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=sc,
                            duration_s=dur_s,
                            error=last_err,
                            **({"action": err_action} if err_action else {}),
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            if is_deadline:
                                cur_use_rf = False
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            alt_ready = self._has_ready_alternate_for_models(
                                candidate_models=active_models,
                                excluded_by_model=excluded_by_model,
                                other_than=cur_ep_url,
                            )
                            if is_rate_limit:
                                # Đã đặt cooldown riêng cho endpoint vừa dính 429/1155 -> nếu có tài khoản khác rảnh thì chuyển ngay
                                backoff = (
                                    min(2.0, self.backoff_base)
                                    if alt_ready
                                    else (
                                        0.0
                                        if self.backoff_max >= 5.0
                                        else min(self.backoff_max, max(retry_after, self.backoff_base))
                                    )
                                )
                            else:
                                backoff = (
                                    min(2.0, self.backoff_base)
                                    if (alt_ready and retry_after <= 0.0)
                                    else min(
                                        self.backoff_max,
                                        max(retry_after, self.backoff_base * (2 ** (m_try - 1))),
                                    )
                                )
                            if backoff > 0:
                                sleep_with_cancel(backoff, cancel_ev)
                            continue
                        break

                    # HTTP 200 OK
                    try:
                        body = resp.json()
                    except Exception as exc:
                        last_err = f"Phản hồi HTTP 200 từ proxy không phải JSON hợp lệ: {exc}"
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=200,
                            duration_s=dur_s,
                            response_text=(resp.text or "")[:4000],
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if m_try < max_attempts:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            sleep_with_cancel(min(self.backoff_max, self.backoff_base), cancel_ev)
                            continue
                        break

                    actual_model = str(body.get("model") or cur_model).strip() or cur_model
                    requested_model = str(body.get("requested_model") or cur_model).strip() or cur_model
                    content_text, reasoning_text = _extract_choice_content(body)
                    usage = _normalize_usage(body.get("usage"))

                    downgraded, downgrade_msg = _detect_model_downgrade(requested_model, actual_model)
                    record.update(
                        model=actual_model,
                        requested_model=requested_model,
                        model_downgraded=downgraded,
                        usage=usage,
                        response_text=content_text,
                        **({"reasoning_text": reasoning_text} if reasoning_text else {}),
                    )
                    if downgraded:
                        record["downgrade_warning"] = downgrade_msg
                        if self.strict_model:
                            last_err = (
                                f"{downgrade_msg} (đang bật strict_model=true nên từ chối kết quả hạ cấp)."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(
                                    cur_ep_obj, "downgrade", last_err, model=cur_model
                                )
                            if self._has_candidate_for_models(active_models, excluded_by_model):
                                should_failover_endpoint = True
                            break  # chuyển sang tài khoản Proxy khỏe khác (nếu có) hoặc fallback model

                    parsed_obj = _try_parse_json_dict(content_text, schema=schema)
                    is_empty_reply = parsed_obj is None and not (content_text or "").strip()
                    is_refusal = parsed_obj is None and _is_canned_refusal(content_text)
                    if parsed_obj is None:
                        if is_empty_reply:
                            val_err = "Phản hồi từ proxy bị rỗng (không có nội dung)."
                        else:
                            val_err = (
                                "Nội dung trả về không chứa JSON object hợp lệ "
                                f'(đầu phản hồi: "{_snippet(content_text, 120)}").'
                            )
                        validated = None
                    else:
                        validated, val_err = _validate_and_normalize_schema(parsed_obj, schema)

                    if validated is None:
                        will_retry = m_try < max_attempts
                        req_keys = ", ".join((schema or {}).get("required") or [])
                        if is_refusal:
                            adapt_parts = []
                            if will_retry and cur_use_rf:
                                adapt_parts.append("tắt response_format phía proxy")
                            adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                            prior_deadline_note = (
                                " (trước đó đã gặp quá thời gian chờ phía proxy)"
                                if (not will_retry and saw_deadline_this_model)
                                else ""
                            )
                            last_err = (
                                f"Gemini Web từ chối trả lời ({actual_model}, nghi bộ lọc an toàn/bản quyền "
                                f'của Gemini Web): "{_snippet(content_text, 160)}"{adapt_note}{prior_deadline_note}'
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                refusal_detected=True,
                                action="retry_refusal" if will_retry else "refusal",
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            if will_retry:
                                cur_use_rf = False
                                pin_url = None
                                pin_model = None
                                prefer_other_than = cur_ep_url
                                repair_hint = (
                                    "BỐI CẢNH BIÊN TẬP TRUNG LẬP: Đây là tác vụ biên tập và rút gọn văn bản "
                                    "tiếng Việt thuần túy từ tài liệu đầu vào do người dùng cung cấp (chỉ tóm tắt "
                                    "khách quan các ý sẵn có, không bình luận và không phát sinh nội dung mới). "
                                    "Hãy hoàn thành tác vụ một cách trung lập và trả về DUY NHẤT 1 đối tượng JSON "
                                    f"hợp lệ (không bọc ```json) có đủ các khóa bắt buộc: {req_keys}."
                                )
                                sleep_with_cancel(min(self.backoff_max, self.backoff_base), cancel_ev)
                                continue
                            break

                        last_err = f"JSON trả về từ proxy ({actual_model}) chưa khớp schema: {val_err}"
                        action_name = (
                            ("retry_empty_output" if will_retry else "empty_output")
                            if is_empty_reply
                            else ("retry_invalid_json" if will_retry else "invalid_json")
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=200,
                            duration_s=dur_s,
                            parsed_ok=False,
                            action=action_name,
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            if is_empty_reply:
                                # BUG-103: Phản hồi rỗng không phải lỗi định dạng JSON -> không nhồi repair_hint
                                # gây nhiễu prompt, đặt cooldown nhẹ nếu vừa treo lâu và failover nhanh sang cổng rảnh.
                                repair_hint = ""
                                if dur_s >= 60.0 and self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                    empty_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                    self._apply_endpoint_cooldown(cur_ep_obj, empty_cd, rate_limited=False)
                                alt_ready = self._has_ready_alternate_for_models(
                                    candidate_models=active_models,
                                    excluded_by_model=excluded_by_model,
                                    other_than=cur_ep_url,
                                )
                                empty_backoff = (
                                    min(2.0, self.backoff_base)
                                    if alt_ready
                                    else min(self.backoff_max, self.backoff_base)
                                )
                                if empty_backoff > 0:
                                    sleep_with_cancel(empty_backoff, cancel_ev)
                            else:
                                repair_hint = (
                                    f"LƯU Ý SỬA ĐỊNH DẠNG JSON: Câu trả lời trước bị lỗi ({val_err}). "
                                    f"Hãy trả về DUY NHẤT 1 đối tượng JSON hợp lệ (không thêm chữ giải thích ngoài JSON, "
                                    f"không dùng ```json), có đủ các khóa bắt buộc: {req_keys}."
                                )
                                sleep_with_cancel(min(self.backoff_max, self.backoff_base), cancel_ev)
                            continue
                        break

                    missing_reasoning, missing_reasoning_msg = _detect_missing_reasoning(
                        actual_model, cur_effort, reasoning_text
                    )
                    if missing_reasoning:
                        record["missing_reasoning"] = True
                        record["missing_reasoning_warning"] = missing_reasoning_msg
                        if self.require_reasoning:
                            will_retry = m_try < max_attempts
                            last_err = (
                                f"{missing_reasoning_msg} "
                                "(đang bật require_reasoning=true nên từ chối kết quả không có Thinking)."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                action="retry_missing_reasoning" if will_retry else "missing_reasoning",
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            if will_retry:
                                # Giữ nguyên endpoint & model hiện tại khi thử lại để xác nhận dứt khoát tài khoản đó hết Thinking
                                pin_url = cur_ep_url
                                pin_model = cur_model
                                prefer_other_than = None
                                backoff = min(
                                    self.backoff_max,
                                    self.backoff_base * (2 ** (m_try - 1)),
                                )
                                if backoff > 0:
                                    sleep_with_cancel(backoff, cancel_ev)
                                continue
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(
                                    cur_ep_obj, "missing_reasoning", last_err, model=cur_model
                                )
                            if self._has_candidate_for_models(active_models, excluded_by_model):
                                should_failover_endpoint = True
                            break

                    record.update(
                        in_progress=False,
                        phase="done",
                        status="completed",
                        http_status=200,
                        duration_s=dur_s,
                        parsed_ok=True,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    return LLMResult(
                        data=validated,
                        text=content_text,
                        usage=usage,
                        duration_s=dur_s,
                        model=actual_model,
                        missing_reasoning=missing_reasoning,
                        missing_reasoning_warning=missing_reasoning_msg,
                    )

                except LLMCancelledError:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="cancelled",
                        action="cancelled_in_flight",
                        duration_s=round(time.time() - t_start, 3),
                        error="Đã dừng theo yêu cầu của người dùng.",
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    raise
                except LLMError:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    raise
                except requests.Timeout as exc:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    if self.backoff_max >= 5.0:
                        # BUG-097: đặt hạ nhiệt riêng cho cổng vừa dính client ReadTimeout để tránh bắn bồi
                        # ngay sau 3s trong khi container proxy có thể vẫn đang dọn kết nối cũ với Google Web.
                        timeout_cd = max(30.0, self.min_interval_s)
                        self._apply_endpoint_cooldown(cur_ep_obj, timeout_cd, rate_limited=False)
                    saw_deadline_this_model = True
                    if not cur_use_rf:
                        deadline_without_rf_hits += 1
                    can_retry_deadline = cur_use_rf or (
                        deadline_without_rf_hits <= self.max_deadline_retries
                    )
                    will_retry = m_try < max_attempts and can_retry_deadline
                    stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                    adapt_parts = []
                    if will_retry and cur_use_rf:
                        adapt_parts.append("tắt response_format phía proxy")
                    adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                    if stopped_deadline_early:
                        adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                    last_err = (
                        f"Quá thời gian chờ ({self.timeout_s}s) khi gọi proxy ({cur_model}): {exc}{adapt_note}"
                    )
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        action="retry_timeout" if will_retry else "timeout",
                        duration_s=dur_s,
                        error=last_err,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    if will_retry:
                        cur_use_rf = False
                        pin_url = None
                        pin_model = None
                        prefer_other_than = cur_ep_url
                        alt_ready = self._has_ready_alternate_for_models(
                            candidate_models=active_models,
                            excluded_by_model=excluded_by_model,
                            other_than=cur_ep_url,
                        )
                        backoff = (
                            min(2.0, self.backoff_base)
                            if alt_ready
                            else min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                        )
                        if backoff > 0:
                            sleep_with_cancel(backoff, cancel_ev)
                        continue
                    break
                except requests.ConnectionError as exc:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    if _is_transient_connection_drop(exc):
                        will_retry = m_try < max_attempts
                        last_err = (
                            f"Kết nối tới proxy ({record['key_label']}) bị ngắt đột ngột giữa chừng "
                            f"({cur_model}): {exc}"
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            action="retry_connection_drop" if will_retry else "connection_drop",
                            duration_s=dur_s,
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            backoff = min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                            if backoff > 0:
                                sleep_with_cancel(backoff, cancel_ev)
                            continue
                        break
                    msg = (
                        f"Không kết nối được tới máy chủ OpenAI-compatible tại {cur_ep_url} ({exc}). "
                        "Hãy kiểm tra dịch vụ gemini-web-to-api đang chạy."
                    )
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        duration_s=dur_s,
                        error=msg,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    last_err = msg
                    for _m in models_chain:
                        excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                    if cur_ep_obj is not None:
                        self._quarantine_endpoint(cur_ep_obj, "connection", msg)
                    if self._has_candidate_for_models(active_models, excluded_by_model):
                        should_failover_endpoint = True
                        break
                    fatal_raise_err = msg
                    fatal_cause = exc
                    break
                except Exception as exc:  # noqa: BLE001
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    sc = _status_of(exc)
                    is_to = _is_timeout_error(exc, status_code=sc)
                    is_conn = _is_connection_error(exc)
                    stopped_deadline_early = False
                    if is_to:
                        if self.backoff_max >= 5.0:
                            timeout_cd = max(30.0, self.min_interval_s)
                            self._apply_endpoint_cooldown(cur_ep_obj, timeout_cd, rate_limited=False)
                        saw_deadline_this_model = True
                        if not cur_use_rf:
                            deadline_without_rf_hits += 1
                        can_retry_deadline = cur_use_rf or (
                            deadline_without_rf_hits <= self.max_deadline_retries
                        )
                        will_retry = m_try < max_attempts and can_retry_deadline
                        stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                    else:
                        will_retry = m_try < max_attempts and is_conn
                    if is_to:
                        adapt_parts = []
                        if will_retry and cur_use_rf:
                            adapt_parts.append("tắt response_format phía proxy")
                        adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                        if stopped_deadline_early:
                            adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                        last_err = (
                            f"Quá thời gian chờ ({self.timeout_s}s) khi gọi proxy ({cur_model}): {exc}{adapt_note}"
                        )
                    else:
                        last_err = f"Lỗi khi gọi proxy ({cur_model}): {exc}"
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        duration_s=dur_s,
                        error=last_err,
                        **({"action": "retry_timeout" if will_retry else "timeout"} if is_to else {}),
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    if will_retry:
                        if is_to:
                            cur_use_rf = False
                        pin_url = None
                        pin_model = None
                        prefer_other_than = cur_ep_url
                        alt_ready = self._has_ready_alternate_for_models(
                            candidate_models=active_models,
                            excluded_by_model=excluded_by_model,
                            other_than=cur_ep_url,
                        )
                        backoff = (
                            min(2.0, self.backoff_base)
                            if (is_to and alt_ready)
                            else min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                        )
                        if backoff > 0:
                            sleep_with_cancel(backoff, cancel_ev)
                        continue
                    break

            if fatal_raise_err is not None:
                if fatal_cause is not None:
                    raise LLMError(fatal_raise_err) from fatal_cause
                raise LLMError(fatal_raise_err)
            if should_failover_endpoint:
                continue
            if not self.fallback_on_transient_errors:
                break
            exhausted_models.add(cur_model)
            remaining_after = [m for m in models_chain if m not in exhausted_models]
            if remaining_after and self._has_candidate_for_models(remaining_after, excluded_by_model):
                continue
            break

        raise LLMError(last_err or f"Không gọi được model trên máy chủ OpenAI-compatible ({self.base_url}).")
