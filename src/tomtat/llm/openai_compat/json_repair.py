"""Trích xuất, sửa lỗi JSON best-effort, kiểm tra schema và phân loại phản hồi cho OpenAICompatClient."""
from __future__ import annotations

import json
import re

from ...textutil import nfc
from ..base import _parse_json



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
    "tôi là một công nghệ trí tuệ nhân tạo",
    "tôi chỉ là một ai dựa trên văn bản",
    "tôi chỉ là một trợ lý ai",
    "tôi là một mô hình ngôn ngữ lớn",
    "tôi là một mô hình ngôn ngữ nên không",
    "là một mô hình ngôn ngữ, tôi không",
    "nằm ngoài mục đích mà tôi được tạo ra",
    "ngoài mục đích mà tôi được tạo ra",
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
    # Mẫu báo lỗi cố định tiếng Anh của Google Web khi tài khoản/cụm model gặp lỗi nội bộ
    "i seem to be encountering an error",
    "i encountered an error doing what you asked",
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_VALID_JSON_SIMPLE_ESCAPES = frozenset(('"', "\\", "/", "b", "f", "n", "r", "t"))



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


def _is_proxy_empty_response_error(status_code: int | None, msg: str) -> bool:
    """Nhận diện lỗi phản hồi rỗng / đứt stream trước khi ra câu trả lời phía proxy (HTTP 502 của gemini-web-to-api)."""
    if status_code == 502:
        return True
    low = (msg or "").lower()
    return any(
        tok in low
        for tok in (
            "empty response",
            "empty generate response",
            "stream ended before answer arrived",
            "answer text empty after sanitization",
            "bad gateway",
        )
    )


def _is_proxy_backend_generate_error(status_code: int | None, msg: str) -> bool:
    """Nhận diện lỗi backend không thể sinh nội dung của cụm model/tài khoản Gemini Web (vd `BardErrorInfo [13 1211]` hoặc canned error reply)."""
    if status_code is not None and status_code not in (500, 502, 503, 504):
        return False
    low = (msg or "").lower()
    return any(
        tok in low
        for tok in (
            "barderrorinfo code [13 1211]",
            "couldn't generate content",
            "try again. (1211)",
            "gemini replied with a canned error message",
            "i seem to be encountering an error",
            "i encountered an error doing what you asked",
            "i'm having a hard time fulfilling your request",
            "something went wrong. please try",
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
