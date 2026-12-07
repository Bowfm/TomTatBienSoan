"""Kiểm thử hồi quy chế độ OpenAI-Compatible Proxy Web (BUG-078..BUG-106)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import time

import pytest

from tomtat.config import get_api_keys, load_config
from tomtat.llm import GeminiClient, LLMError, MockClient
from tomtat.updater import PROTECTED_ENTRIES, check_update, run_update
from ._helpers import (
    PROJECT_ROOT,
    _FakeResp,
    _build_bug_095_single_para_data,
    _make_batch_cfg,
    _make_bug_073_vaccine_doc_data,
    _make_proxy_cfg,
    _run_batch_and_measure,
    _setup_version_test_env,
    read_frontend_source,
)
import copy
import threading
from types import SimpleNamespace
import requests

from tomtat.cli import build_parser
from tomtat.config import (
    clamp_workers,
    get_llm_provider,
    get_openai_compat_config,
    get_pool_scaling,
    save_local_config_override,
)
from tomtat.llm import (
    LLMCancelledError,
    OpenAICompatClient,
    bind_cancel_event,
    bind_model_override,
    get_configured_models,
    get_rpd_status,
    probe_openai_compat,
)
from tomtat.llm.base import _classify_log_rpd_entry
from tomtat.llm.openai_compat import (
    _detect_missing_reasoning,
    _detect_model_downgrade,
    _is_canned_refusal,
    _try_parse_json_dict,
    _validate_and_normalize_schema,
)
from tomtat.prompts import ABSTRACT_SCHEMA, EXTRACT_SCHEMA, LABEL_EXTRACT_SCHEMA, LABEL_SCHEMA
from tomtat.services import batch_service
from tomtat.services.batch_service import BatchManager, make_client, reset_cached_client
from tomtat.services.file_service import FileService
from tomtat.web import create_app




def test_bug_078_pytest_isolated_from_repo_config_local_yaml(tmp_path: Path):
    """BUG-078: File cá nhân config.local.yaml ở gốc repo (vd provider: openai_compat)
    tuyệt đối không được rò vào load_config() khi chạy pytest, trong khi root=tmp_path vẫn nạp bình thường."""
    # 1. load_config() mặc định ở gốc repo phải luôn giữ nguyên mặc định của config.yaml ('gemini')
    repo_cfg = load_config()
    assert get_llm_provider(repo_cfg) == "gemini"
    assert "gemini-4-hydrogen" in get_configured_models(repo_cfg)

    # 2. load_config(root=tmp_path) vẫn nạp tmp_path/config.local.yaml bình thường
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    save_local_config_override(tmp_path, {"llm": {"provider": "openai_compat"}, "openai_compat": {"model": "gemini-deeper-analysis"}})
    local_cfg = load_config(root=tmp_path)
    assert get_llm_provider(local_cfg) == "openai_compat"
    assert get_configured_models(local_cfg) == ["gemini-deeper-analysis"]


def test_bug_079_proxy_context_deadline_steps_down_effort_and_disables_response_format(tmp_path: Path):
    """BUG-079 (cập nhật chủ đích bởi BUG-081 & BUG-146): Khi proxy trả HTTP 500 `context deadline exceeded`
    (hoặc `gemini stream stalled`), OpenAICompatClient phải nhận diện đúng lỗi quá hạn, GIỮ NGUYÊN
    `reasoning_effort` để bảo toàn chất lượng (BUG-081, không hạ xuống `low`), không bao giờ gửi
    `response_format` lên proxy (BUG-146: luôn chèn schema JSON gọn cuối prompt ngay từ lượt 1)
    và ghi log đầy đủ không kẹt `in_progress`."""
    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        max_retries=2,
        max_deadline_retries=2,
        reasoning_effort={"abstract": "high"},
        timeout_s=630.0,
    )
    client = OpenAICompatClient(cfg)
    captured: list[dict] = []
    replies = [
        _FakeResp(500, {"error": {"message": "context deadline exceeded", "type": "api_error"}}),
        _FakeResp(500, {"error": {"message": "gemini stream stalled: no data for 120s before the answer started"}}),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": '{"abstract": "Bản biên soạn thành công.", "note": "OK"}'}}],
            },
        ),
    ]

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        captured.append(copy.deepcopy(payload))
        return replies[len(captured) - 1]

    client._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "logs"
    res = client.generate_json("abstract", "Sys rules", "Văn bản gốc mẫu", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)

    assert res.data["abstract"] == "Bản biên soạn thành công."
    assert len(captured) == 3
    # Cả 3 lượt: GIỮ NGUYÊN high (BUG-081), tuyệt đối không gửi response_format (BUG-146) và luôn chèn schema gọn cuối prompt
    for idx in range(3):
        assert captured[idx]["reasoning_effort"] == "high"
        assert "response_format" not in captured[idx]
        user_msg = captured[idx]["messages"][-1]["content"]
        assert user_msg.startswith("Văn bản gốc mẫu")
        assert "ĐỊNH DẠNG ĐẦU RA JSON" in user_msg
        assert '"abstract"' in user_msg

    logs = sorted(log_dir.glob("*.json"))
    assert len(logs) == 3
    rec1 = json.loads(logs[0].read_text(encoding="utf-8"))
    rec2 = json.loads(logs[1].read_text(encoding="utf-8"))
    rec3 = json.loads(logs[2].read_text(encoding="utf-8"))
    assert rec1["in_progress"] is False
    assert rec1["action"] == "retry_deadline_exceeded"
    assert rec1["timeout_s"] == 630.0
    assert rec1["reasoning_effort"] == "high"
    assert "context deadline exceeded" in rec1["error"]
    assert "→" not in rec1["error"]
    assert rec2["in_progress"] is False
    assert rec2["action"] == "retry_deadline_exceeded"
    assert rec2["reasoning_effort"] == "high"
    assert "→" not in rec2["error"]
    assert rec3["status"] == "completed"
    assert rec3["reasoning_effort"] == "high"


def test_bug_079_client_read_timeout_does_not_crash_with_nameerror_and_retries_cleanly(tmp_path: Path):
    """BUG-079 (cập nhật chủ đích bởi BUG-081 & BUG-146): Khi client gặp `requests.ReadTimeout`, `requests.ConnectTimeout`
    hoặc ngoại lệ timeout tổng quát, tuyệt đối không được văng `NameError: name '_status_of' is not defined`
    hay để log kẹt `in_progress=True`; phải đóng log sạch, giữ nguyên `reasoning_effort`, không gửi
    `response_format` phía proxy và thử lại thành công."""
    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        max_retries=2,
        max_deadline_retries=2,
        reasoning_effort={"abstract": "medium"},
        timeout_s=630.0,
    )
    client = OpenAICompatClient(cfg)
    seen: list[dict] = []
    outcomes: list[object] = [
        requests.ReadTimeout("HTTPConnectionPool(host='127.0.0.1', port=4981): Read timed out. (read timeout=630.0)"),
        RuntimeError("upstream request timed out"),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": '{"abstract": "Phục hồi sau timeout.", "note": "OK"}'}}],
            },
        ),
    ]

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        seen.append(copy.deepcopy(payload))
        out = outcomes[len(seen) - 1]
        if isinstance(out, BaseException):
            raise out
        return out

    client._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "logs"
    res = client.generate_json("abstract", "Sys", "Nội dung gốc", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)

    assert res.data["abstract"] == "Phục hồi sau timeout."
    assert len(seen) == 3
    assert seen[0]["reasoning_effort"] == "medium"
    assert seen[1]["reasoning_effort"] == "medium"
    assert "response_format" not in seen[1]
    assert seen[2]["reasoning_effort"] == "medium"

    logs = sorted(log_dir.glob("*.json"))
    assert len(logs) == 3
    for lp in logs[:2]:
        rec = json.loads(lp.read_text(encoding="utf-8"))
        assert rec["in_progress"] is False
        assert rec["status"] == "error"
        assert rec["action"] == "retry_timeout"
        assert "Quá thời gian chờ" in rec["error"]

    # ConnectTimeout (là lớp con của cả ConnectionError lẫn Timeout trong requests) cũng phải retry được
    c2 = OpenAICompatClient(cfg)
    calls2 = 0

    def fake_connect_to(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal calls2
        calls2 += 1
        if calls2 == 1:
            raise requests.ConnectTimeout("connect timed out")
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": '{"abstract": "OK connect timeout.", "note": "OK"}'}}],
            },
        )

    c2._http_post = fake_connect_to  # type: ignore[method-assign]
    res2 = c2.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert calls2 == 2
    assert res2.data["abstract"] == "OK connect timeout."


def test_bug_079_inline_schema_when_response_format_disabled_and_timeout_headroom(tmp_path: Path):
    """BUG-079 / BUG-081: Trần `openai_compat.timeout_s` mặc định là 630s (> 300s mặc định của
    gemini-web-to-api và dư 30s cho proxy đã nới 10 phút); khi tắt `use_response_format`, payload
    phải chèn chỉ dẫn JSON Schema tiếng Việt gọn ở cuối user prompt và bỏ khóa `response_format`."""
    import yaml

    repo_root = PROJECT_ROOT
    repo_cfg = load_config()
    oc_default = get_openai_compat_config({})
    oc_repo = get_openai_compat_config(repo_cfg)
    assert oc_default["timeout_s"] == 630.0
    assert oc_repo["timeout_s"] == 630.0
    assert oc_repo["timeout_s"] > 300.0

    ex_path = repo_root / "config.local.gemini-web.example.yaml"
    ex_data = yaml.safe_load(ex_path.read_text(encoding="utf-8"))
    assert "use_response_format" not in ex_data["openai_compat"]
    assert float(ex_data["openai_compat"]["timeout_s"]) >= 630.0

    cfg = _make_proxy_cfg(tmp_path, reasoning_effort={"abstract": "medium"})
    client = OpenAICompatClient(cfg)
    payload = client._build_payload(
        model="gemini-deeper-analysis",
        step="abstract",
        system="Nguyên tắc hệ thống",
        prompt="Đoạn văn bản gốc cần tóm tắt.",
        schema=ABSTRACT_SCHEMA,
    )
    assert "response_format" not in payload
    user_msg = payload["messages"][-1]["content"]
    assert user_msg.startswith("Đoạn văn bản gốc cần tóm tắt.")
    assert "ĐỊNH DẠNG ĐẦU RA JSON" in user_msg
    assert '"abstract"' in user_msg
    assert "KHÔNG nhân đôi" in user_msg


def test_bug_080_detects_gemini_web_canned_refusal_steps_down_effort_and_retries_neutrally(tmp_path: Path):
    """BUG-080 (cập nhật chủ đích bởi BUG-081): Khi Gemini Web trả câu từ chối mẫu (canned refusal)
    thay vì JSON (như log thực tế S100089, S100084, S100157), OpenAICompatClient phải nhận diện đúng
    là từ chối của Gemini Web thay vì báo nhầm lỗi JSON schema, ghi rõ trích đoạn vào log, GIỮ NGUYÊN
    `reasoning_effort` (BUG-081), tắt `response_format` phía proxy và gửi gợi ý biên tập trung lập."""
    # 1. Kiểm tra nhận diện mẫu từ chối (cả 3 mẫu thực tế tiếng Việt + tiếng Anh) và không bắt nhầm
    assert _is_canned_refusal(
        "Tôi không thể giúp bạn việc đó, vì tôi chỉ là một mô hình ngôn ngữ nên không có khả năng hiểu cũng như trả lời yêu cầu đó."
    ) is True
    assert _is_canned_refusal(
        "Tôi chỉ là một công nghệ trí tuệ nhân tạo dựa trên văn bản, nên không thể trợ giúp về điều đó."
    ) is True
    assert _is_canned_refusal("Tôi không được lập trình để làm điều đó.") is True
    assert _is_canned_refusal("I'm just a language model, so I can't help with that.") is True
    assert _is_canned_refusal("I'm a text-based AI, and that is outside of my capabilities.") is True
    # Không bắt nhầm JSON hợp lệ có trích dẫn câu từ chối hoặc lỗi nói không xuất được JSON
    assert _is_canned_refusal('{"abstract": "Bài viết nhắc câu Tôi chỉ là một mô hình ngôn ngữ.", "note": "OK"}') is False
    assert _is_canned_refusal("Xin lỗi, tôi không trả về JSON được.") is False
    assert _is_canned_refusal("") is False

    # 2. Luồng retry khi gặp canned refusal trên Gemini Web
    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        max_retries=2,
        reasoning_effort={"abstract": "medium"},
    )
    client = OpenAICompatClient(cfg)
    captured: list[dict] = []
    replies = [
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [
                    {
                        "message": {
                            "content": "Tôi không thể giúp bạn việc đó, vì tôi chỉ là một mô hình ngôn ngữ nên không có khả năng hiểu cũng như trả lời yêu cầu đó.",
                            "reasoning_content": "Analyzing historical text...",
                        }
                    }
                ],
            },
        ),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [
                    {
                        "message": {
                            "content": '{"abstract": "Bản tóm tắt trung lập sau khi thử lại.", "note": "OK"}',
                        }
                    }
                ],
            },
        ),
    ]

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        captured.append(copy.deepcopy(payload))
        return replies[len(captured) - 1]

    client._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "work" / "S100089_REF" / "logs"
    res = client.generate_json("abstract", "Sys rules", "Nội dung lịch sử gốc", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)

    assert res.data["abstract"] == "Bản tóm tắt trung lập sau khi thử lại."
    assert len(captured) == 2
    assert captured[0]["reasoning_effort"] == "medium"
    assert "response_format" not in captured[0]
    # Lượt 2: GIỮ NGUYÊN medium (BUG-081), không gửi response_format và dùng khung biên tập trung lập
    assert captured[1]["reasoning_effort"] == "medium"
    assert "response_format" not in captured[1]
    retry_user_msg = captured[1]["messages"][-1]["content"]
    assert "BỐI CẢNH BIÊN TẬP TRUNG LẬP" in retry_user_msg
    assert "LƯU Ý SỬA ĐỊNH DẠNG JSON" not in retry_user_msg

    # Kiểm tra log trên đĩa và qua FileService.get_file_logs
    logs = sorted(log_dir.glob("*.json"))
    assert len(logs) == 2
    rec1 = json.loads(logs[0].read_text(encoding="utf-8"))
    assert rec1["status"] == "error"
    assert rec1["parsed_ok"] is False
    assert rec1["refusal_detected"] is True
    assert rec1["action"] == "retry_refusal"
    assert "Gemini Web từ chối trả lời" in rec1["error"]
    assert "→" not in rec1["error"]
    assert "chưa khớp schema" not in rec1["error"]

    logs_api = FileService(cfg).get_file_logs("S100089_REF")["logs"]
    refusal_entry = next(it for it in logs_api if it["action"] == "retry_refusal")
    assert refusal_entry["refusal_detected"] is True
    assert "Gemini Web từ chối trả lời" in refusal_entry["error"]

    # Kiểm tra modals.js hỗ trợ hiển thị badge riêng cho retry_refusal / refusal
    modals_src = read_frontend_source("modals")
    assert 'lg.action === "retry_refusal"' in modals_src
    assert 'lg.action === "refusal"' in modals_src

    # Lỗi refusal cuối cùng không bị _is_unrecoverable_batch_error chặn oan batch_auto_retries
    assert batch_service._is_unrecoverable_batch_error(rec1["error"]) is False


def test_bug_080_hardened_json_extractor_repairs_real_proxy_json_slips(tmp_path: Path):
    """BUG-080: Bộ trích xuất JSON phải sửa bền bỉ các lỗi định dạng thực tế của Gemini Web khi tắt
    response_format: dấu phẩy thừa, escape không hợp lệ (`\\_`, `\\*`), `[cite_end]`, ngoặc kép chưa
    escape trong trích dẫn tiếng Việt, nhiều khối `{...}` trong phản hồi, và báo rõ đầu phản hồi/rỗng."""
    # 1. Dấu phẩy thừa + escape markdown sai + [cite_end]
    raw_trailing_and_esc = (
        "Kết quả [cite_start]tóm tắt[cite_end] [cite: 1-3]:\n"
        '{"abstract": "Dòng 1 với ký hiệu \\_gạch\\_ và \\*sao\\*.", "note": "Xong",}'
    )
    parsed1 = _try_parse_json_dict(raw_trailing_and_esc, schema=ABSTRACT_SCHEMA)
    assert parsed1 is not None
    assert parsed1["abstract"] == r"Dòng 1 với ký hiệu \_gạch\_ và \*sao\*."
    assert parsed1["note"] == "Xong"

    # 2. Dấu ngoặc kép chưa escape trong trích dẫn tiếng Việt (kiểu S100089 TIME "HO CHI MINH")
    raw_unescaped_quotes = (
        '{"abstract": "Tạp chí TIME với tiêu đề "HO CHI MINH", có đoạn "You can kill 10", rất nổi tiếng.", '
        '"note": "Đã rút gọn "đúng chuẩn"."}'
    )
    parsed2 = _try_parse_json_dict(raw_unescaped_quotes, schema=ABSTRACT_SCHEMA)
    assert parsed2 is not None
    val2, err2 = _validate_and_normalize_schema(parsed2, ABSTRACT_SCHEMA)
    assert err2 is None and val2 is not None
    assert 'tiêu đề "HO CHI MINH"' in val2["abstract"]
    assert '"You can kill 10"' in val2["abstract"]

    # 3. Nhiều khối `{...}` trong đó khối đầu chỉ là ví dụ trong lời dẫn, khối sau mới khớp schema
    raw_multi = (
        'Lưu ý cấu trúc ví dụ {"foo": "bar"} chỉ để minh họa.\n'
        'Kết quả chính thức: {"abstract": "Nội dung chuẩn khớp schema.", "note": "OK"}'
    )
    parsed3 = _try_parse_json_dict(raw_multi, schema=ABSTRACT_SCHEMA)
    assert parsed3 is not None
    assert parsed3["abstract"] == "Nội dung chuẩn khớp schema."

    # 4. Bọc mảng 1 phần tử `[{...}]`
    parsed4 = _try_parse_json_dict('[{"abstract": "Bọc trong mảng.", "note": "OK"}]', schema=ABSTRACT_SCHEMA)
    assert parsed4 is not None and parsed4["abstract"] == "Bọc trong mảng."

    # 5. Phản hồi rỗng / văn bản không phải JSON ghi rõ lý do + trích đoạn đầu phản hồi
    cfg = _make_proxy_cfg(tmp_path, max_retries=0)
    client = OpenAICompatClient(cfg)
    client._http_post = lambda *a, **kw: _FakeResp(  # type: ignore[method-assign]
        200, {"model": "gemini-4-neon", "choices": [{"message": {"content": "   "}}]}
    )
    with pytest.raises(LLMError) as exc_empty:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "rỗng" in str(exc_empty.value)

    client._http_post = lambda *a, **kw: _FakeResp(  # type: ignore[method-assign]
        200, {"model": "gemini-4-neon", "choices": [{"message": {"content": "Đây là đoạn văn thường không có ngoặc nhọn."}}]}
    )
    with pytest.raises(LLMError) as exc_plain:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "đầu phản hồi:" in str(exc_plain.value)
    assert "Đây là đoạn văn thường" in str(exc_plain.value)


def test_bug_081_preserves_reasoning_effort_on_retry_and_supports_extended_timeout(tmp_path: Path, monkeypatch):
    """BUG-081: Ưu tiên chất lượng — OpenAICompatClient tuyệt đối không hạ `reasoning_effort` xuống
    `low` (hay bất kỳ mức thấp hơn nào) khi retry do timeout/deadline/refusal; đồng thời trần
    `timeout_s` mặc định là 630s và Web API / UI chấp nhận cấu hình `timeout_s` tới 1800s."""
    # 1. API /api/provider/config chấp nhận timeout_s tới 1800s và từ chối > 1800s
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = load_config(root=tmp_path)
    cfg["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    app = create_app(cfg, mock=False)
    tc = app.test_client()

    r_ok = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"timeout_s": 930}},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["provider_info"]["timeout_s"] == 930.0

    r_max = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"timeout_s": 1800}},
    )
    assert r_max.status_code == 200
    assert r_max.get_json()["provider_info"]["timeout_s"] == 1800.0

    r_over = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"timeout_s": 1801}},
    )
    assert r_over.status_code == 400
    assert "1800" in r_over.get_json()["error"]

    # 2. UI provider.js cho phép đặt max="1800" và mặc định 630
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'max="1800"' in prov_js
    assert 'value="630"' in prov_js


def test_bug_082_detects_missing_reasoning_warns_and_enforces_require_reasoning(tmp_path: Path):
    """BUG-082: Phát hiện phản hồi Proxy Web bị mất pha suy luận (reasoning_text trống dù
    reasoning_effort='medium'/'high'): cảnh báo trong log & FileService (kể cả log cũ), và từ chối
    kết quả sau khi thử lại (giữ nguyên reasoning_effort theo BUG-081) khi bật `require_reasoning=True`."""
    # 1. Helper _detect_missing_reasoning
    assert _detect_missing_reasoning("gemini-deeper-analysis", "medium", "")[0] is True
    assert _detect_missing_reasoning("gemini-deeper-analysis", "high", "   \n")[0] is True
    assert _detect_missing_reasoning("gemini-deeper-analysis", "medium", "Analyzing text...")[0] is False
    assert _detect_missing_reasoning("gemini-deeper-analysis", "low", "")[0] is False
    assert _detect_missing_reasoning("gemini-deeper-analysis", None, "")[0] is False

    # 2. require_reasoning=False (mặc định): vẫn hoàn tất nhưng gắn cờ cảnh báo rõ trong log và LLMResult
    cfg_warn = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        require_reasoning=False,
        reasoning_effort={"abstract": "medium"},
        max_retries=1,
    )
    c_warn = OpenAICompatClient(cfg_warn)
    c_warn._http_post = lambda *a, **kw: _FakeResp(  # type: ignore[method-assign]
        200,
        {
            "model": "gemini-deeper-analysis",
            "requested_model": "gemini-deeper-analysis",
            "choices": [{"message": {"content": '{"abstract": "Bản nháp chạy nhanh không thinking.", "note": "OK"}'}}],
        },
    )
    log_dir = tmp_path / "work" / "S99082_WARN" / "logs"
    res = c_warn.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)
    assert res.missing_reasoning is True
    assert "0 ký tự suy luận" in res.missing_reasoning_warning

    rec_files = sorted(log_dir.glob("*.json"))
    assert len(rec_files) == 1
    rec = json.loads(rec_files[0].read_text(encoding="utf-8"))
    assert rec["status"] == "completed"
    assert rec["missing_reasoning"] is True
    assert "reasoning_effort='medium'" in rec["missing_reasoning_warning"]

    # FileService.get_file_logs đọc được cả log mới lẫn suy luận ngược cho log cũ chưa có trường missing_reasoning
    legacy_log = copy.deepcopy(rec)
    legacy_log.pop("missing_reasoning", None)
    legacy_log.pop("missing_reasoning_warning", None)
    legacy_dir = tmp_path / "work" / "S99082_LEGACY" / "logs"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "20261125-160000-000000_abstract_1_t1.json").write_text(
        json.dumps(legacy_log, ensure_ascii=False), encoding="utf-8"
    )
    legacy_items = FileService(cfg_warn).get_file_logs("S99082_LEGACY")["logs"]
    assert len(legacy_items) == 1
    assert legacy_items[0]["missing_reasoning"] is True
    assert "0 ký tự suy luận" in legacy_items[0]["missing_reasoning_warning"]
    assert legacy_items[0]["reasoning_effort"] == "medium"

    # 3. require_reasoning=True: thử lại giữ nguyên reasoning_effort; nếu retry có reasoning thì thành công
    cfg_strict = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        require_reasoning=True,
        reasoning_effort={"abstract": "medium"},
        max_retries=1,
    )
    c_retry = OpenAICompatClient(cfg_strict)
    seen_payloads: list[dict] = []
    seq = [
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": '{"abstract": "Không thinking.", "note": "OK"}'}}],
            },
        ),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [
                    {
                        "message": {
                            "content": '{"abstract": "Bản chuẩn có thinking.", "note": "OK"}',
                            "reasoning_content": "Condensing Vietnamese article carefully...",
                        }
                    }
                ],
            },
        ),
    ]

    def fake_retry_post(url, *, headers, payload, timeout_s, cancel_ev):
        seen_payloads.append(copy.deepcopy(payload))
        return seq[len(seen_payloads) - 1]

    c_retry._http_post = fake_retry_post  # type: ignore[method-assign]
    log_dir_r = tmp_path / "work" / "S99082_RETRY" / "logs"
    res_ok = c_retry.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_dir_r, attempt=1)
    assert res_ok.data["abstract"] == "Bản chuẩn có thinking."
    assert res_ok.missing_reasoning is False
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["reasoning_effort"] == "medium"
    assert seen_payloads[1]["reasoning_effort"] == "medium"
    r_logs = sorted(log_dir_r.glob("*.json"))
    assert json.loads(r_logs[0].read_text(encoding="utf-8"))["action"] == "retry_missing_reasoning"
    assert json.loads(r_logs[1].read_text(encoding="utf-8"))["status"] == "completed"

    # 4. require_reasoning=True và cả 2 lượt đều trống reasoning -> từ chối, ném LLMError
    c_fail = OpenAICompatClient(cfg_strict)
    c_fail._http_post = lambda *a, **kw: _FakeResp(  # type: ignore[method-assign]
        200,
        {
            "model": "gemini-deeper-analysis",
            "requested_model": "gemini-deeper-analysis",
            "choices": [{"message": {"content": '{"abstract": "Mất thinking.", "note": "OK"}'}}],
        },
    )
    log_dir_f = tmp_path / "work" / "S99082_FAIL" / "logs"
    with pytest.raises(LLMError) as exc_mr:
        c_fail.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_dir_f, attempt=1)
    assert "require_reasoning=true" in str(exc_mr.value)
    f_logs = sorted(log_dir_f.glob("*.json"))
    assert len(f_logs) == 2
    assert json.loads(f_logs[-1].read_text(encoding="utf-8"))["action"] == "missing_reasoning"
    assert batch_service._is_unrecoverable_batch_error(str(exc_mr.value)) is True
    assert batch_service._is_proxy_quality_stop_error(str(exc_mr.value)) is True


def test_bug_082_batch_stops_early_and_pipeline_flags_and_web_contract(tmp_path: Path, monkeypatch):
    """BUG-082:
    1. BatchManager dừng khẩn cấp đợt chạy hàng loạt ngay khi gặp lỗi `require_reasoning=true`
       hoặc `strict_model=true` (không chạy mù các file còn lại trong hàng đợi).
    2. Pipeline `_sync_missing_reasoning_flag` gắn cờ cảnh báo khi thiếu Thinking và tự gỡ khi chạy lại có Thinking.
    3. Web API `/api/provider/config` + `/api/provider/status` + UI (`provider.js`, `index.html`, `modals.js`) hỗ trợ đầy đủ."""
    from tomtat.pipeline import _sync_missing_reasoning_flag

    # 1. Pipeline flag sync
    st: dict = {"flags": []}
    _sync_missing_reasoning_flag(st, "Biên soạn", True)
    assert any("Thiếu suy luận (Thinking) ở bước Biên soạn" in f for f in st["flags"])
    _sync_missing_reasoning_flag(st, "Biên soạn", False)
    assert not any("Thiếu suy luận (Thinking) ở bước Biên soạn" in f for f in st["flags"])

    # 2. BatchManager fail-fast trên lỗi khóa chất lượng Proxy (require_reasoning / strict_model)
    cfg = _make_proxy_cfg(tmp_path, require_reasoning=True, strict_model=True, max_workers=1)
    f1 = tmp_path / "input" / "S1.docx"
    f2 = tmp_path / "input" / "S2.docx"
    f3 = tmp_path / "input" / "S3.docx"
    for fp in (f1, f2, f3):
        fp.write_bytes(b"fake")

    called: list[str] = []

    def fake_process_file(docx_path, _cfg, _client, **kwargs):
        called.append(docx_path.stem)
        return {
            "skipped": False,
            "state": {"status": "loi"},
            "error": (
                "Proxy trả về 0 ký tự suy luận (reasoning_text trống) cho 'gemini-deeper-analysis' "
                "dù đang yêu cầu reasoning_effort='medium' (đang bật require_reasoning=true nên từ chối kết quả không có Thinking)."
            ),
        }

    monkeypatch.setattr(batch_service, "process_file", fake_process_file)
    mgr = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: {"S1": f1, "S2": f2, "S3": f3},
    )
    res_start = mgr.start(["S1", "S2", "S3"], concurrency=1, use_mock=False)
    assert res_start["ok"] is True
    deadline = time.time() + 5.0
    while mgr.status().get("active") and time.time() < deadline:
        time.sleep(0.02)
    assert called == ["S1"]
    assert "S1" in mgr.errors
    assert "S2" not in mgr.errors and "S3" not in mgr.errors

    # Cũng dừng khẩn cấp cho strict_model=true
    assert batch_service._is_proxy_quality_stop_error(
        "Proxy báo model yêu cầu 'gemini-deeper-analysis' đã bị Google Web chuyển/hạ cấp âm thầm sang 'gemini-everyday-help'. (đang bật strict_model=true nên từ chối kết quả hạ cấp)."
    ) is True

    # 3. Web API & UI contract
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    app = create_app(cfg_web, mock=False)
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"require_reasoning": True}},
    )
    assert r_save.status_code == 200
    assert r_save.get_json()["provider_info"]["require_reasoning"] is True

    r_stat = tc.get("/api/provider/status")
    assert r_stat.status_code == 200
    assert r_stat.get_json()["openai_compat"]["require_reasoning"] is True

    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    modals_js = read_frontend_source("modals")
    idx_html = (repo_root / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "chk-proxy-require-reasoning" in prov_js
    assert "proxy-thinking-badge" in prov_js and "proxy-thinking-badge" in idx_html
    assert "retry_missing_reasoning" in modals_js
    assert "Thiếu Thinking" in modals_js
    assert "missing_reasoning_warning" in modals_js


def test_bug_088_canned_refusal_variants_retroactive_logs_and_deadline_retry_cap(tmp_path: Path):
    """BUG-088:
    1. `_is_canned_refusal` phải nhận diện câu từ chối mới của Gemini Web trên `S99228`
       ('Yêu cầu của bạn nằm ngoài khả năng tôi được lập trình. Tôi chỉ có thể tạo văn bản.')
       và các biến thể tiếng Anh tương ứng, đồng thời không bắt nhầm JSON hợp lệ.
    2. `FileService.get_file_logs` suy luận ngược `refusal_detected=True` và `action='refusal'`
       cho các file log Proxy cũ bị gán nhầm `invalid_json`.
    3. Khi `use_response_format=False` ngay từ đầu và `max_deadline_retries=1`, gặp 2 lần
       `context deadline exceeded` liên tiếp phải dừng sớm sau 2 lượt (không đốt lượt 3) và
       chuyển sang fallback model nếu có, vẫn giữ nguyên `reasoning_effort` (BUG-081).
    4. Khi đã gặp deadline rồi lượt cuối bị canned refusal, thông báo lỗi ghi nhận cả từ chối
       lẫn tiền sử quá hạn phía proxy."""
    # 1. Nhận diện mẫu canned refusal mới + biến thể tiếng Anh
    real_s99228_reply = "Yêu cầu của bạn nằm ngoài khả năng tôi được lập trình. Tôi chỉ có thể tạo văn bản."
    real_s99153_reply = "Là một mô hình ngôn ngữ, tôi không được thiết kế để trợ giúp về điều đó."
    assert _is_canned_refusal(real_s99228_reply) is True
    assert _is_canned_refusal(real_s99153_reply) is True
    assert _is_canned_refusal("Your request is outside what I'm programmed to do. I can only generate text.") is True
    assert _is_canned_refusal("As a language model, I'm not designed to help with that.") is True
    assert _is_canned_refusal("I can only produce text.") is True
    assert _is_canned_refusal('{"abstract": "Tôi chỉ có thể tạo văn bản trích dẫn.", "note": "OK"}') is False
    assert _is_canned_refusal("Xin lỗi, tôi không xuất JSON được.") is False

    # 2. Suy luận ngược cho log cũ như S99228 try #3 trong FileService.get_file_logs
    cfg_log = _make_proxy_cfg(tmp_path, model="gemini-deeper-analysis", use_response_format=False)
    old_log_dir = tmp_path / "work" / "S99228_OLD" / "logs"
    old_log_dir.mkdir(parents=True, exist_ok=True)
    (old_log_dir / "20261126-160444-414727_label_extract_1_t3.json").write_text(
        json.dumps(
            {
                "step": "label_extract",
                "attempt": 1,
                "net_try": 3,
                "provider": "openai_compat",
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "in_progress": False,
                "status": "error",
                "action": "invalid_json",
                "response_text": real_s99228_reply,
                "error": f'JSON trả về từ proxy chưa khớp schema (đầu phản hồi: "{real_s99228_reply}").',
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    items = FileService(cfg_log).get_file_logs("S99228_OLD")["logs"]
    assert len(items) == 1
    assert items[0]["refusal_detected"] is True
    assert items[0]["action"] == "refusal"

    # 3. Khi use_response_format=False và max_retries=2, max_deadline_retries=1:
    #    chỉ gọi tối đa 2 lần trên model bị deadline liên tiếp rồi dừng (hoặc sang fallback_models)
    cfg_cap = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-backup"],
        use_response_format=False,
        max_retries=2,
        max_deadline_retries=1,
        reasoning_effort={"label_extract": "medium"},
    )
    client = OpenAICompatClient(cfg_cap)
    seen: list[dict] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        seen.append(copy.deepcopy(payload))
        if payload["model"] == "gemini-deeper-analysis":
            return _FakeResp(500, {"error": {"message": "context deadline exceeded", "type": "api_error"}})
        return _FakeResp(
            200,
            {
                "model": "gemini-backup",
                "requested_model": "gemini-backup",
                "choices": [
                    {
                        "message": {
                            "content": '{"abstract": "Fallback thành công.", "note": "OK"}',
                            "reasoning_content": "Analyzing fallback...",
                        }
                    }
                ],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "work" / "S99228_CAP" / "logs"
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-backup"
    assert res.data["abstract"] == "Fallback thành công."
    deeper_calls = [p for p in seen if p["model"] == "gemini-deeper-analysis"]
    assert len(deeper_calls) == 2
    assert all(p["reasoning_effort"] == "medium" for p in deeper_calls)
    logs_cap = sorted(log_dir.glob("*.json"))
    assert json.loads(logs_cap[0].read_text(encoding="utf-8"))["action"] == "retry_deadline_exceeded"
    rec_stop = json.loads(logs_cap[1].read_text(encoding="utf-8"))
    assert rec_stop["action"] == "deadline_exceeded"
    assert "dừng thử lại sớm" in rec_stop["error"]

    # 4. Lượt 1 deadline + lượt 2 & 3 canned refusal mới -> nhận diện refusal + ghi chú tiền sử deadline
    cfg_mix = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        fallback_models=[],
        use_response_format=False,
        max_retries=2,
        max_deadline_retries=1,
        reasoning_effort={"abstract": "medium"},
    )
    c_mix = OpenAICompatClient(cfg_mix)
    mix_seq = [
        _FakeResp(500, {"error": {"message": "context deadline exceeded"}}),
        _FakeResp(200, {"model": "gemini-deeper-analysis", "choices": [{"message": {"content": real_s99228_reply}}]}),
        _FakeResp(200, {"model": "gemini-deeper-analysis", "choices": [{"message": {"content": real_s99228_reply}}]}),
    ]
    idx = {"n": 0}

    def fake_mix(url, *, headers, payload, timeout_s, cancel_ev):
        r = mix_seq[idx["n"]]
        idx["n"] += 1
        return r

    c_mix._http_post = fake_mix  # type: ignore[method-assign]
    log_dir_mix = tmp_path / "work" / "S99228_MIX" / "logs"
    with pytest.raises(LLMError) as exc_mix:
        c_mix.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_dir_mix, attempt=1)
    msg = str(exc_mix.value)
    assert "Gemini Web từ chối trả lời" in msg
    assert "trước đó đã gặp quá thời gian chờ phía proxy" in msg
    assert batch_service._is_proxy_deadline_batch_error(msg) is True
    mix_logs = sorted(log_dir_mix.glob("*.json"))
    assert json.loads(mix_logs[1].read_text(encoding="utf-8"))["refusal_detected"] is True
    assert json.loads(mix_logs[2].read_text(encoding="utf-8"))["action"] == "refusal"


def test_bug_088_batch_proxy_deadline_circuit_breaker_stops_after_consecutive_timeouts(tmp_path: Path, monkeypatch):
    """BUG-088 (cập nhật mặc định bởi BUG-089): Khi người dùng chủ động bật `deadline_breaker_threshold=2`,
    nếu Proxy Web có 2 file liên tiếp thất bại vì quá thời gian chờ phía proxy (kể cả kết hợp deadline + refusal),
    BatchManager phải kích hoạt cầu dao dừng ngay toàn bộ batch, chuyển file #1 đang chờ auto-retry sang errors
    và không chạy các file còn lại; nhưng nếu có 1 file thành công xen giữa thì phải reset bộ đếm."""
    cfg = _make_proxy_cfg(tmp_path, max_workers=1, deadline_breaker_threshold=2)
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.0
    stems = ["S1", "S2", "S3", "S4"]
    files = {}
    for s in stems:
        fp = tmp_path / "input" / f"{s}.docx"
        fp.write_bytes(b"fake")
        files[s] = fp

    # Kịch bản A: S1 & S2 liên tiếp dính deadline -> ngắt cầu dao ngay sau S2, không chạy S3/S4 và không retry S1
    called_a: list[str] = []

    def fake_proc_a(docx_path, _cfg, _client, **kwargs):
        called_a.append(docx_path.stem)
        if docx_path.stem == "S1":
            return {
                "skipped": False,
                "state": {"status": "loi"},
                "error": "Quá thời gian chờ phía proxy (HTTP 500, gemini-deeper-analysis, 600.0s): context deadline exceeded",
            }
        return {
            "skipped": False,
            "state": {"status": "loi"},
            "error": (
                'Gemini Web từ chối trả lời (gemini-deeper-analysis, nghi bộ lọc an toàn/bản quyền của Gemini Web): '
                '"Yêu cầu của bạn nằm ngoài khả năng tôi được lập trình. Tôi chỉ có thể tạo văn bản." '
                "(trước đó đã gặp quá thời gian chờ phía proxy)"
            ),
        }

    monkeypatch.setattr(batch_service, "process_file", fake_proc_a)
    mgr_a = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: files,
    )
    assert mgr_a.start(stems, concurrency=1, use_mock=False)["ok"] is True
    deadline = time.time() + 5.0
    while mgr_a.status().get("active") and time.time() < deadline:
        time.sleep(0.02)

    assert called_a == ["S1", "S2"]
    assert "S1" in mgr_a.errors
    assert "S2" in mgr_a.errors
    assert "Cầu dao Proxy Web" in mgr_a.errors["S2"]
    assert "S3" not in mgr_a.errors and "S4" not in mgr_a.errors

    # Kịch bản B: S1 deadline -> S2 thành công (reset bộ đếm) -> S3 deadline -> S4 vẫn phải chạy bình thường
    called_b: list[str] = []

    def fake_proc_b(docx_path, _cfg, _client, **kwargs):
        s = docx_path.stem
        called_b.append(s)
        if s in ("S1", "S3") and called_b.count(s) == 1:
            return {
                "skipped": False,
                "state": {"status": "loi"},
                "error": "Quá thời gian chờ phía proxy (HTTP 500, gemini-deeper-analysis, 240.0s): gemini stream stalled",
            }
        return {"skipped": False, "state": {"status": "cho_duyet"}, "error": ""}

    monkeypatch.setattr(batch_service, "process_file", fake_proc_b)
    mgr_b = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: files,
    )
    assert mgr_b.start(stems, concurrency=1, use_mock=False)["ok"] is True
    deadline = time.time() + 5.0
    while mgr_b.status().get("active") and time.time() < deadline:
        time.sleep(0.02)

    assert set(stems).issubset(set(called_b))
    assert mgr_b.err_count == 0
    assert sorted(mgr_b.completed_stems) == sorted(stems)


def test_bug_089_proxy_deadline_runs_batch_to_completion_by_default_and_transient_disconnect_retries(
    tmp_path: Path, monkeypatch
):
    """BUG-089:
    1. Theo yêu cầu người dùng, mặc định `openai_compat.deadline_breaker_threshold == 0`: khi 2+ file
       liên tiếp lỗi `gemini stream stalled` / `context deadline exceeded`, BatchManager TUYỆT ĐỐI
       không dừng ngang đợt chạy — vẫn chạy hết toàn bộ các file còn lại và chạy vòng tự thử lại.
    2. Lỗi đứt kết nối tạm thời giữa chừng (`RemoteDisconnected` / `Connection aborted.`) không cách ly
       vĩnh viễn endpoint và không chặn auto-retry; lỗi `ConnectionRefusedError` thật vẫn cách ly & failover."""
    from tomtat.llm.openai_compat import _is_transient_connection_drop

    # 1. Mặc định deadline_breaker_threshold == 0 trong cả code & config.yaml
    assert get_openai_compat_config({})["deadline_breaker_threshold"] == 0
    assert get_openai_compat_config(load_config())["deadline_breaker_threshold"] == 0

    cfg = _make_proxy_cfg(tmp_path, max_workers=2)
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.0
    stems = ["S1", "S2", "S3", "S4"]
    files = {}
    for s in stems:
        fp = tmp_path / "input" / f"{s}.docx"
        fp.write_bytes(b"fake")
        files[s] = fp

    attempts: dict[str, int] = {}

    def fake_proc(docx_path, _cfg, _client, **kwargs):
        s = docx_path.stem
        attempts[s] = attempts.get(s, 0) + 1
        if s in ("S1", "S2"):
            return {
                "skipped": False,
                "state": {"status": "loi"},
                "error": (
                    "Quá thời gian chờ phía proxy (HTTP 500, gemini-deeper-analysis, 182.4s): "
                    "after 2 attempts: gemini stream stalled: no initial thinking or answer for 1m30s"
                ),
            }
        return {"skipped": False, "state": {"status": "cho_duyet"}, "error": ""}

    monkeypatch.setattr(batch_service, "process_file", fake_proc)
    mgr = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: files,
    )
    assert mgr.start(stems, concurrency=2, use_mock=False)["ok"] is True
    deadline = time.time() + 5.0
    while mgr.status().get("active") and time.time() < deadline:
        time.sleep(0.02)

    # S3 và S4 PHẢI chạy hoàn tất (không bị dừng ngang sau S1, S2), và S1/S2 được thử lại đủ vòng auto-retry
    assert sorted(mgr.completed_stems) == ["S3", "S4"]
    assert sorted(mgr.errors.keys()) == ["S1", "S2"]
    assert attempts["S1"] == 2 and attempts["S2"] == 2
    assert attempts["S3"] == 1 and attempts["S4"] == 1
    assert "Cầu dao Proxy Web" not in mgr.errors["S1"]
    assert "Cầu dao Proxy Web" not in mgr.errors["S2"]

    # 2. Phân biệt RemoteDisconnected tạm thời vs ConnectionRefusedError thật
    drop_exc = requests.ConnectionError("('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))")
    refused_exc = requests.ConnectionError("HTTPConnectionPool(host='127.0.0.1', port=4981): Max retries exceeded (Caused by NewConnectionError: [WinError 10061] Connection refused)")
    assert _is_transient_connection_drop(drop_exc) is True
    assert _is_transient_connection_drop(refused_exc) is False

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg_drop = _make_proxy_cfg(tmp_path, base_url=ep1, base_urls=[ep1, ep2], max_retries=1)
    client = OpenAICompatClient(cfg_drop)
    calls = {"n": 0}

    def fake_drop_then_ok(url, *, headers, payload, timeout_s, cancel_ev):
        calls["n"] += 1
        if calls["n"] == 1:
            raise drop_exc
        return _FakeResp(
            200,
            {
                "model": "gemini-4-neon",
                "requested_model": "gemini-4-neon",
                "choices": [{"message": {"content": '{"abstract": "Hồi phục sau RemoteDisconnected.", "note": "OK"}'}}],
            },
        )

    client._http_post = fake_drop_then_ok  # type: ignore[method-assign]
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res.data["abstract"] == "Hồi phục sau RemoteDisconnected."
    assert calls["n"] == 2
    # Không cách ly vĩnh viễn endpoint #1 chỉ vì 1 lần RemoteDisconnected tạm thời
    assert all(not st["disabled"] for st in client.get_endpoints_status())

    # Nếu đứt kết nối liên tiếp hết retry -> thông báo lỗi KHÔNG bị _is_unrecoverable_batch_error chặn auto-retry
    client_fail = OpenAICompatClient(_make_proxy_cfg(tmp_path, base_url=ep1, max_retries=0))
    client_fail._http_post = lambda *a, **kw: (_ for _ in ()).throw(drop_exc)  # type: ignore[method-assign]
    with pytest.raises(LLMError) as exc_drop_final:
        client_fail.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "bị ngắt đột ngột" in str(exc_drop_final.value)
    assert batch_service._is_unrecoverable_batch_error(str(exc_drop_final.value)) is False


def test_bug_090_retry_until_draft_loops_transient_errors_until_all_have_drafts(tmp_path: Path, monkeypatch):
    """BUG-090:
    1. Khi bật `openai_compat.retry_until_draft=True` (kể cả khi `batch_auto_retries=1`), BatchManager
       phải tự động chạy bù nhiều vòng cho mọi file gặp lỗi tạm thời (`gemini stream stalled`,
       `RemoteDisconnected`, phản hồi rỗng, lỗi JSON...) cho tới khi TẤT CẢ file hợp lệ đều có bản nháp;
       KHÔNG tự chạy lại các file đã sinh xong bản nháp (`has_abstract=True`) nhưng chỉ còn lỗi cơ học
       để người dùng tự xem/chạy lại sau nếu muốn.
    2. Lỗi cố định (`DocxError`, `require_reasoning=true` khi cạn mọi tài khoản) hoặc bấm `stop()`
       vẫn dừng sạch, không treo vòng lặp vô hạn.
    3. Web API `/api/provider/config`, `/api/provider/status` và UI (`provider.js`, `batch.js`, `index.html`)
       hỗ trợ đầy đủ `retry_until_draft` và `retry_pause_remaining_s`."""
    from tomtat.docx_io import DocxError

    # 1. Mặc định config.yaml giữ retry_until_draft=False (an toàn), config.local.gemini-web.example.yaml bật True
    assert get_openai_compat_config({})["retry_until_draft"] is False
    assert get_openai_compat_config(load_config())["retry_until_draft"] is False

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        max_workers=2,
        retry_until_draft=True,
    )
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.0

    stems = ["S1", "S2", "S3", "S4"]
    files = {}
    for s in stems:
        fp = tmp_path / "input" / f"{s}.docx"
        fp.write_bytes(b"fake")
        files[s] = fp

    attempts: dict[str, int] = {}

    def fake_proc(docx_path, _cfg, _client, **kwargs):
        s = docx_path.stem
        attempts[s] = attempts.get(s, 0) + 1
        n = attempts[s]
        if s == "S1" and n <= 4:
            return {
                "skipped": False,
                "state": {"status": "loi"},
                "error": "Quá thời gian chờ phía proxy (HTTP 500, gemini-deeper-analysis, 182.4s): gemini stream stalled",
            }
        if s == "S2":
            # Đã sinh được bản nháp nhưng còn lỗi cơ học -> KHÔNG tự chạy lại (để người dùng tự xử lý/chạy lại sau)
            return {
                "skipped": False,
                "state": {
                    "status": "chua_xu_ly",
                    "abstract": {"text": "Bản nháp có lỗi cơ học."},
                    "checks": {"n_errors": 1},
                },
                "error": "",
            }
        if s == "S3" and n == 1:
            return {
                "skipped": False,
                "state": {"status": "loi"},
                "error": "Kết nối tới proxy (Proxy (127.0.0.1:4981)) bị ngắt đột ngột giữa chừng (gemini-4-neon): RemoteDisconnected",
            }
        return {
            "skipped": False,
            "state": {"status": "da_co_nhap", "abstract": {"text": "Bản nháp chuẩn."}, "checks": {"n_errors": 0}},
            "error": "",
        }

    monkeypatch.setattr(batch_service, "process_file", fake_proc)
    mgr = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: files,
    )
    assert mgr.start(stems, concurrency=2, use_mock=False)["ok"] is True
    deadline = time.time() + 5.0
    while mgr.status().get("active") and time.time() < deadline:
        time.sleep(0.02)

    st_final = mgr.status()
    assert st_final["active"] is False
    assert st_final["err_count"] == 0
    assert st_final["done_count"] == 4
    assert sorted(mgr.completed_stems) == sorted(stems)
    assert attempts["S1"] == 5  # vượt xa batch_auto_retries=1 cho tới khi có nháp
    assert attempts["S2"] == 1  # đã có bản nháp nhưng còn lỗi cơ học -> KHÔNG tự chạy lại
    assert attempts["S3"] == 2
    assert attempts["S4"] == 1
    assert st_final["retry_round"] >= 4
    assert st_final["retry_until_draft"] is True

    # 2. Lỗi không thể hồi phục (DocxError) không bị lặp vô hạn
    bad_attempts = {"S_BAD": 0}

    def fake_bad_docx(docx_path, _cfg, _client, **kwargs):
        bad_attempts[docx_path.stem] = bad_attempts.get(docx_path.stem, 0) + 1
        raise DocxError("File .docx hỏng cấu trúc bảng.")

    monkeypatch.setattr(batch_service, "process_file", fake_bad_docx)
    f_bad = tmp_path / "input" / "S_BAD.docx"
    f_bad.write_bytes(b"bad")
    mgr_bad = batch_service.BatchManager(
        cfg,
        client_factory=lambda _c, force_mock=False: OpenAICompatClient(_c),
        files_resolver=lambda _c: {"S_BAD": f_bad},
    )
    assert mgr_bad.start(["S_BAD"], concurrency=1, use_mock=False)["ok"] is True
    deadline2 = time.time() + 5.0
    while mgr_bad.status().get("active") and time.time() < deadline2:
        time.sleep(0.02)
    assert bad_attempts["S_BAD"] == 1
    assert "S_BAD" in mgr_bad.errors

    # 3. Web API & UI contract
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    app = create_app(cfg_web, mock=False)
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"retry_until_draft": True}},
    )
    assert r_save.status_code == 200
    assert r_save.get_json()["provider_info"]["retry_until_draft"] is True

    r_stat = tc.get("/api/provider/status")
    assert r_stat.status_code == 200
    assert r_stat.get_json()["openai_compat"]["retry_until_draft"] is True

    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    batch_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    idx_html = (repo_root / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "chk-proxy-retry-until-draft" in prov_js
    assert "proxy-retry-badge" in prov_js and "proxy-retry-badge" in idx_html
    assert "retry_pause_remaining_s" in batch_js
    assert "retry_until_draft" in batch_js


def test_bug_091_live_proxy_endpoint_tracking_waiting_pace_and_probe_preserves_thinking_quarantine(
    tmp_path: Path, monkeypatch
):
    """BUG-091:
    1. `OpenAICompatClient.get_endpoints_status()` phải theo dõi chính xác `active_stem`, `active_step`
       và `short_label` (`TK#1 :4981`, `TK#2 :4982`) trong lúc gọi API và xóa sạch ngay khi xong.
    2. Khi luồng đang chờ tài khoản rảnh (`phase == 'waiting_pace'`) trên pool >= 2 tài khoản, log
       không được gán nhầm `key_label` của cổng #1 đang bị cách ly (phải ghi `'Chờ tài khoản Proxy rảnh'`),
       và `modals.js` phải hiển thị badge chờ thay vì báo nhầm `'Đang gọi Gemini API trực tiếp...'`.
    3. `GET /api/provider/status?check_proxy=1` chỉ gỡ cách ly `connection`/`session_expired`/`auth` khi
       `GET /models` báo 200 OK, TUYỆT ĐỐI không tự gỡ cách ly `missing_reasoning` hoặc `downgrade`.
    4. `/api/files`, `/api/file/<stem>/logs`, `BatchManager.status()` và UI hiển thị rõ tài khoản Proxy
       nào đang chạy file nào."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        require_reasoning=True,
        max_retries=0,
        max_workers=2,
    )
    client = OpenAICompatClient(cfg)

    # 1. Cách ly EP1 do missing_reasoning -> gọi S99145 trên EP2 -> kiểm tra active_stem & waiting_pace trên S99069
    client._quarantine_endpoint(client._endpoints[0], "missing_reasoning", "Thiếu Thinking")

    in_ep2 = threading.Event()
    release_ep2 = threading.Event()

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        assert ":4982/" in url
        in_ep2.set()
        release_ep2.wait(timeout=3.0)
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [
                    {
                        "message": {
                            "content": '{"abstract": "OK.", "note": "OK"}',
                            "reasoning_content": "Thinking on account 2...",
                        }
                    }
                ],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    log_s1 = tmp_path / "work" / "S99145" / "logs"
    log_s2 = tmp_path / "work" / "S99069" / "logs"

    t1 = threading.Thread(
        target=lambda: client.generate_json("label_extract", "Sys", "P1", ABSTRACT_SCHEMA, log_dir=log_s1, attempt=1)
    )
    t1.start()
    assert in_ep2.wait(timeout=2.0)

    # S99145 đang chạy trên TK#2 :4982
    snap = client.get_endpoints_status()
    assert snap[0]["disabled"] is True and snap[0]["disabled_kind"] == "missing_reasoning"
    assert snap[0]["short_label"] == "TK#1 :4981"
    assert snap[1]["active_stem"] == "S99145"
    assert snap[1]["active_step"] == "label_extract"
    assert snap[1]["short_label"] == "TK#2 :4982"

    # Khởi chạy S99069 trong lúc EP2 đang bận -> phải ghi log phase=waiting_pace với key_label trung lập (không gán nhầm :4981)
    t2 = threading.Thread(
        target=lambda: client.generate_json("abstract", "Sys", "P2", ABSTRACT_SCHEMA, log_dir=log_s2, attempt=1)
    )
    t2.start()
    deadline = time.time() + 2.0
    wait_rec = None
    while time.time() < deadline:
        files_s2 = list(log_s2.glob("*.json")) if log_s2.exists() else []
        if files_s2:
            try:
                wait_rec = json.loads(files_s2[0].read_text(encoding="utf-8"))
                break
            except Exception:
                pass
        time.sleep(0.02)
    assert wait_rec is not None
    assert wait_rec["phase"] == "waiting_pace"
    assert "4981" not in wait_rec["key_label"]
    assert "Chờ tài khoản Proxy" in wait_rec["key_label"]

    # Thả EP2 cho cả 2 luồng hoàn tất -> active_stem phải được xóa sạch
    release_ep2.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    snap_done = client.get_endpoints_status()
    assert snap_done[1]["in_flight"] == 0
    assert snap_done[1]["active_stem"] == ""

    # 2. Probe /api/provider/status?check_proxy=1 KHÔNG tự gỡ cách ly missing_reasoning, nhưng VẪN gỡ cách ly connection
    client._quarantine_endpoint(client._endpoints[1], "connection", "Connection refused")
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    save_local_config_override(
        tmp_path,
        {
            "llm": {"provider": "openai_compat"},
            "openai_compat": {"base_url": ep1, "base_urls": [ep1, ep2], "model": "gemini-deeper-analysis"},
        },
    )
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    monkeypatch.setattr("tomtat.web.routes.system.get_live_client_if_any", lambda _c=None: client)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c=None: client)
    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _c, timeout_s=5.0: {
            "ok": True,
            "all_ok": True,
            "reachable": True,
            "base_url": ep1,
            "base_urls": [ep1, ep2],
            "configured_model": "gemini-deeper-analysis",
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis"],
            "latency_ms": 10,
            "error": "",
            "partial_warning": "",
            "healthy_endpoints": 2,
            "total_endpoints": 2,
            "endpoints": [
                {"base_url": ep1, "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 10, "error": ""},
                {"base_url": ep2, "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 10, "error": ""},
            ],
        },
    )
    app = create_app(cfg_web, mock=False)
    tc = app.test_client()
    r_st = tc.get("/api/provider/status?check_proxy=1")
    assert r_st.status_code == 200
    eps_after_probe = r_st.get_json()["live_endpoints"]
    assert eps_after_probe[0]["disabled"] is True and eps_after_probe[0]["disabled_kind"] == "missing_reasoning"
    assert eps_after_probe[1]["disabled"] is False  # connection quarantine đã được gỡ khi probe online!

    # /api/files trả proxy_endpoints và running_endpoints
    r_files = tc.get("/api/files")
    assert r_files.status_code == 200
    d_files = r_files.get_json()
    assert len(d_files["proxy_endpoints"]) == 2
    assert isinstance(d_files["running_endpoints"], dict)

    # 3. Hợp đồng UI
    repo_root = PROJECT_ROOT
    modals_js = read_frontend_source("modals")
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    batch_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    sidebar_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    idx_html = (repo_root / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'lg.phase === "waiting_pace"' in modals_js
    assert "log-proxy-endpoints-row" in modals_js
    assert "renderProxyLiveAccounts" in prov_js and "proxy-live-accounts" in idx_html
    assert "running_endpoints" in batch_js and "running_endpoints" in sidebar_js


def test_bug_092_proxy_rate_limit_1155_per_endpoint_cooldown_and_model_scoped_quarantine(tmp_path: Path):
    """BUG-092:
    1. Nhận diện HTTP 429 hoặc BardErrorInfo code [13 1155] ('Too many requests. Try again later. (1155)')
       qua `_is_proxy_rate_limit_error`, đặt cooldown riêng lên endpoint bị bóp (`cooldown_remaining_s > 0`,
       đẩy `next_dispatch_ts`), ghi log `action='retry_rate_limit'` và chuyển nhanh sang tài khoản khỏe còn lại
       mà không chặn worker ngủ 60s.
    2. Cách ly theo phạm vi model (`disabled_models`) đối với lỗi `downgrade` / `missing_reasoning`:
       nếu EP1 bị hạ cấp trên `gemini-deeper-analysis` (strict_model=true), EP1 bị loại khỏi `gemini-deeper-analysis`
       nhưng VẪN dùng được khi `models_chain` chuyển xuống `fallback_models` (vd `gemini-auto`).
    3. Hợp đồng giao diện `provider.js` và `modals.js` hiển thị trạng thái hạ nhiệt `cooldown_remaining_s` và
       badge `retry_rate_limit` / `rate_limit`."""
    from tomtat.llm.openai_compat import _is_proxy_rate_limit_error

    assert _is_proxy_rate_limit_error(429, "rate limited") is True
    assert _is_proxy_rate_limit_error(
        500,
        "Google Gemini Web returned an error (BardErrorInfo code [13 1155]: Too many requests. Try again later. (1155)).",
    ) is True
    assert _is_proxy_rate_limit_error(500, "gemini stream stalled: bytes=224") is False

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"

    # 1. EP1 dính HTTP 429 / 1155 với Retry-After: 60 -> đặt cooldown riêng trên EP1 và failover tức thì sang EP2
    cfg_rl = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-auto",
        strict_model=False,
        require_reasoning=False,
        max_workers=2,
        max_retries=1,
        backoff_base_s=0.01,
        backoff_max_s=10.0,
    )
    c_rl = OpenAICompatClient(cfg_rl)
    called_eps: list[str] = []

    def fake_post_rl(url, *, headers, payload, timeout_s, cancel_ev):
        called_eps.append(url)
        if ":4981/" in url:
            return _FakeResp(
                429,
                {
                    "error": {
                        "message": "Google Gemini Web returned an error (BardErrorInfo code [13 1155]: Too many requests. Try again later. (1155)).",
                        "type": "rate_limit_error",
                    }
                },
                headers={"Retry-After": "60"},
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-auto",
                "requested_model": "gemini-auto",
                "choices": [
                    {
                        "message": {
                            "content": '{"abstract": "Thành công qua tài khoản 2.", "note": "OK"}',
                            "reasoning_content": "Thinking on EP2...",
                        }
                    }
                ],
            },
        )

    c_rl._http_post = fake_post_rl  # type: ignore[method-assign]
    log_rl = tmp_path / "work" / "S99063_RL" / "logs"
    t0 = time.monotonic()
    res_rl = c_rl.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, log_dir=log_rl, attempt=1)
    elapsed = time.monotonic() - t0
    assert res_rl.data["abstract"] == "Thành công qua tài khoản 2."
    assert len(called_eps) == 2 and ":4981/" in called_eps[0] and ":4982/" in called_eps[1]
    assert elapsed < 2.0  # không bị chặn ngủ 60s khi EP2 đang rảnh
    eps_snap = c_rl.get_endpoints_status()
    assert eps_snap[0]["cooldown_remaining_s"] > 30.0
    assert eps_snap[1]["cooldown_remaining_s"] == 0.0
    rl_logs = sorted(log_rl.glob("*.json"))
    assert json.loads(rl_logs[0].read_text(encoding="utf-8"))["action"] == "retry_rate_limit"

    # 2. Cách ly theo model: cả EP1 & EP2 bị hạ cấp trên gemini-deeper-analysis -> vẫn chuyển xuống fallback gemini-auto thành công!
    cfg_fb = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-auto"],
        strict_model=True,
        require_reasoning=False,
        max_workers=2,
        max_retries=0,
    )
    c_fb = OpenAICompatClient(cfg_fb)
    seen_calls: list[tuple[str, str]] = []

    def fake_post_fb(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        seen_calls.append((url, m))
        if m == "gemini-deeper-analysis":
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [{"message": {"content": '{"abstract": "Hạ cấp.", "note": "x"}'}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-auto",
                "requested_model": "gemini-auto",
                "choices": [{"message": {"content": '{"abstract": "Fallback auto OK.", "note": "OK"}'}}],
            },
        )

    c_fb._http_post = fake_post_fb  # type: ignore[method-assign]
    res_fb = c_fb.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res_fb.model == "gemini-auto"
    assert res_fb.data["abstract"] == "Fallback auto OK."
    assert any(m == "gemini-deeper-analysis" for _, m in seen_calls)
    assert any(m == "gemini-auto" for _, m in seen_calls)
    assert c_fb.has_any_healthy_endpoint() is True  # vì fallback gemini-auto vẫn khỏe trên cả 2 EP!
    assert c_fb.has_any_healthy_endpoint(model="gemini-deeper-analysis") is False
    assert c_fb.has_any_healthy_endpoint(model="gemini-auto") is True

    # 3. Hợp đồng UI
    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    modals_js = read_frontend_source("modals")
    assert "cooldown_remaining_s" in prov_js
    assert "cooldown_remaining_s" in modals_js
    assert "retry_rate_limit" in modals_js and "rate_limit" in modals_js


def test_bug_093_session_expired_logged_out_guest_detection_and_missing_reasoning_hint(tmp_path: Path):
    """BUG-093: phát hiện SessionExpiredError (HTTP 503/401 khi Google Web âm thầm rơi về khách ẩn danh)
    để cách ly endpoint, failover sang tài khoản khỏe còn lại, và nêu rõ khả năng hết phiên trong cảnh báo thiếu Thinking."""
    from tomtat.llm.openai_compat import _detect_missing_reasoning, _is_session_expired_error

    # 1. Nhận diện thông báo SessionExpiredError từ Go proxy cục bộ (HTTP 503 & 401)
    msg_proxy = (
        "Gemini Web session expired or signed out "
        "(GEMINI_COOKIES is invalid or expired; refresh the authenticated session): SNlM0e not found"
    )
    assert _is_session_expired_error(503, msg_proxy) is True
    assert _is_session_expired_error(401, "Gemini Web session expired: logged-out guest") is True
    assert _is_session_expired_error(500, "Gemini Web session expired") is True
    assert _is_session_expired_error(500, "context deadline exceeded") is False

    # 2. Cảnh báo missing_reasoning nêu rõ cả khả năng hết phiên đăng nhập (khách ẩn danh) lẫn hết Thinking
    miss, warn = _detect_missing_reasoning("gemini-auto", "high", "")
    assert miss is True
    assert "phiên đăng nhập" in warn.lower() and "hết hạn" in warn.lower() and "khách ẩn danh" in warn.lower()

    # 3. Khi EP1 trả HTTP 503 SessionExpiredError -> cách ly EP1 ngay và failover sang EP2 khỏe
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-auto"],
        require_reasoning=True,
        max_workers=2,
        max_retries=1,
    )
    client = OpenAICompatClient(cfg)
    calls: list[str] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        calls.append(url)
        if ":4981/" in url:
            return _FakeResp(503, {"error": {"message": msg_proxy, "type": "service_unavailable"}})
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Bản tóm tắt có Thinking thật.", "note": "OK"}',
                        "reasoning_content": "Đang phân tích văn bản gốc...",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res.data["abstract"] == "Bản tóm tắt có Thinking thật."
    assert len(calls) == 2 and ":4981/" in calls[0] and ":4982/" in calls[1]
    eps = client.get_endpoints_status()
    assert eps[0]["disabled"] is True and eps[0]["disabled_kind"] == "session_expired"
    assert eps[1]["disabled"] is False
    # Kiểm tra mã nguồn Go proxy cục bộ giữ đúng guard SessionExpiredError (nếu tồn tại trên máy)
    go_srv = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_service.go"
    if go_srv.exists():
        go_txt = go_srv.read_text(encoding="utf-8")
        assert "verifySessionAfterMissingReasoning" in go_txt
        assert "IsSessionExpiredError" in go_txt


def test_bug_094_reasoning_effort_by_model_fallback_from_deeper_medium_to_everyday_high_on_missing_reasoning(tmp_path: Path):
    """BUG-094: hỗ trợ `openai_compat.reasoning_effort_by_model` để đặt mức suy luận riêng cho từng model
    (vd: `gemini-deeper-analysis` ở `medium` ở cả 2 bước, tự động trượt sang `gemini-everyday-help` ở `high`
    ở cả 2 bước khi model chính bị 0 Thinking mà vẫn giữ nguyên `require_reasoning=True`)."""
    from tomtat.config import get_openai_compat_config
    from tomtat.llm.base import get_provider_summary

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        strict_model=True,
        require_reasoning=True,
        max_workers=2,
        max_retries=1,
        reasoning_effort={
            "label": "low",
            "label_extract": "medium",
            "extract": "medium",
            "abstract": "medium",
            "judge": "low",
        },
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {
                "label_extract": "medium",
                "extract": "medium",
                "abstract": "medium",
            },
            "gemini-everyday-help": {
                "label_extract": "high",
                "extract": "high",
                "abstract": "high",
            },
        },
    )

    oc_norm = get_openai_compat_config(cfg)
    assert oc_norm["reasoning_effort_by_model"]["gemini-deeper-analysis"]["abstract"] == "medium"
    assert oc_norm["reasoning_effort_by_model"]["gemini-everyday-help"]["label_extract"] == "high"
    assert oc_norm["reasoning_effort_by_model"]["gemini-everyday-help"]["abstract"] == "high"
    summary = get_provider_summary(cfg)
    assert summary["reasoning_effort_by_model"]["gemini-everyday-help"]["abstract"] == "high"

    client = OpenAICompatClient(cfg)
    assert client._reasoning_effort_for_step("label_extract", "gemini-deeper-analysis") == "medium"
    assert client._reasoning_effort_for_step("abstract", "gemini-deeper-analysis") == "medium"
    assert client._reasoning_effort_for_step("label_extract", "gemini-everyday-help") == "high"
    assert client._reasoning_effort_for_step("extract", "gemini-everyday-help") == "high"
    assert client._reasoning_effort_for_step("abstract", "gemini-everyday-help") == "high"
    assert client._reasoning_effort_for_step("judge", "gemini-everyday-help") == "low"

    # Mô phỏng: cả 2 tài khoản đều trả 0 Thinking trên `gemini-deeper-analysis`, nhưng có Thinking thật trên `gemini-everyday-help`
    calls: list[tuple[str, str, str | None]] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        eff = payload.get("reasoning_effort")
        calls.append((url, m, eff))
        if m == "gemini-deeper-analysis":
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [{"message": {"content": '{"abstract": "Không thinking.", "note": "x"}', "reasoning_content": ""}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-everyday-help",
                "requested_model": "gemini-everyday-help",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Fallback 4 Hydrogen high có Thinking thật.", "note": "OK"}',
                        "reasoning_content": "Đang phân tích văn bản gốc ở mức high...",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    res1 = client.generate_json("label_extract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res1.model == "gemini-everyday-help"
    assert res1.missing_reasoning is False
    # Kiểm tra toàn bộ lượt gọi deeper-analysis gửi medium và lượt fallback everyday-help gửi high
    deeper_efforts = {eff for _, m, eff in calls if m == "gemini-deeper-analysis"}
    everyday_efforts = {eff for _, m, eff in calls if m == "gemini-everyday-help"}
    assert deeper_efforts == {"medium"}
    assert everyday_efforts == {"high"}

    # Trạng thái endpoint: chỉ cách ly model `gemini-deeper-analysis`, chưa bị khóa toàn phần (fully_disabled == False)
    eps = client.get_endpoints_status()
    assert all(ep["disabled_models"] == ["gemini-deeper-analysis"] for ep in eps)
    assert all(ep["fully_disabled"] is False for ep in eps)
    assert client.has_any_healthy_endpoint(model="gemini-deeper-analysis") is False
    assert client.has_any_healthy_endpoint(model="gemini-everyday-help") is True

    # Bước 2 (`abstract`): cả 2 endpoint đã cách ly `gemini-deeper-analysis` -> nhảy THẲNG sang `gemini-everyday-help` mức `high` (0 lượt thừa)
    calls.clear()
    res2 = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res2.model == "gemini-everyday-help"
    assert len(calls) == 1
    assert calls[0][1] == "gemini-everyday-help" and calls[0][2] == "high"

    # Kiểm tra chế độ 1 endpoint: vẫn trượt sạch từ deeper-analysis (medium) -> everyday-help (high)
    cfg_1 = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        strict_model=True,
        require_reasoning=True,
        max_workers=1,
        max_retries=0,
        reasoning_effort={"label_extract": "medium", "abstract": "medium"},
        reasoning_effort_by_model={"gemini-everyday-help": "high"},
    )
    c1 = OpenAICompatClient(cfg_1)
    c1_calls: list[tuple[str, str | None]] = []

    def fake_post_1(url, *, headers, payload, timeout_s, cancel_ev):
        c1_calls.append((payload["model"], payload.get("reasoning_effort")))
        if payload["model"] == "gemini-deeper-analysis":
            return _FakeResp(
                200,
                {"model": "gemini-deeper-analysis", "choices": [{"message": {"content": '{"abstract": "No think.", "note": "x"}'}}]},
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-everyday-help",
                "choices": [{"message": {"content": '{"abstract": "OK high.", "note": "OK"}', "reasoning_content": "Thinking..."}}],
            },
        )

    c1._http_post = fake_post_1  # type: ignore[method-assign]
    r_one = c1.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert r_one.model == "gemini-everyday-help"
    assert c1_calls == [("gemini-deeper-analysis", "medium"), ("gemini-everyday-help", "high")]

    # Kiểm tra hợp đồng UI hiển thị partial fallback & active_model
    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert "fully_disabled" in prov_js and "active_model" in prov_js


def test_bug_097_client_read_timeout_endpoint_cooldown_failover_and_proxy_watchdog_contract(tmp_path: Path):
    """BUG-097:
    1. Khi 1 cổng Proxy dính client `requests.ReadTimeout` (630s), `OpenAICompatClient` phải đặt cooldown
       riêng (`next_dispatch_ts >= now + 30s`, không gắn nhầm `rate_limited_until`) lên cổng vừa timeout
       để tránh bắn bồi ngay sau 3s, đồng thời chuyển nhanh sang tài khoản khỏe còn lại đang rảnh mà không
       ngủ chờ 30s, vẫn giữ nguyên `reasoning_effort` (BUG-081) và nhận diện tốt HTTP 504 từ Proxy.
    2. Hợp đồng mã nguồn Go Proxy cục bộ (nếu có trên máy):
       - `gemini_stream.go` không còn `|| len(r.chunk) > 0` ở nhánh `signals.sawAnswer` (chặn keepalive 38B
         reset đồng hồ 120s vô hạn), theo dõi tiến độ suy nghĩ `extractThoughtText` (`candidates[0][37]`)
         dưới cùng 1 label, chống lặp vô hạn nhãn `A <-> B` qua `seenLabels`, và xuất `IsStreamStalledError`.
       - `openai_controller.go` ánh xạ `context.DeadlineExceeded` / `IsStreamStalledError` sang HTTP 504."""
    from tomtat.llm.openai_compat import _is_proxy_deadline_error

    assert _is_proxy_deadline_error(504, "after 2 attempts: context deadline exceeded") is True
    assert _is_proxy_deadline_error(504, "gemini stream stalled: no new progress") is True

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        strict_model=True,
        require_reasoning=True,
        use_response_format=False,
        max_workers=2,
        max_retries=2,
        max_deadline_retries=1,
        min_interval_s=0.0,
        backoff_base_s=0.01,
        backoff_max_s=15.0,
        timeout_s=630.0,
        reasoning_effort={"label_extract": "medium"},
    )
    client = OpenAICompatClient(cfg)
    called: list[tuple[str, str | None]] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        called.append((url, payload.get("reasoning_effort")))
        if ":4981/" in url:
            raise requests.ReadTimeout(
                "HTTPConnectionPool(host='127.0.0.1', port=4981): Read timed out. (read timeout=630.0)"
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Phục hồi nhanh trên TK#2 sau ReadTimeout TK#1.", "note": "OK"}',
                        "reasoning_content": "Đang phân tích trên tài khoản #2...",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    t0 = time.monotonic()
    res = client.generate_json("label_extract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    elapsed = time.monotonic() - t0

    assert res.data["abstract"] == "Phục hồi nhanh trên TK#2 sau ReadTimeout TK#1."
    assert len(called) == 2
    assert ":4981/" in called[0][0] and ":4982/" in called[1][0]
    assert called[0][1] == "medium" and called[1][1] == "medium"
    assert elapsed < 2.0  # chuyển ngay sang TK#2 rảnh, không bị ngủ 30s

    # Kiểm tra TK#1 đã được đặt cooldown >= 25s trên next_dispatch_ts và không bị đánh dấu nhầm rate_limited_until
    now_m = time.monotonic()
    assert client._endpoints[0].next_dispatch_ts - now_m >= 25.0
    assert client._endpoints[0].rate_limited_until == 0.0
    assert client._endpoints[1].next_dispatch_ts <= now_m + 1.0

    # Kiểm tra hợp đồng bản vá Go Proxy cục bộ (nếu tồn tại trên máy)
    repo_root = PROJECT_ROOT
    go_stream = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_stream.go"
    if go_stream.exists():
        st_txt = go_stream.read_text(encoding="utf-8")
        assert "extractThoughtText" in st_txt
        assert "IsStreamStalledError" in st_txt
        assert "seenLabels" in st_txt
        assert "|| len(r.chunk) > 0" not in st_txt

    go_ctrl = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "openai" / "openai_controller.go"
    if go_ctrl.exists():
        ctrl_txt = go_ctrl.read_text(encoding="utf-8")
        assert "StatusGatewayTimeout" in ctrl_txt
        assert "IsStreamStalledError" in ctrl_txt


def test_bug_098_unlimited_read_timeout_zero_and_post_label_no_cancel_contract(tmp_path: Path, monkeypatch):
    """BUG-098:
    1. `openai_compat.timeout_s: 0` phải được giữ nguyên là `0.0` (không bị kẹp lên 5s), API `/api/provider/config`
       và UI `provider.js` chấp nhận `0` (vẫn từ chối `1..9` và `> 1800` theo BUG-081), và `OpenAICompatClient._http_post`
       truyền `timeout=(15.0, None)` xuống `requests.Session.post` (chờ tới xong, vẫn hủy được qua `cancel_ev`).
    2. Hợp đồng Go Proxy (`gemini_stream.go`): `effectiveInitial` phải áp dụng `initialThink` ngay cả khi
       `firstResponse <= 0` (`GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=0`), để 0 label (`bytes=224`) vẫn cắt nhanh
       sau 90s nhưng khi đã có >= 1 label thì để chạy tới khi hoàn tất, không hủy giữa chừng."""
    # 1. get_openai_compat_config giữ nguyên 0.0 (và None/"" -> 0.0), giá trị dương nhỏ vẫn kẹp >= 5.0
    assert get_openai_compat_config({"openai_compat": {"timeout_s": 0}})["timeout_s"] == 0.0
    assert get_openai_compat_config({"openai_compat": {"timeout_s": 0.0}})["timeout_s"] == 0.0
    assert get_openai_compat_config({"openai_compat": {"timeout_s": None}})["timeout_s"] == 0.0
    assert get_openai_compat_config({"openai_compat": {"timeout_s": 2}})["timeout_s"] == 5.0

    # 2. _http_post truyền timeout=(15.0, None) khi timeout_s == 0
    seen_timeouts: list[object] = []

    def fake_session_post(self, url, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Chờ tới xong hoàn toàn.", "note": "OK"}',
                        "reasoning_content": "Label 1\nLabel 2",
                    }
                }],
            },
        )

    monkeypatch.setattr(requests.Session, "post", fake_session_post)
    cfg = _make_proxy_cfg(tmp_path, model="gemini-deeper-analysis", timeout_s=0.0)
    client = OpenAICompatClient(cfg)
    assert client.timeout_s == 0.0
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res.data["abstract"] == "Chờ tới xong hoàn toàn."
    assert seen_timeouts == [(15.0, None)]

    # Cả đường có cancel_ev cũng truyền timeout=(15.0, None)
    seen_timeouts.clear()
    cancel_ev = threading.Event()
    with bind_cancel_event(cancel_ev):
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert seen_timeouts == [(15.0, None)]

    # 3. API /api/provider/config chấp nhận timeout_s=0, từ chối 5 và 1801
    src_cfg = PROJECT_ROOT / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    app = create_app(cfg_web, mock=False)
    tc = app.test_client()

    r0 = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"timeout_s": 0}},
    )
    assert r0.status_code == 200
    assert r0.get_json()["provider_info"]["timeout_s"] == 0.0

    r_bad = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "probe": False, "openai_compat": {"timeout_s": 5}},
    )
    assert r_bad.status_code == 400

    # 4. UI & Go Proxy contract
    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'min="0" max="1800"' in prov_js

    go_stream = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_stream.go"
    if go_stream.exists():
        st_txt = go_stream.read_text(encoding="utf-8")
        assert "firstResponse <= 0 || initialThink < firstResponse" in st_txt


def test_bug_099_send_system_as_user_doc_first_order_and_proxy_omits_user_prefix(tmp_path: Path):
    """BUG-099:
    1. Khi bật `send_system_as_user=True` (khuyến nghị cho Gemini Web Proxy để bỏ vỏ `System: ... User: ...`
       ở đầu bài), `_build_payload` phải gửi duy nhất 1 tin nhắn `role='user'` đúng thứ tự doc-first:
       văn bản gốc + nhiệm vụ -> `NGUYÊN TẮC HỆ THỐNG` (giữ trọn 100% `system.md`) -> `ĐỊNH DẠNG ĐẦU RA JSON`
       -> `repair_hint` (nếu có).
    2. `config.local.gemini-web.example.yaml` đặt sẵn `send_system_as_user: true`.
    3. Hợp đồng Go Proxy (`utils.go`): `BuildPromptFromMessages` trả nguyên nội dung không gắn `"User: "`
       khi chỉ có 1 tin nhắn `user` và không có `systemPrompt` riêng."""
    import yaml

    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        use_response_format=False,
        send_system_as_user=True,
        reasoning_effort={"abstract": "medium"},
    )
    client = OpenAICompatClient(cfg)
    payload = client._build_payload(
        model="gemini-deeper-analysis",
        step="abstract",
        system="Nguyên tắc hệ thống đầy đủ.",
        prompt="## VĂN BẢN GỐC\nNội dung bài báo tiếng Việt.",
        schema=ABSTRACT_SCHEMA,
        repair_hint="BỐI CẢNH BIÊN TẬP TRUNG LẬP.",
    )
    assert len(payload["messages"]) == 1
    assert payload["messages"][0]["role"] == "user"
    content = payload["messages"][0]["content"]
    assert content.startswith("## VĂN BẢN GỐC\nNội dung bài báo tiếng Việt.")
    idx_sys = content.index("NGUYÊN TẮC HỆ THỐNG:\nNguyên tắc hệ thống đầy đủ.")
    idx_json = content.index("ĐỊNH DẠNG ĐẦU RA JSON (BẮT BUỘC):")
    idx_hint = content.index("BỐI CẢNH BIÊN TẬP TRUNG LẬP.")
    assert idx_sys < idx_json < idx_hint

    repo_root = PROJECT_ROOT
    ex_data = yaml.safe_load((repo_root / "config.local.gemini-web.example.yaml").read_text(encoding="utf-8"))
    assert ex_data["openai_compat"]["send_system_as_user"] is True

    go_utils = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "commons" / "utils" / "utils.go"
    if go_utils.exists():
        u_txt = go_utils.read_text(encoding="utf-8")
        assert 'len(messages) == 1' in u_txt
        assert 'strings.TrimSpace(systemPrompt) == ""' in u_txt


def test_bug_100_four_account_proxy_parallel_scaling_api_and_scripts_contract(tmp_path: Path, monkeypatch):
    """BUG-100: Hỗ trợ chạy song song 4 tài khoản Gemini Web Proxy (:4981–:4984) mà vẫn giữ nguyên
    trần cứng `max_workers: 3` cho Google AI Studio Free Tier trong `config.yaml`:
    1. `get_pool_scaling()` và `clamp_workers()` với 4 `base_urls` + `openai_compat.max_workers=4`
       (trong khi `config.yaml` root vẫn là `workers=2, max_workers=3`) phải mở trần lên `4`,
       khuyến nghị `4`, cung cấp đủ `[1, 2, 3, 4]`, và kẹp mọi yêu cầu vượt quá số endpoint (`8 -> 4`);
       khi chuyển về `provider='gemini'` vẫn kẹp cứng ở `3`.
    2. `OpenAICompatClient` với 4 endpoint chạy đồng thời 4 luồng thật sự (`Barrier(4)`),
       giữ `max_active_total == 4` và cô lập mỗi tài khoản `max_by_ep[ep] == 1`.
    3. `POST /api/provider/config` chấp nhận lưu 4 `base_urls` + `max_workers=4` (không kẹp về `3`),
       và kẹp nếu truyền `max_workers=9` vượt số endpoint.
    4. Hợp đồng tĩnh cho `provider.js`, `start_proxy.bat`, `khoi_dong_all.bat` và `cookie-sync-extension`."""
    from tomtat.web import create_app

    eps = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps[0],
        base_urls=eps,
        model="gemini-deeper-analysis",
        max_workers=4,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
    )
    cfg["workers"] = 2
    cfg["max_workers"] = 3  # Trần Free Tier AI Studio giữ nguyên

    sc = get_pool_scaling(cfg, api_keys=[])
    assert sc["provider"] == "openai_compat"
    assert sc["endpoint_count"] == 4
    assert sc["max_workers"] == 4
    assert sc["recommended_workers"] == 4
    assert sc["concurrency_options"] == [1, 2, 3, 4]
    assert sc["max_concurrent_calls"] >= 4
    assert clamp_workers(None, cfg, api_keys=[]) == 4
    assert clamp_workers(4, cfg, api_keys=[]) == 4
    assert clamp_workers(8, cfg, api_keys=[]) == 4

    # Không cho phép vượt quá số endpoint nếu cấu hình quá tay (vd max_workers=10 trên 4 tài khoản)
    cfg["openai_compat"]["max_workers"] = 10
    sc_over = get_pool_scaling(cfg, api_keys=[])
    assert sc_over["max_workers"] == 4
    assert clamp_workers(10, cfg, api_keys=[]) == 4
    cfg["openai_compat"]["max_workers"] = 4

    # Đổi sang Google AI Studio -> trần 3 của config.yaml vẫn thắng tuyệt đối
    cfg_gem = copy.deepcopy(cfg)
    cfg_gem["llm"] = {"provider": "gemini"}
    sc_gem = get_pool_scaling(cfg_gem, api_keys=["AIzaKey_" + str(i) for i in range(40)])
    assert sc_gem["max_workers"] == 3
    assert clamp_workers(4, cfg_gem, api_keys=["AIzaKey_" + str(i) for i in range(40)]) == 3

    # 2. Chạy song song thật sự 4 luồng trên 4 endpoint, mỗi endpoint chỉ 1 request đồng thời
    client = OpenAICompatClient(cfg)
    state_lock = threading.Lock()
    active_total = 0
    max_active_total = 0
    active_by_ep: dict[str, int] = {}
    max_by_ep: dict[str, int] = {}
    all_four_entered = threading.Barrier(4, timeout=3.0)
    urls_called: list[str] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal active_total, max_active_total
        ep_key = url.rsplit("/chat/completions", 1)[0]
        with state_lock:
            urls_called.append(ep_key)
            active_total += 1
            max_active_total = max(max_active_total, active_total)
            active_by_ep[ep_key] = active_by_ep.get(ep_key, 0) + 1
            max_by_ep[ep_key] = max(max_by_ep.get(ep_key, 0), active_by_ep[ep_key])
        try:
            all_four_entered.wait()
            time.sleep(0.02)
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({"abstract": f"OK from {ep_key}", "note": "OK"}),
                                "reasoning_content": "Thinking on 4 accounts...",
                            }
                        }
                    ],
                },
            )
        finally:
            with state_lock:
                active_total -= 1
                active_by_ep[ep_key] -= 1

    client._http_post = fake_post  # type: ignore[method-assign]
    results: list = []
    errors: list = []
    log_dir = tmp_path / "logs_parallel_4"

    def worker(idx: int):
        try:
            r = client.generate_json("abstract", "Sys", f"Prompt {idx}", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=idx)
            results.append(r)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 4
    assert max_active_total == 4
    assert set(urls_called) == set(eps)
    for ep in eps:
        assert max_by_ep[ep] == 1

    # 3. /api/provider/config lưu đúng 4 URLs + max_workers=4 và kẹp max_workers=9 -> 4
    app = create_app(cfg, mock=True)
    tc = app.test_client()
    r_ok = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "probe": False,
            "openai_compat": {"base_urls": eps, "max_workers": 4},
        },
    )
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["ok"] is True
    assert d_ok["provider_info"]["endpoint_count"] == 4
    assert d_ok["provider_info"]["max_workers"] == 4
    assert d_ok["pool_scaling"]["max_workers"] == 4
    assert d_ok["pool_scaling"]["concurrency_options"] == [1, 2, 3, 4]

    r_clamp = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "probe": False,
            "openai_compat": {"base_urls": eps, "max_workers": 9},
        },
    )
    assert r_clamp.status_code == 200
    assert r_clamp.get_json()["provider_info"]["max_workers"] == 4

    # 4. Hợp đồng tĩnh UI, script khởi động và cookie-sync-extension
    repo_root = PROJECT_ROOT
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'id="inp-proxy-workers" type="number" min="1" max="8"' in prov_js

    start_bat = repo_root / "tools" / "gemini-web-proxy" / "start_proxy.bat"
    if start_bat.exists():
        sb = start_bat.read_text(encoding="utf-8")
        assert "proxy4.env" in sb and "cookies4" in sb and '"4984"' in sb
    all_bat = repo_root / "tools" / "gemini-web-proxy" / "khoi_dong_all.bat"
    if all_bat.exists():
        ab = all_bat.read_text(encoding="utf-8")
        assert "4983" in ab and "4984" in ab and "proxy4.env" in ab
    ext_dir = repo_root / "tools" / "gemini-web-proxy" / "cookie-sync-extension"
    if ext_dir.exists():
        defs = json.loads((ext_dir / "defaults.json").read_text(encoding="utf-8"))
        assert any(e.get("id") == "acc4" and ":4984" in str(e.get("url")) for e in (defs.get("endpoints") or []))
        assert 'value="acc4"' in (ext_dir / "popup.html").read_text(encoding="utf-8")
        bg_txt = (ext_dir / "background.js").read_text(encoding="utf-8")
        assert "function badgeForEndpoint" in bg_txt and ("^acc(\\d+)$" in bg_txt or 'epId === "acc4"' in bg_txt)


def test_bug_101_proxy_rate_limiter_exempts_admin_cookies_and_extension_avoids_probe_storm():
    """BUG-101:
    1. Middleware rate-limiter trong Go Proxy (`server.go`) phải miễn trừ `/admin/cookies`,
       `/health`, `/openai/v1/models` và preflight `OPTIONS` qua `Next: isRateLimitExempt`
       để 4 Chrome Profile chạy `cookie-sync-extension` không tự gây HTTP 429 trên `127.0.0.1`
       và không ăn vào hạn mức chat completions.
    2. `cookie-sync-extension/background.js` phải ưu tiên kiểm tra cổng `lastMatchedId` trước
       khi quét cả 4 cổng, bỏ qua sự kiện `cookie:*` trùng cặp `psid|psidts` trong 5 phút,
       và đọc fallback `rawText` thay vì báo `'lỗi không rõ'` khi proxy trả plain-text."""
    repo_root = PROJECT_ROOT
    srv_go = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "server" / "server.go"
    if srv_go.exists():
        txt = srv_go.read_text(encoding="utf-8")
        assert "isRateLimitExempt" in txt
        assert "Next:" in txt and '"/admin/cookies"' in txt and '"/openai/v1/models"' in txt
        assert "fiber.MethodOptions" in txt

    bg_js = repo_root / "tools" / "gemini-web-proxy" / "cookie-sync-extension" / "background.js"
    if bg_js.exists():
        btxt = bg_js.read_text(encoding="utf-8")
        assert "lastSyncedPair" in btxt
        assert "rawText" in btxt
        assert "rememberedEp" in btxt


def test_bug_102_cookie_sync_extension_requests_wildcard_scheme_for_non_secure_google_cookies():
    """BUG-102: Trong Chrome MV3, `host_permissions` chỉ ghi `https://*.google.com/*` sẽ khiến
    `chrome.cookies.getAll` âm thầm bỏ qua toàn bộ cookie không bật cờ `Secure` (`SID`, `HSID`,
    `SSID`, `APISID`, `SAPISID`, `SIDCC`, `NID`...), làm đẩy thiếu `17/26` cookie và bị Google
    từ chối `HTTP 400: cookies rejected by Google`.
    1. `manifest.json` PHẢI khai báo `*://*.google.com/*` và `*://gemini.google.com/*`.
    2. `background.js` PHẢI đọc theo `https://gemini.google.com/app` và kiểm tra có `SID`."""
    repo_root = PROJECT_ROOT
    ext_dir = repo_root / "tools" / "gemini-web-proxy" / "cookie-sync-extension"
    if not ext_dir.exists():
        return
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    perms = set(manifest.get("host_permissions") or [])
    assert "*://*.google.com/*" in perms
    assert "*://gemini.google.com/*" in perms
    assert "https://*.google.com/*" not in perms

    btxt = (ext_dir / "background.js").read_text(encoding="utf-8")
    assert 'url: "https://gemini.google.com/app"' in btxt
    assert "hasSid" in btxt


def test_bug_103_truncated_prefix_json_recovery_empty_reply_clean_failover_and_proxy_contract(tmp_path: Path):
    """BUG-103:
    1. `_try_parse_json_dict` phải cứu được 100% đối tượng JSON hợp lệ bị Google Web nối ngay sau
       bản nháp JSON cắt cụt ở đầu chuỗi (tái hiện đúng log thực tế S92227 và S92108, kể cả khi
       JSON phía sau có thêm lỗi xuống dòng thô hoặc dấu ngoặc kép chưa escape).
    2. Khi proxy trả HTTP 200 rỗng (`content: ""`), `OpenAICompatClient.generate_json` KHÔNG được
       nhồi `repair_hint` sửa định dạng JSON gây nhiễu lượt chạy lại, đồng thời chuyển nhanh sang
       tài khoản rảnh khác (`prefer_other_than`) mà không ngủ dài.
    3. Hợp đồng Go Proxy (`gemini_service.go`, `openai_controller.go`), `prompts/abstract.md`
       và `proxy*.env` (giữ `REQUEST_TIMEOUT=0`, dùng watchdog tiến độ thực `70/240/60`)."""
    from tomtat.prompts import LABEL_EXTRACT_SCHEMA

    # 1a. Mẫu thật S92227: 88 ký tự nháp bị cắt ngay giữa tên khóa `"reason` nối liền JSON đầy đủ
    raw_s92227 = (
        '{"label":"báo chí - công luận","per_doc":[{"doc":1,"label":"báo chí - công luận","reason'
        '{"label":"báo chí - công luận","per_doc":[{"doc":1,"label":"báo chí - công luận",'
        '"reason":"Bài viết đưa tin thời sự quốc tế về Nord Stream 2."}],'
        '"confidence":"cao","reason":"Tin thời sự quốc tế.",'
        '"selections":[{"doc":1,"ids":[2,3,5,11]}],"note":"OK"}'
    )
    parsed_227 = _try_parse_json_dict(raw_s92227, schema=LABEL_EXTRACT_SCHEMA)
    assert parsed_227 is not None
    val_227, err_227 = _validate_and_normalize_schema(parsed_227, LABEL_EXTRACT_SCHEMA)
    assert err_227 is None and val_227 is not None
    assert val_227["label"] == "báo chí - công luận"
    assert val_227["selections"] == [{"doc": 1, "ids": [2, 3, 5, 11]}]

    # 1b. Mẫu thật S92108: 70 ký tự nháp bị cắt giữa giá trị `"sinh` nối liền JSON định dạng nhiều dòng có `excerpts`
    raw_s92108 = (
        '{"label": "sinh hoạt hằng ngày", "per_doc": [{"doc": 1, "label": "sinh{\n'
        '  "label": "sinh hoạt hằng ngày",\n'
        '  "per_doc": [\n'
        '    {"doc": 1, "label": "sinh hoạt hằng ngày", "reason": "Quan điểm cá nhân (\\"tôi\\", \\"bạn\\")."}\n'
        '  ],\n'
        '  "confidence": "cao",\n'
        '  "reason": "Ngôn ngữ đời thường.",\n'
        '  "selections": [{"doc": 1, "ids": [1, 2, 10], "excerpts": [{"id": 10, "spans": ["ý chính"]}]}],\n'
        '  "note": "OK"\n'
        '}'
    )
    parsed_108 = _try_parse_json_dict(raw_s92108, schema=LABEL_EXTRACT_SCHEMA)
    assert parsed_108 is not None
    val_108, err_108 = _validate_and_normalize_schema(parsed_108, LABEL_EXTRACT_SCHEMA)
    assert err_108 is None and val_108 is not None
    assert val_108["label"] == "sinh hoạt hằng ngày"
    assert val_108["selections"][0]["excerpts"] == [{"id": 10, "spans": ["ý chính"]}]

    # 1c. Nháp cắt cụt + JSON phía sau bị dính dấu ngoặc kép chưa escape trong `abstract`
    raw_prefix_plus_quotes = (
        '{"abstract": "Bản nháp bị ngắt{"abstract": "Tác giả gọi đây là "thách thức" lớn.\n'
        'Đoạn hai rõ ràng.", "note": "OK"}'
    )
    parsed_q = _try_parse_json_dict(raw_prefix_plus_quotes, schema=ABSTRACT_SCHEMA)
    assert parsed_q is not None
    val_q, err_q = _validate_and_normalize_schema(parsed_q, ABSTRACT_SCHEMA)
    assert err_q is None and val_q is not None
    assert '"thách thức"' in val_q["abstract"]

    # 2. Phản hồi HTTP 200 rỗng: KHÔNG nhồi repair_hint JSON và failover nhanh sang EP2 rảnh
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        use_response_format=False,
        send_system_as_user=True,
        require_reasoning=True,
        max_retries=1,
        backoff_base_s=0.05,
        backoff_max_s=15.0,
        min_interval_s=0.0,
    )
    client = OpenAICompatClient(cfg)
    seen_reqs: list[tuple[str, str]] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        seen_reqs.append((url, payload["messages"][-1]["content"]))
        if len(seen_reqs) == 1:
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [{"message": {"content": "", "reasoning_content": "Label 1"}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Thành công sau phản hồi rỗng.", "note": "OK"}',
                        "reasoning_content": "Thinking on EP2",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    res = client.generate_json("abstract", "Sys", "Prompt gốc", ABSTRACT_SCHEMA)
    assert res.data["abstract"] == "Thành công sau phản hồi rỗng."
    assert len(seen_reqs) == 2
    assert ":4981/" in seen_reqs[0][0] and ":4982/" in seen_reqs[1][0]
    assert "LƯU Ý SỬA ĐỊNH DẠNG JSON" not in seen_reqs[1][1]

    # 3. Hợp đồng prompt abstract.md & mã nguồn Go Proxy cục bộ
    repo_root = PROJECT_ROOT
    abs_prompt = (repo_root / "prompts" / "abstract.md").read_text(encoding="utf-8")
    assert "KHÔNG sa đà đếm lặp đi lặp lại từng tiếng" in abs_prompt

    go_srv = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_service.go"
    if go_srv.exists():
        gtxt = go_srv.read_text(encoding="utf-8")
        assert "errEmptyGenerateResponse" in gtxt
        assert "IsEmptyResponseError" in gtxt
        assert 'if ok && strings.TrimSpace(resText) != ""' in gtxt

    go_ctrl = repo_root / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "openai" / "openai_controller.go"
    if go_ctrl.exists():
        ctxt = go_ctrl.read_text(encoding="utf-8")
        assert "IsEmptyResponseError" in ctxt
        assert "StatusBadGateway" in ctxt


def test_bug_104_partial_fallback_accounts_keep_full_parallel_concurrency_while_primary_busy(tmp_path: Path):
    """BUG-104:
    1. Với 4 tài khoản Proxy (:4981–:4984), khi TK #3 và #4 bị cách ly riêng model chính
       `gemini-deeper-analysis` (chế độ dự phòng, vẫn khỏe `gemini-everyday-help` ở `high`) trong khi
       TK #1 và #2 vẫn khỏe model chính (`medium`), 4 luồng song song PHẢI chạy đồng thời cả 4 tài khoản
       (`Barrier(4)`, `max_active_total == 4`, `in_flight <= 1`/tài khoản): 2 luồng chạy `deeper-analysis`
       (`medium`) trên `:4981`/`:4982` và 2 luồng chạy `everyday-help` (`high`) trên `:4983`/`:4984`
       (không bị kẹt 2 luồng `waiting_pace` làm tụt xuống 2 luồng).
    2. Khi TK #1/#2 (model chính) đang rảnh, 1 luồng đơn PHẢI luôn ưu tiên chọn model chính trên `:4981`/`:4982`,
       tuyệt đối không hạ cấp oan tài khoản khỏe model chính sang model dự phòng (kể cả lúc đang giãn nhịp ngắn).
    3. Khi truyền `model_override='gemini-deeper-analysis'`, chỉ dùng các tài khoản khỏe model đó (`:4981`/`:4982`)."""
    eps = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps[0],
        base_urls=eps,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        strict_model=True,
        require_reasoning=True,
        max_workers=4,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"label_extract": "medium", "abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"label_extract": "medium", "abstract": "medium"},
            "gemini-everyday-help": {"label_extract": "high", "abstract": "high"},
        },
    )
    client = OpenAICompatClient(cfg)

    # Giả lập đúng trạng thái thực tế: TK #3 (:4983) và TK #4 (:4984) bị hạ cấp `gemini-deeper-analysis` -> dự phòng
    client._quarantine_endpoint(client._endpoints[2], "downgrade", "Hạ cấp TK#3", model="gemini-deeper-analysis")
    client._quarantine_endpoint(client._endpoints[3], "downgrade", "Hạ cấp TK#4", model="gemini-deeper-analysis")

    # 1. Chạy 4 luồng song song -> cả 4 phải vào Barrier(4) đồng thời (4/4 luồng thực sự!)
    state_lock = threading.Lock()
    active_total = 0
    max_active_total = 0
    active_by_ep: dict[str, int] = {}
    max_by_ep: dict[str, int] = {}
    seen_dispatch: list[tuple[str, str, str | None]] = []
    all_four_entered = threading.Barrier(4, timeout=3.0)

    def fake_post_4(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal active_total, max_active_total
        ep_key = url.rsplit("/chat/completions", 1)[0]
        m = payload["model"]
        eff = payload.get("reasoning_effort")
        with state_lock:
            seen_dispatch.append((ep_key, m, eff))
            active_total += 1
            max_active_total = max(max_active_total, active_total)
            active_by_ep[ep_key] = active_by_ep.get(ep_key, 0) + 1
            max_by_ep[ep_key] = max(max_by_ep.get(ep_key, 0), active_by_ep[ep_key])
        try:
            all_four_entered.wait()
            time.sleep(0.02)
            return _FakeResp(
                200,
                {
                    "model": m,
                    "requested_model": m,
                    "choices": [{
                        "message": {
                            "content": json.dumps({"abstract": f"OK {ep_key} {m}", "note": "OK"}),
                            "reasoning_content": f"Thinking on {m} ({eff})",
                        }
                    }],
                },
            )
        finally:
            with state_lock:
                active_total -= 1
                active_by_ep[ep_key] -= 1

    client._http_post = fake_post_4  # type: ignore[method-assign]
    results: list = []
    errors: list = []
    log_dir = tmp_path / "logs_bug_104"

    def worker(idx: int):
        try:
            r = client.generate_json("abstract", "Sys", f"Prompt {idx}", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=idx)
            results.append(r)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors, f"Unexpected errors: {errors}"
    assert len(results) == 4
    assert max_active_total == 4
    for ep in eps:
        assert max_by_ep.get(ep) == 1

    by_ep = {ep: (m, eff) for ep, m, eff in seen_dispatch}
    assert by_ep[eps[0]] == ("gemini-deeper-analysis", "medium")
    assert by_ep[eps[1]] == ("gemini-deeper-analysis", "medium")
    assert by_ep[eps[2]] == ("gemini-everyday-help", "high")
    assert by_ep[eps[3]] == ("gemini-everyday-help", "high")

    # 2. Khi tất cả 4 tài khoản đang rảnh -> 1 luồng đơn PHẢI luôn ưu tiên model chính trên :4981 hoặc :4982
    single_calls: list[tuple[str, str, str | None]] = []

    def fake_post_single(url, *, headers, payload, timeout_s, cancel_ev):
        ep_key = url.rsplit("/chat/completions", 1)[0]
        m = payload["model"]
        eff = payload.get("reasoning_effort")
        single_calls.append((ep_key, m, eff))
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Primary preferred.", "note": "OK"}',
                        "reasoning_content": "Thinking...",
                    }
                }],
            },
        )

    client._http_post = fake_post_single  # type: ignore[method-assign]
    r_single = client.generate_json("abstract", "Sys", "Single prompt", ABSTRACT_SCHEMA)
    assert r_single.model == "gemini-deeper-analysis"
    assert single_calls[0][0] in (eps[0], eps[1])
    assert single_calls[0][1] == "gemini-deeper-analysis"
    assert single_calls[0][2] == "medium"

    # 3. Khi khóa cứng model_override='gemini-deeper-analysis' -> tuyệt đối chỉ gọi :4981/:4982
    single_calls.clear()
    r_ov = client.generate_json(
        "abstract",
        "Sys",
        "Override prompt",
        ABSTRACT_SCHEMA,
        model_override="gemini-deeper-analysis",
    )
    assert r_ov.model == "gemini-deeper-analysis"
    assert all(ep in (eps[0], eps[1]) for ep, _, _ in single_calls)


def test_bug_106_fallback_on_transient_errors_false_keeps_primary_on_timeout_but_allows_downgrade_and_no_thinking(
    tmp_path: Path,
):
    """BUG-106:
    1. Mặc định `fallback_on_transient_errors` là `True` (tương thích ngược); `config.yaml` giữ `true`,
       `config.local.gemini-web.example.yaml` đặt sẵn `false`.
    2. Khi đặt `fallback_on_transient_errors=False`:
       - 2 lần `HTTP 504` (`gemini stream stalled`) liên tiếp chạm `max_deadline_retries=1` hoặc
         3 lần `HTTP 502` rỗng PHẢI ném `LLMError` tạm thời trên model chính, tuyệt đối KHÔNG trượt sang
         `fallback_models` (`gemini-everyday-help`) trên các tài khoản vẫn khỏe model chính.
       - Ngược lại, khi `fallback_on_transient_errors=True`, cùng tình huống `HTTP 504` vẫn trượt sang
         `gemini-everyday-help` như hành vi cũ.
    3. Khi đặt `fallback_on_transient_errors=False`, các trường hợp không khả dụng model thực sự
       (`downgrade` với `strict_model=True`, `missing_reasoning` với `require_reasoning=True`,
       `unsupported_model` HTTP 400) VÀ lập lịch 4/4 luồng với tài khoản đã cách ly model chính (`BUG-104`)
       PHẢI vẫn chuyển sang `gemini-everyday-help` (`high`) bình thường.
    4. `/api/provider/config` và `/api/provider/status` lưu & trả đúng `fallback_on_transient_errors`."""
    import yaml
    from tomtat.config import get_openai_compat_config
    from tomtat.web import create_app

    # 1. Mặc định & hợp đồng file cấu hình
    assert get_openai_compat_config({})["fallback_on_transient_errors"] is True
    repo_root = PROJECT_ROOT
    base_cfg = yaml.safe_load((repo_root / "config.yaml").read_text(encoding="utf-8"))
    ex_cfg = yaml.safe_load((repo_root / "config.local.gemini-web.example.yaml").read_text(encoding="utf-8"))
    assert base_cfg["openai_compat"]["fallback_on_transient_errors"] is True
    assert ex_cfg["openai_compat"]["fallback_on_transient_errors"] is False

    eps4 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984)]
    stall_504_body = {
        "error": {
            "message": (
                "after 2 attempts: gemini stream stalled: no initial thinking or answer "
                "for 1m10s before the answer started (bytes=224, labels=0)"
            )
        }
    }

    # 2a. fallback_on_transient_errors=False + HTTP 504 x2 -> giữ nguyên model chính, KHÔNG gọi everyday-help
    cfg_strict_fb = _make_proxy_cfg(
        tmp_path,
        base_url=eps4[0],
        base_urls=eps4,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        max_workers=4,
        max_retries=2,
        max_deadline_retries=1,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"abstract": "medium"},
            "gemini-everyday-help": {"abstract": "high"},
        },
    )
    client_no_fb = OpenAICompatClient(cfg_strict_fb)
    seen_504: list[str] = []

    def fake_504(url, *, headers, payload, timeout_s, cancel_ev):
        seen_504.append(payload["model"])
        return _FakeResp(504, stall_504_body)

    client_no_fb._http_post = fake_504  # type: ignore[method-assign]
    with pytest.raises(LLMError) as ei:
        client_no_fb.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "504" in str(ei.value) and "gemini-deeper-analysis" in str(ei.value)
    assert seen_504 == ["gemini-deeper-analysis", "gemini-deeper-analysis"]

    # 2b. HTTP 502 rỗng x3 với fallback_on_transient_errors=False -> KHÔNG gọi everyday-help
    seen_502: list[str] = []

    def fake_502(url, *, headers, payload, timeout_s, cancel_ev):
        seen_502.append(payload["model"])
        return _FakeResp(502, {"error": {"message": "empty generate response from Gemini"}})

    client_no_fb._http_post = fake_502  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        client_no_fb.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert seen_502 == ["gemini-deeper-analysis"] * 3

    # 2c. Tương thích ngược: fallback_on_transient_errors=True -> sau 2 lần 504 vẫn trượt sang everyday-help
    cfg_legacy_fb = copy.deepcopy(cfg_strict_fb)
    cfg_legacy_fb["openai_compat"]["fallback_on_transient_errors"] = True
    client_legacy = OpenAICompatClient(cfg_legacy_fb)
    seen_legacy: list[str] = []

    def fake_legacy(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        seen_legacy.append(m)
        if m == "gemini-deeper-analysis":
            return _FakeResp(504, stall_504_body)
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Legacy fallback OK.", "note": "OK"}',
                        "reasoning_content": "Thinking...",
                    }
                }],
            },
        )

    client_legacy._http_post = fake_legacy  # type: ignore[method-assign]
    res_legacy = client_legacy.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res_legacy.model == "gemini-everyday-help"
    assert seen_legacy == ["gemini-deeper-analysis", "gemini-deeper-analysis", "gemini-everyday-help"]

    # 3a. Downgrade trên mọi tài khoản + fallback_on_transient_errors=False -> VẪN trượt sang everyday-help (high)
    eps2 = eps4[:2]
    cfg_dg = copy.deepcopy(cfg_strict_fb)
    cfg_dg["openai_compat"]["base_urls"] = eps2
    client_dg = OpenAICompatClient(cfg_dg)
    dg_calls: list[tuple[str, str | None]] = []

    def fake_dg(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        eff = payload.get("reasoning_effort")
        dg_calls.append((m, eff))
        if m == "gemini-deeper-analysis":
            return _FakeResp(
                200,
                {
                    "model": "gemini-3.5-flash",
                    "requested_model": m,
                    "choices": [{"message": {"content": '{"abstract": "Downgraded", "note": "OK"}'}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Fallback after downgrade OK.", "note": "OK"}',
                        "reasoning_content": "Deep thinking on everyday-help",
                    }
                }],
            },
        )

    client_dg._http_post = fake_dg  # type: ignore[method-assign]
    res_dg = client_dg.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res_dg.model == "gemini-everyday-help"
    assert dg_calls == [
        ("gemini-deeper-analysis", "medium"),
        ("gemini-deeper-analysis", "medium"),
        ("gemini-everyday-help", "high"),
    ]

    # 3b. Missing reasoning trên mọi tài khoản + fallback_on_transient_errors=False -> VẪN trượt sang everyday-help (high)
    cfg_nr = copy.deepcopy(cfg_dg)
    cfg_nr["openai_compat"]["max_retries"] = 1
    client_nr = OpenAICompatClient(cfg_nr)
    nr_calls: list[tuple[str, str | None]] = []

    def fake_nr(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        eff = payload.get("reasoning_effort")
        nr_calls.append((m, eff))
        if m == "gemini-deeper-analysis":
            return _FakeResp(
                200,
                {
                    "model": m,
                    "requested_model": m,
                    "choices": [{
                        "message": {
                            "content": '{"abstract": "No thinking", "note": "OK"}',
                            "reasoning_content": "",
                        }
                    }],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Fallback after missing thinking OK.", "note": "OK"}',
                        "reasoning_content": "High thinking active",
                    }
                }],
            },
        )

    client_nr._http_post = fake_nr  # type: ignore[method-assign]
    res_nr = client_nr.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res_nr.model == "gemini-everyday-help"
    assert nr_calls[-1] == ("gemini-everyday-help", "high")

    # 3c. Unsupported model (HTTP 400) trên 1 tài khoản + fallback_on_transient_errors=False -> VẪN trượt sang everyday-help
    cfg_unsup = copy.deepcopy(cfg_dg)
    cfg_unsup["openai_compat"]["base_urls"] = [eps4[0]]
    client_unsup = OpenAICompatClient(cfg_unsup)

    def fake_unsup(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        if m == "gemini-deeper-analysis":
            return _FakeResp(400, {"error": {"message": "model 'gemini-deeper-analysis' is not supported"}})
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Fallback after unsupported OK.", "note": "OK"}',
                        "reasoning_content": "Thinking OK",
                    }
                }],
            },
        )

    client_unsup._http_post = fake_unsup  # type: ignore[method-assign]
    res_unsup = client_unsup.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res_unsup.model == "gemini-everyday-help"

    # 3d. Lập lịch 4/4 luồng song song (BUG-104) khi 2 tài khoản ở dự phòng + fallback_on_transient_errors=False
    client_p4 = OpenAICompatClient(cfg_strict_fb)
    client_p4._quarantine_endpoint(client_p4._endpoints[2], "downgrade", "Hạ cấp TK#3", model="gemini-deeper-analysis")
    client_p4._quarantine_endpoint(client_p4._endpoints[3], "downgrade", "Hạ cấp TK#4", model="gemini-deeper-analysis")
    barrier = threading.Barrier(4, timeout=3.0)
    dispatched: dict[str, tuple[str, str | None]] = {}
    d_lock = threading.Lock()

    def fake_p4(url, *, headers, payload, timeout_s, cancel_ev):
        ep_key = url.rsplit("/chat/completions", 1)[0]
        m = payload["model"]
        with d_lock:
            dispatched[ep_key] = (m, payload.get("reasoning_effort"))
        barrier.wait()
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Parallel 4/4 OK.", "note": "OK"}',
                        "reasoning_content": "Thinking...",
                    }
                }],
            },
        )

    client_p4._http_post = fake_p4  # type: ignore[method-assign]
    errs: list[Exception] = []

    def _run_w(i: int):
        try:
            client_p4.generate_json("abstract", "Sys", f"P{i}", ABSTRACT_SCHEMA)
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    ts = [threading.Thread(target=_run_w, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=5.0)
    assert not errs
    assert dispatched[eps4[0]] == ("gemini-deeper-analysis", "medium")
    assert dispatched[eps4[1]] == ("gemini-deeper-analysis", "medium")
    assert dispatched[eps4[2]] == ("gemini-everyday-help", "high")
    assert dispatched[eps4[3]] == ("gemini-everyday-help", "high")

    # 4. API round-trip /api/provider/config & /api/provider/status
    app = create_app(cfg_strict_fb, mock=True)
    tc = app.test_client()
    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "probe": False,
            "openai_compat": {"fallback_on_transient_errors": False},
        },
    )
    assert r_save.status_code == 200
    assert r_save.get_json()["provider_info"]["fallback_on_transient_errors"] is False

    r_st = tc.get("/api/provider/status")
    assert r_st.status_code == 200
    st_json = r_st.get_json()
    assert st_json["provider_info"]["fallback_on_transient_errors"] is False
    assert st_json["openai_compat"]["fallback_on_transient_errors"] is False


def test_bug_110_proxy_account_lock_blocks_calls_probe_persists_and_auto_unlocks_on_schedule(
    tmp_path: Path,
    monkeypatch,
):
    """BUG-110 (Core/Pool/Probe):
    1. Khóa tạm tài khoản Proxy lưu bền vững xuống `work/proxy_locked_accounts.json`,
       bỏ qua hoàn toàn tài khoản bị khóa ở mọi model/bước, không bị xóa bởi `reset_endpoint_health()`
       và vẫn tồn tại qua lần khởi tạo `OpenAICompatClient` mới.
    2. Kể cả khi chỉ cấu hình duy nhất 1 tài khoản (`n == 1`), khóa tạm PHẢI chặn tuyệt đối
       (0 HTTP call) và ném `LLMAllProxyLockedError`.
    3. `probe_openai_compat` bỏ qua hoàn toàn tài khoản đang khóa (0 HTTP probe tới cổng khóa),
       báo xanh `all_ok=True` trên các tài khoản đang mở, và trả `all_locked=True` khi khóa hết.
    4. Hẹn giờ mở khóa tự động (`unlock_at_epoch`): từ chối mốc quá khứ; khi tới giờ hẹn tự gỡ khóa
       trên đĩa + RAM VÀ tự xóa sạch cách ly runtime cũ (`missing_reasoning`/`downgrade`) để chạy lại mới."""
    from tomtat.llm import LLMAllProxyLockedError
    from tomtat.llm.openai_compat import (
        get_proxy_lock_summary,
        lock_proxy_account_on_disk,
        probe_openai_compat,
        resolve_proxy_locks_path,
        unlock_proxy_accounts_on_disk,
    )
    import tomtat.llm.openai_compat.probe as probe_mod

    eps4 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps4[0],
        base_urls=eps4,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        model_by_step={"judge": "gemini-auto"},
        strict_model=True,
        require_reasoning=True,
        max_workers=4,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        backoff_base_s=0.0,
        backoff_max_s=0.0,
    )

    # 1. Validate từ chối mốc giờ trong quá khứ
    with pytest.raises(ValueError):
        lock_proxy_account_on_disk(cfg, eps4[0], unlock_at_epoch=time.time() - 30.0)

    # 2. Khóa vô thời hạn TK#1 (:4981) -> lưu trên đĩa, sống qua client mới & reset_endpoint_health()
    entry = lock_proxy_account_on_disk(cfg, eps4[0], note="Hết limit Pro")
    assert entry["base_url"] == eps4[0]
    assert entry["unlock_at_epoch"] is None
    assert resolve_proxy_locks_path(cfg).exists()

    client = OpenAICompatClient(cfg)
    client.reset_endpoint_health()
    statuses = client.get_endpoints_status()
    assert statuses[0]["manual_locked"] is True
    assert statuses[0]["disabled_kind"] == "manual_locked"
    assert statuses[0]["lock_note"] == "Hết limit Pro"
    assert all(not s["manual_locked"] for s in statuses[1:])

    called_urls: list[str] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_key = url.rsplit("/chat/completions", 1)[0]
        called_urls.append(ep_key)
        m = payload["model"]
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "OK.", "note": "OK"}',
                        "reasoning_content": "Thinking...",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    for _ in range(8):
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert eps4[0] not in called_urls
    assert set(called_urls) == set(eps4[1:])

    # 3. Probe bỏ qua hoàn toàn TK#1 đang khóa (0 HTTP probe tới :4981)
    probed_urls: list[str] = []

    def fake_probe_single(base_url, *, api_key, configured_model, hidden_set, timeout_s=5.0):
        probed_urls.append(base_url)
        return {
            "ok": True,
            "reachable": True,
            "base_url": base_url,
            "label": f"Proxy ({base_url})",
            "configured_model": configured_model,
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis", "gemini-everyday-help"],
            "hidden_models": [],
            "status_code": 200,
            "latency_ms": 12,
            "error": "",
        }

    monkeypatch.setattr(probe_mod, "_probe_single_openai_endpoint", fake_probe_single)
    pr = probe_openai_compat(cfg)
    assert eps4[0] not in probed_urls
    assert probed_urls == eps4[1:]
    assert pr["ok"] is True
    assert pr["all_ok"] is True
    assert pr["healthy_endpoints"] == 3
    assert pr["active_endpoints"] == 3
    assert pr["locked_endpoints"] == 1
    assert pr["total_endpoints"] == 4
    assert pr["endpoints"][0]["manual_locked"] is True
    assert pr["endpoints"][0]["skipped"] is True

    # 4. Hẹn giờ mở khóa tự động trên TK#2 (:4982) đang bị cách ly runtime `missing_reasoning`
    client._quarantine_endpoint(
        client._endpoints[1], "missing_reasoning", "Thiếu Thinking cũ", model="gemini-deeper-analysis"
    )
    client.lock_account(eps4[1], unlock_at_epoch=time.time() + 0.25, note="Reset 22:30")
    st_mid = client.get_endpoints_status()
    assert st_mid[1]["manual_locked"] is True
    assert st_mid[1]["unlock_at_epoch"] is not None

    # Trong lúc khóa, :4982 không được gọi
    called_urls.clear()
    for _ in range(4):
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert eps4[0] not in called_urls and eps4[1] not in called_urls

    # Chờ qua mốc hẹn giờ -> tự mở khóa & tự xóa sạch cách ly runtime cũ trên :4982
    time.sleep(0.35)
    st_after = client.get_endpoints_status()
    assert st_after[1]["manual_locked"] is False
    assert st_after[1]["disabled"] is False
    assert st_after[1]["disabled_kind"] == ""
    assert st_after[1]["disabled_models"] == []

    # 5. Khóa tất cả 4 tài khoản -> probe trả all_locked=True (0 HTTP), generate_json ném LLMAllProxyLockedError
    probed_urls.clear()
    for u in eps4:
        client.lock_account(u, note="Đều hết limit")
    pr_all = probe_openai_compat(cfg)
    assert probed_urls == []
    assert pr_all["all_locked"] is True
    assert pr_all["ok"] is False
    assert pr_all["locked_endpoints"] == 4
    assert pr_all["active_endpoints"] == 0

    called_urls.clear()
    with pytest.raises(LLMAllProxyLockedError) as ei_all:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert ei_all.value.has_schedule is False
    assert called_urls == []

    # 6. Mở khóa tất cả & kiểm tra riêng trường hợp n == 1 (chỉ 1 tài khoản Proxy duy nhất)
    unlocked = unlock_proxy_accounts_on_disk(cfg)
    assert len(unlocked) == 4
    assert get_proxy_lock_summary(cfg)["locked_endpoints"] == 0

    single_dir = tmp_path / "single"
    single_dir.mkdir(parents=True, exist_ok=True)
    cfg_one = _make_proxy_cfg(
        single_dir,
        base_url=eps4[0],
        base_urls=[eps4[0]],
        model="gemini-deeper-analysis",
        max_workers=1,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
    )
    c_one = OpenAICompatClient(cfg_one)
    c_one.lock_account(eps4[0], unlock_at_epoch=time.time() + 120.0)
    one_calls: list[str] = []
    c_one._http_post = lambda *a, **kw: one_calls.append("hit")  # type: ignore[method-assign]
    with pytest.raises(LLMAllProxyLockedError) as ei_one:
        c_one.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert ei_one.value.has_schedule is True
    assert ei_one.value.unlock_in_s > 0
    assert one_calls == []


def test_bug_110_live_batch_soft_drain_dynamic_scaling_scheduled_pause_and_api_ui_contract(
    tmp_path: Path,
    monkeypatch,
):
    """BUG-110 (API / BatchManager / UI Contract):
    1. API `/api/provider/proxy-accounts/lock` & `/unlock` cho phép khóa/mở NGAY KHI BATCH ĐANG CHẠY
       (không trả 409), tự co/giãn `allowed_workers` & `pool_scaling` theo số tài khoản mở,
       và giữ nguyên request đang dở trên tài khoản vừa khóa (soft-drain) rồi không giao thêm việc.
    2. Khi khóa hết toàn bộ tài khoản:
       - Không có hẹn giờ -> `BatchManager.start()` chặn ngay (`all_proxy_locked=True`),
         `/api/file/<stem>/rerun` trả HTTP 400 (`all_proxy_locked=True`).
       - Có ít nhất 1 tài khoản hẹn giờ mở khóa -> `BatchManager.start()` vào chế độ tạm nghỉ
         (`waiting_proxy_unlock=True`), `status()` báo `proxy_lock_pause_remaining_s`,
         và tự động đánh thức chạy hoàn tất khi tới giờ hẹn.
    3. Kiểm tra hợp đồng giao diện Web (`provider.js`, `batch.js`, `sidebar.js`, `state.js`, `logs.js`, `app.js`, `layout.css`)."""
    from docx import Document
    from tomtat.config import get_pool_scaling
    from tomtat.llm.openai_compat import OpenAICompatClient
    from tomtat.services.batch_service import BatchManager
    from tomtat.web import create_app

    eps3 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps3[0],
        base_urls=eps3,
        model="gemini-deeper-analysis",
        fallback_models=[],
        max_workers=3,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        strict_model=False,
        require_reasoning=False,
    )
    cfg.input_dir.mkdir(parents=True, exist_ok=True)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)

    for stem in ("S11001", "S11002", "S11003", "S11004"):
        d = Document()
        d.add_paragraph(f"Nội dung mẫu {stem} đủ dài để chạy kiểm thử tính năng khóa tài khoản.")
        d.save(cfg.input_dir / f"{stem}.docx")

    # 1. Kiểm tra API lock/unlock + get_pool_scaling + /api/provider/status
    app = create_app(cfg, mock=False)
    tc = app.test_client()

    r_st0 = tc.get("/api/provider/status")
    assert r_st0.status_code == 200
    d0 = r_st0.get_json()
    assert len(d0["live_endpoints"]) == 3
    assert d0["pool_scaling"]["active_endpoint_count"] == 3
    assert d0["pool_scaling"]["recommended_workers"] == 3

    # Khóa TK#1 không hẹn giờ -> scaling tự co xuống 2 luồng, nhưng giữ trần max_workers=3
    r_lk1 = tc.post(
        "/api/provider/proxy-accounts/lock",
        json={"base_url": eps3[0], "note": "Hết limit Pro"},
    )
    assert r_lk1.status_code == 200
    dl1 = r_lk1.get_json()
    assert dl1["ok"] is True
    assert dl1["pool_scaling"]["active_endpoint_count"] == 2
    assert dl1["pool_scaling"]["locked_endpoint_count"] == 1
    assert dl1["pool_scaling"]["recommended_workers"] == 2
    assert dl1["pool_scaling"]["max_workers"] == 3
    assert dl1["allowed_workers"] == 2
    assert dl1["live_endpoints"][0]["manual_locked"] is True

    # Từ chối mốc hẹn giờ quá khứ qua API
    r_bad = tc.post(
        "/api/provider/proxy-accounts/lock",
        json={"base_url": eps3[1], "unlock_at_epoch": time.time() - 10.0},
    )
    assert r_bad.status_code == 400

    # Khóa hết cả 3 tài khoản không hẹn giờ -> /api/batch/start và /api/file/<stem>/rerun đều chặn rõ ràng
    assert tc.post("/api/provider/proxy-accounts/lock", json={"base_url": eps3[1]}).status_code == 200
    assert tc.post("/api/provider/proxy-accounts/lock", json={"base_url": eps3[2]}).status_code == 200
    assert get_pool_scaling(cfg)["active_endpoint_count"] == 0

    r_b_blocked = tc.post("/api/batch/start", json={"stems": ["S11001"], "mock": False})
    assert r_b_blocked.status_code == 200
    assert r_b_blocked.get_json()["ok"] is False
    assert r_b_blocked.get_json()["all_proxy_locked"] is True

    r_re_blocked = tc.post("/api/file/S11001/rerun", json={"step": "all", "mock": False})
    assert r_re_blocked.status_code == 400
    assert r_re_blocked.get_json()["all_proxy_locked"] is True

    # Mở khóa tất cả qua API
    r_ua = tc.post("/api/provider/proxy-accounts/unlock", json={"all": True})
    assert r_ua.status_code == 200
    assert r_ua.get_json()["unlocked_count"] == 3
    assert r_ua.get_json()["pool_scaling"]["active_endpoint_count"] == 3

    # 2. Soft-drain & dynamic concurrency mid-batch + scheduled pause & auto-resume
    live_client = OpenAICompatClient(cfg)
    ep1_started = threading.Event()
    ep1_release = threading.Event()
    calls_by_ep: dict[str, int] = {u: 0 for u in eps3}
    c_lock = threading.Lock()

    def fake_post_batch(url, *, headers, payload, timeout_s, cancel_ev):
        ep_key = url.rsplit("/chat/completions", 1)[0]
        with c_lock:
            calls_by_ep[ep_key] = calls_by_ep.get(ep_key, 0) + 1
            hit_n = calls_by_ep[ep_key]
        if ep_key == eps3[0] and hit_n == 1:
            ep1_started.set()
            ep1_release.wait(timeout=4.0)
        else:
            time.sleep(0.05)
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{
                    "message": {
                        "content": '{"abstract": "Tóm tắt chuẩn.", "note": "OK"}',
                        "reasoning_content": "Thinking...",
                    }
                }],
            },
        )

    live_client._http_post = fake_post_batch  # type: ignore[method-assign]

    def fake_process_file(docx_path, cfg_in, client_in, **kwargs):
        client_in.generate_json("abstract", "Sys", f"Prompt {docx_path.stem}", ABSTRACT_SCHEMA)
        return {"skipped": False, "state": {"status": "da_co_nhap", "abstract": {"text": "Tóm tắt chuẩn."}}}

    monkeypatch.setattr("tomtat.services.batch_service.process_file", fake_process_file)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c=None: live_client)

    mgr = BatchManager(cfg, client_factory=lambda _c, force_mock=False: live_client)
    res_start = mgr.start(["S11001", "S11002", "S11003", "S11004"], concurrency=None, use_mock=False)
    assert res_start["ok"] is True
    assert ep1_started.wait(timeout=3.0), "TK#1 phải bắt đầu xử lý lượt đầu tiên"

    # Khóa TK#1 NGAY KHI ĐANG CHẠY -> kiểm tra draining=True & allowed_workers tụt từ 3 -> 2
    live_client.lock_account(eps3[0], note="Chạm limit giữa batch")
    mgr.notify_proxy_locks_changed()
    st_draining = live_client.get_endpoints_status()
    assert st_draining[0]["manual_locked"] is True
    assert st_draining[0]["draining"] is True
    assert mgr.get_allowed_workers() == 2

    # Thả cho lượt đang dở trên TK#1 hoàn tất -> toàn bộ 4 file xong, TK#1 chỉ chạy đúng 1 lượt đang dở đó
    ep1_release.set()
    deadline = time.time() + 6.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.05)
    st_done = mgr.status()
    assert st_done["active"] is False
    assert st_done["done_count"] == 4
    assert st_done["err_count"] == 0
    assert calls_by_ep[eps3[0]] == 1, f"TK#1 không được nhận thêm lượt thứ 2 sau khi khóa: {calls_by_ep}"

    # 3. Khóa hết cả 3 tài khoản KÈM HẸN GIỜ MỞ (+0.45s trên TK#2) -> batch tạm nghỉ rồi tự chạy xong khi hết giờ
    live_client.lock_account(eps3[0], note="Khóa vô thời hạn")
    live_client.lock_account(eps3[1], unlock_at_epoch=time.time() + 0.45, note="Reset sớm")
    live_client.lock_account(eps3[2], unlock_at_epoch=time.time() + 60.0, note="Reset muộn")

    calls_before = calls_by_ep[eps3[1]]
    res_wait = mgr.start(["S11001"], concurrency=None, use_mock=False)
    assert res_wait["ok"] is True
    assert res_wait.get("waiting_proxy_unlock") is True

    # Trong lúc chưa tới giờ hẹn -> đang tạm nghỉ chờ mở khóa, chưa gọi TK#2
    st_paused = mgr.status()
    assert st_paused["active"] is True
    assert st_paused["proxy_lock_pause_label"] == "TK#2 :4982"
    assert calls_by_ep[eps3[1]] == calls_before

    # Chờ quá mốc +0.45s -> batch tự đánh thức và hoàn tất S11001 trên TK#2
    deadline2 = time.time() + 5.0
    while mgr.status()["active"] and time.time() < deadline2:
        time.sleep(0.05)
    st_resumed = mgr.status()
    assert st_resumed["active"] is False
    assert st_resumed["done_count"] == 1
    assert st_resumed["err_count"] == 0
    assert calls_by_ep[eps3[1]] == calls_before + 1

    # 4. Kiểm tra hợp đồng Frontend JS/CSS
    static_root = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    prov_js = (static_root / "modules" / "provider.js").read_text(encoding="utf-8")
    assert "/api/provider/proxy-accounts/lock" in prov_js
    assert "/api/provider/proxy-accounts/unlock" in prov_js
    assert "openProxyLockModal" in prov_js
    assert "proxy-lock-modal" in prov_js
    assert "btn-proxy-modal-unlock-all" in prov_js
    assert "data-preset-hours" in prov_js
    batch_js = (static_root / "modules" / "batch.js").read_text(encoding="utf-8")
    assert "proxy_lock_pause_remaining_s" in batch_js
    assert "proxy_lock_stopped_reason" in batch_js
    layout_css = (static_root / "styles" / "layout.css").read_text(encoding="utf-8")
    assert ".rpd-pill.rpd-locked" in layout_css
    assert ".proxy-accounts-panel" in layout_css


def test_bug_115_eight_slot_proxy_provisioning_scan_extension_copy_and_bat_contract(tmp_path: Path, monkeypatch):
    """BUG-115:
    1. `list_proxy_slots` quét đủ 8 slot (`:4981`–`:4988`), chọn đúng `next_free_slot`, phát hiện
       `online_urls` và TUYỆT ĐỐI không lộ chuỗi cookie thật trong kết quả trả về.
    2. `add_proxy_account`:
       - Chuẩn hóa cookie dán kèm `Cookie:` / `GEMINI_COOKIES=`, chặn xuống dòng (`\\n`), chặn thiếu
         `__Secure-1PSID`/`__Secure-1PSIDTS`, chặn trùng tài khoản (cùng SHA-256 fingerprint).
       - Chặn `409` khi batch đang chạy AI; trả `503` khi Docker Desktop chưa chạy (không tạo file rác).
       - Rollback sạch (xóa container lỗi + xóa `proxy5.env` mới tạo / khôi phục file cũ) và ẩn cookie
         trong log (`[REDACTED_COOKIE]`) nếu container chết sớm hoặc không trả 200 `/openai/v1/models`.
       - Khi khởi động thành công slot #5: tạo `proxy5.env` + `cookies5/` (giữ `GEMINI_COOKIE_API_KEY`,
         hỗ trợ `GEMINI_AUTH_USER`), tự thêm `http://127.0.0.1:4985/openai/v1` vào `config.local.yaml`,
         nâng `max_workers` 4 -> 5 và giữ nguyên trần Free Tier `3` khi đổi về `gemini`.
    3. HTTP API `GET /api/provider/proxy-accounts/slots` và `POST /api/provider/proxy-accounts/add` hoạt động chuẩn.
    4. Hợp đồng tĩnh & kiểm chứng thực thi cho `start_proxy.bat`, `khoi_dong_all.bat` (1..8, CRLF),
       `cookie-sync-extension` (`acc1`..`acc8`, `GET_COOKIE_HEADER`, nút Copy Cookie, `badgeForEndpoint`),
       và Web UI `provider.js` (`proxy-add-modal`, `btn-proxy-modal-add-account`, `btn-proxy-scan-ports`)."""
    import shutil
    import subprocess
    from tomtat.services.proxy_account_service import (
        add_proxy_account,
        list_proxy_slots,
        normalize_cookie_header,
        redact_cookie_secrets,
    )
    from tomtat.web import create_app

    # Chuẩn bị thư mục workspace giả lập (có config.yaml + config.local.yaml 4 tài khoản như thực tế)
    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    pdir = tmp_path / "tools" / "gemini-web-proxy"
    pdir.mkdir(parents=True)
    (pdir / "proxy.env.example").write_text(
        "GEMINI_COOKIES=\n"
        "GEMINI_REFRESH_INTERVAL=1440\n"
        "GEMINI_COOKIE_API_KEY=test-sync-key-123\n"
        "APP_ENV=production\n",
        encoding="utf-8",
    )
    for slot in range(1, 5):
        env_name = "proxy.env" if slot == 1 else f"proxy{slot}.env"
        (pdir / env_name).write_text(
            f"GEMINI_COOKIES=SID=sid_acc{slot}; __Secure-1PSID=psid_secret_acc{slot}; __Secure-1PSIDTS=ts_acc{slot}\n"
            "GEMINI_COOKIE_API_KEY=test-sync-key-123\n",
            encoding="utf-8",
        )

    eps4 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984)]
    save_local_config_override(
        tmp_path,
        {
            "llm": {"provider": "openai_compat"},
            "openai_compat": {
                "base_url": eps4[0],
                "base_urls": eps4,
                "model": "gemini-deeper-analysis",
                "max_workers": 4,
            },
        },
    )
    cfg = load_config(root=tmp_path)
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)

    # 1. list_proxy_slots quét đủ 8 slot, không lộ cookie, chọn đúng slot #5
    def fake_prober_scan(port: int) -> dict:
        if port in (4981, 4982, 4983, 4984):
            return {"online": True, "reachable": True, "status_code": 200, "models": ["gemini-deeper-analysis"], "models_count": 1, "latency_ms": 12, "error": ""}
        return {"online": False, "reachable": False, "status_code": 0, "models": [], "models_count": 0, "latency_ms": None, "error": "refused"}

    def fake_docker_ok(args: list[str], *, timeout_s: float = 30.0):
        return 0, "27.0.0", ""

    slots_res = list_proxy_slots(
        cfg,
        probe_running=True,
        check_docker=True,
        docker_runner=fake_docker_ok,
        port_prober=fake_prober_scan,
    )
    assert slots_res["ok"] is True
    assert len(slots_res["slots"]) == 8
    assert slots_res["next_free_slot"] == 5
    assert slots_res["online_urls"] == eps4
    assert slots_res["docker_running"] is True
    serialized = json.dumps(slots_res)
    assert "psid_secret_acc1" not in serialized and "ts_acc1" not in serialized

    # 2a. Xác thực & làm sạch cookie input
    parsed_ck = normalize_cookie_header('  Cookie: SID=abc; __Secure-1PSID=tok5; __Secure-1PSIDTS=ts5  ')
    assert parsed_ck["header"] == "SID=abc; __Secure-1PSID=tok5; __Secure-1PSIDTS=ts5"
    assert parsed_ck["has_sid"] is True and parsed_ck["cookie_count"] == 3
    parsed_env = normalize_cookie_header('GEMINI_COOKIES="SID=abc; __Secure-1PSID=tok5; __Secure-1PSIDTS=ts5"')
    assert parsed_env["header"] == "SID=abc; __Secure-1PSID=tok5; __Secure-1PSIDTS=ts5"
    with pytest.raises(ValueError, match="1 dòng"):
        normalize_cookie_header("SID=a; __Secure-1PSID=b; __Secure-1PSIDTS=c\nAPP_ENV=evil")
    with pytest.raises(ValueError, match="__Secure-1PSID"):
        normalize_cookie_header("SID=only_sid")
    assert "tok_secret" not in redact_cookie_secrets("err __Secure-1PSID=tok_secret; GEMINI_COOKIES=abc")

    # 2b. Chặn trùng tài khoản với TK #1
    dup_resp, dup_code = add_proxy_account(
        cfg,
        {"cookies": "SID=x; __Secure-1PSID=psid_secret_acc1; __Secure-1PSIDTS=ts_new"},
        docker_runner=fake_docker_ok,
        port_prober=fake_prober_scan,
    )
    assert dup_code == 400 and "TK #1" in dup_resp["error"]
    assert not (pdir / "proxy5.env").exists()

    # 2c. Chặn 409 khi batch đang chạy AI
    class _BusyMgr:
        def status(self):
            return {"active": True}

    busy_resp, busy_code = add_proxy_account(
        cfg,
        {"cookies": "SID=s5; __Secure-1PSID=psid_secret_acc5; __Secure-1PSIDTS=ts_acc5"},
        batch_mgr=_BusyMgr(),
        docker_runner=fake_docker_ok,
        port_prober=fake_prober_scan,
    )
    assert busy_code == 409 and busy_resp["ok"] is False

    # 2d. Docker chưa chạy -> 503 và không tạo file rác proxy5.env
    def fake_docker_down(args: list[str], *, timeout_s: float = 30.0):
        return 1, "", "error during connect: pipe docker_engine not found"

    down_resp, down_code = add_proxy_account(
        cfg,
        {"cookies": "SID=s5; __Secure-1PSID=psid_secret_acc5; __Secure-1PSIDTS=ts_acc5"},
        docker_runner=fake_docker_down,
        port_prober=fake_prober_scan,
    )
    assert down_code == 503 and "Docker Desktop" in down_resp["error"]
    assert not (pdir / "proxy5.env").exists()

    # 2e. Container chết sớm (cookie bị Google từ chối) -> rollback xóa proxy5.env & ẩn cookie trong lỗi
    docker_cmds_fail: list[list[str]] = []

    def fake_docker_crash(args: list[str], *, timeout_s: float = 30.0):
        docker_cmds_fail.append(list(args))
        if args[0] == "info":
            return 0, "27.0.0", ""
        if args[0] == "image":
            return 0, "ok", ""
        if args[0] == "run":
            return 0, "cid_bad", ""
        if args[0] == "inspect":
            return 0, "false", ""
        if args[0] == "logs":
            return 0, "auth failed __Secure-1PSID=psid_bad_5 rejected by Google", ""
        return 0, "", ""

    crash_resp, crash_code = add_proxy_account(
        cfg,
        {"cookies": "SID=s5; __Secure-1PSID=psid_bad_5; __Secure-1PSIDTS=ts_bad_5"},
        docker_runner=fake_docker_crash,
        port_prober=lambda _p: {"online": False, "reachable": False, "status_code": 0, "models": [], "models_count": 0, "latency_ms": None, "error": "refused"},
        sleep_fn=lambda _s: None,
        max_wait_s=4.0,
    )
    assert crash_code == 400 and crash_resp["ok"] is False
    assert "psid_bad_5" not in crash_resp["error"]
    assert "[REDACTED_COOKIE]" in crash_resp["error"]
    assert not (pdir / "proxy5.env").exists(), "Phải rollback xóa proxy5.env khi container lỗi"
    assert any(c[:2] == ["rm", "-f"] and "gemini-web-to-api-5" in c for c in docker_cmds_fail)

    # 2f. Khởi chạy thành công slot #5 -> tạo proxy5.env + cookies5/, cập nhật config.local.yaml lên 5 luồng
    docker_cmds_ok: list[list[str]] = []
    probe_calls_5 = 0

    def fake_docker_run_ok(args: list[str], *, timeout_s: float = 30.0):
        docker_cmds_ok.append(list(args))
        if args[0] == "info":
            return 0, "27.0.0", ""
        if args[0] == "image":
            return 0, "ok", ""
        if args[0] == "run":
            return 0, "cid_acc5", ""
        if args[0] == "inspect":
            return 0, "true", ""
        return 0, "", ""

    def fake_prober_slot5(port: int) -> dict:
        nonlocal probe_calls_5
        if port == 4985:
            probe_calls_5 += 1
            if probe_calls_5 >= 2:
                return {"online": True, "reachable": True, "status_code": 200, "models": ["gemini-deeper-analysis", "gemini-auto"], "models_count": 2, "latency_ms": 18, "error": ""}
            return {"online": False, "reachable": False, "status_code": 0, "models": [], "models_count": 0, "latency_ms": None, "error": "starting"}
        return fake_prober_scan(port)

    reset_called: list[bool] = []
    add_resp, add_code = add_proxy_account(
        cfg,
        {
            "cookies": "Cookie: SID=s5; __Secure-1PSID=psid_secret_acc5; __Secure-1PSIDTS=ts_acc5",
            "auth_user": "2",
            "auto_add_to_config": True,
            "auto_scale_workers": True,
            "probe": False,
        },
        docker_runner=fake_docker_run_ok,
        port_prober=fake_prober_slot5,
        reset_client_fn=lambda: reset_called.append(True),
        sleep_fn=lambda _s: None,
        max_wait_s=10.0,
    )
    assert add_code == 200 and add_resp["ok"] is True
    assert add_resp["slot"] == 5 and add_resp["port"] == 4985
    assert add_resp["base_url"] == "http://127.0.0.1:4985/openai/v1"
    assert add_resp["container_name"] == "gemini-web-to-api-5"
    assert "psid_secret_acc5" not in json.dumps(add_resp)
    assert reset_called == [True]
    assert add_resp["provider_info"]["endpoint_count"] == 5
    assert add_resp["provider_info"]["max_workers"] == 5
    assert add_resp["pool_scaling"]["max_workers"] == 5
    assert add_resp["pool_scaling"]["concurrency_options"] == [1, 2, 3, 4, 5]

    env5_txt = (pdir / "proxy5.env").read_text(encoding="utf-8")
    assert "GEMINI_COOKIES=SID=s5; __Secure-1PSID=psid_secret_acc5; __Secure-1PSIDTS=ts_acc5" in env5_txt
    assert "GEMINI_COOKIE_API_KEY=test-sync-key-123" in env5_txt
    assert "GEMINI_AUTH_USER=2" in env5_txt
    assert (pdir / "cookies5").is_dir()
    run_cmd = next(c for c in docker_cmds_ok if c[0] == "run")
    assert "127.0.0.1:4985:4981" in run_cmd and "gemini-web-to-api-5" in run_cmd

    # Chuyển về AI Studio vẫn kẹp trần 3 luồng Free Tier
    cfg_gem = copy.deepcopy(cfg)
    cfg_gem["llm"] = {"provider": "gemini"}
    assert get_pool_scaling(cfg_gem, api_keys=["AIzaKey_" + str(i) for i in range(10)])["max_workers"] == 3

    # 3. Kiểm tra HTTP API qua Flask test_client()
    import tomtat.web.routes.system as sys_routes

    app = create_app(cfg, mock=True)
    tc = app.test_client()
    monkeypatch.setattr(
        sys_routes,
        "list_proxy_slots",
        lambda c, **kw: list_proxy_slots(c, probe_running=False, check_docker=False),
    )
    r_slots = tc.get("/api/provider/proxy-accounts/slots?probe=0&docker=0")
    assert r_slots.status_code == 200
    d_slots = r_slots.get_json()
    assert d_slots["ok"] is True and d_slots["next_free_slot"] == 6 and len(d_slots["slots"]) == 8

    monkeypatch.setattr(
        sys_routes,
        "add_proxy_account",
        lambda c, payload, **kw: add_proxy_account(
            c,
            payload,
            batch_mgr=kw.get("batch_mgr"),
            docker_runner=fake_docker_run_ok,
            port_prober=lambda p: {"online": True, "reachable": True, "status_code": 200, "models": ["gemini-pro"], "models_count": 1, "latency_ms": 10, "error": ""},
            probe_fn=lambda _cfg: {"ok": True, "endpoints": []},
            reset_client_fn=lambda: None,
            sleep_fn=lambda _s: None,
        ),
    )
    r_add6 = tc.post(
        "/api/provider/proxy-accounts/add",
        json={"cookies": "SID=s6; __Secure-1PSID=psid_secret_acc6; __Secure-1PSIDTS=ts_acc6"},
    )
    assert r_add6.status_code == 200
    d_add6 = r_add6.get_json()
    assert d_add6["ok"] is True and d_add6["slot"] == 6 and d_add6["pool_scaling"]["max_workers"] == 6

    # 4. Hợp đồng tĩnh + thực thi: start_proxy.bat, khoi_dong_all.bat, cookie-sync-extension, provider.js
    real_proxy_dir = PROJECT_ROOT / "tools" / "gemini-web-proxy"
    sb_raw = (real_proxy_dir / "start_proxy.bat").read_bytes()
    assert sb_raw.count(b"\n") == sb_raw.count(b"\r\n")
    sb_txt = sb_raw.decode("utf-8")
    assert "EnableDelayedExpansion" not in sb_txt
    for n in range(2, 9):
        port = 4980 + n
        assert f'"proxy{n}.env"' in sb_txt and f'"cookies{n}"' in sb_txt and f'"{port}"' in sb_txt
        assert f'"gemini-web-to-api-{n}"' in sb_txt

    ab_raw = (real_proxy_dir / "khoi_dong_all.bat").read_bytes()
    assert ab_raw.count(b"\n") == ab_raw.count(b"\r\n")
    ab_txt = ab_raw.decode("utf-8")
    assert "EnableDelayedExpansion" not in ab_txt
    for n in range(2, 9):
        port = 4980 + n
        assert f'"proxy{n}.env"' in ab_txt and f'"cookies{n}"' in ab_txt and f'"{port}"' in ab_txt

    ext_dir = real_proxy_dir / "cookie-sync-extension"
    defs = json.loads((ext_dir / "defaults.json").read_text(encoding="utf-8"))
    ep_map = {e["id"]: e["url"] for e in (defs.get("endpoints") or [])}
    for n in range(1, 9):
        assert ep_map.get(f"acc{n}") == f"http://127.0.0.1:{4980 + n}"
    pop_html = (ext_dir / "popup.html").read_text(encoding="utf-8")
    pop_js = (ext_dir / "popup.js").read_text(encoding="utf-8")
    bg_js = (ext_dir / "background.js").read_text(encoding="utf-8")
    assert 'id="btn-copy-cookie"' in pop_html and 'value="acc8"' in pop_html
    assert "GET_COOKIE_HEADER" in pop_js and "GET_COOKIE_HEADER" in bg_js
    assert "copyCookieHeader" in pop_js

    node_exe = shutil.which("node")
    if node_exe:
        m_fn = re.search(r"function badgeForEndpoint\([\s\S]*?\n\}", bg_js)
        assert m_fn is not None
        js_eval = (
            m_fn.group(0)
            + "\nconst out = [1,2,3,4,5,6,7,8].map(n => badgeForEndpoint('acc'+n));"
            + "\nconsole.log(JSON.stringify(out));"
        )
        res_node = subprocess.run([node_exe, "-e", js_eval], capture_output=True, text=True, check=True, timeout=10)
        assert json.loads(res_node.stdout.strip()) == [str(n) for n in range(1, 9)]

    static_root = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    prov_js = (static_root / "modules" / "provider.js").read_text(encoding="utf-8")
    assert "btn-proxy-modal-add-account" in prov_js
    assert "btn-proxy-scan-ports" in prov_js
    assert "proxy-add-modal" in prov_js
    assert "/api/provider/proxy-accounts/slots" in prov_js
    assert "/api/provider/proxy-accounts/add" in prov_js


def test_bug_116_extension_copy_cookie_direct_read_sync_clipboard_and_manual_fallback():
    """BUG-116:
    1. `manifest.json` PHẢI khai báo quyền `"clipboardWrite"` bên cạnh `"cookies"` và `*://*.google.com/*`.
    2. `popup.js` PHẢI đọc trực tiếp `chrome.cookies.getAll({ url: "https://gemini.google.com/app" })`
       (hoạt động ngay cả khi Service Worker `background.js` cũ chưa có `GET_COOKIE_HEADER`),
       preload cookie lúc mở popup, copy đồng bộ ngay trong tick click trước khi `await`,
       hiển thị kết quả ở `#copy-feedback` riêng (không bị `render()` ghi đè) và bung ô
       `#manual-copy-box` khi trình duyệt chặn clipboard.
    3. Kiểm chứng thực thi thực tế `popup.js` bằng Node.js cho 3 kịch bản:
       - Copy thành công khi `sendMessage` trả `undefined` (Service Worker bản cũ) và `render()` chạy sau không xóa `#copy-feedback`.
       - Khi cả `execCommand("copy")` và `navigator.clipboard.writeText` thất bại -> hiện `#manual-copy-box` chứa trọn bộ cookie đã select.
       - Khi thiếu `SID` -> hiện cảnh báo rõ ở `#copy-feedback` hướng dẫn bấm Tải lại (↻)."""
    import shutil
    import subprocess

    ext_dir = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "cookie-sync-extension"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    perms = set(manifest.get("permissions") or [])
    assert {"cookies", "alarms", "storage", "clipboardWrite"}.issubset(perms)
    hosts = set(manifest.get("host_permissions") or [])
    assert "*://*.google.com/*" in hosts and "*://gemini.google.com/*" in hosts

    pop_html = (ext_dir / "popup.html").read_text(encoding="utf-8")
    pop_js = (ext_dir / "popup.js").read_text(encoding="utf-8")
    assert 'id="copy-feedback"' in pop_html
    assert 'id="manual-copy-box"' in pop_html
    assert "chrome.cookies.getAll" in pop_js
    assert "preloadCookies" in pop_js
    assert "copyTextSync" in pop_js

    node_exe = shutil.which("node")
    assert node_exe, "Cần Node.js để kiểm chứng thực thi popup.js của cookie-sync-extension"

    harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

async function runScenario({ cookiesList, execCopyOk, clipWriteOk, swFails }) {
  const listeners = {};
  const elements = {};
  const createdNodes = [];
  let execCopiedText = "";
  let asyncCopiedText = "";
  let selectedManual = false;

  function makeEl(id, tag = "div") {
    const cls = new Set(id === "copy-feedback" || id === "manual-copy-wrap" ? ["hidden"] : []);
    const el = {
      id,
      tagName: tag.toUpperCase(),
      value: "",
      textContent: "",
      innerHTML: "",
      checked: true,
      disabled: false,
      dataset: {},
      style: {},
      attributes: {},
      children: [],
      classList: {
        add: (...c) => c.forEach((x) => cls.add(x)),
        remove: (...c) => c.forEach((x) => cls.delete(x)),
        contains: (x) => cls.has(x),
      },
      set className(v) {
        cls.clear();
        String(v || "").split(/\s+/).filter(Boolean).forEach((x) => cls.add(x));
      },
      get className() {
        return Array.from(cls).join(" ");
      },
      setAttribute(k, v) { this.attributes[k] = v; },
      appendChild(child) { this.children.push(child); return child; },
      remove() {},
      focus() {
        if (id === "manual-copy-box") selectedManual = true;
      },
      select() {
        if (tag === "textarea" && id !== "manual-copy-box") {
          createdNodes._lastSelectedValue = this.value;
        }
        if (id === "manual-copy-box") selectedManual = true;
      },
      setSelectionRange() {},
      addEventListener(ev, fn) { listeners[`${id}:${ev}`] = fn; },
    };
    return el;
  }

  for (const id of [
    "sel-mode", "chk-enabled", "badge-status", "status-msg", "status-meta",
    "ep-list", "btn-sync", "btn-refresh-sync", "btn-copy-cookie",
    "copy-feedback", "manual-copy-wrap", "manual-copy-box",
  ]) {
    elements[id] = makeEl(id, id === "manual-copy-box" ? "textarea" : "div");
  }

  const sandbox = {
    console,
    URL,
    TextEncoder,
    crypto: globalThis.crypto,
    setTimeout: () => 1,
    clearTimeout: () => {},
    document: {
      getElementById: (id) => elements[id] || null,
      createElement: (tag) => {
        const n = makeEl(`_dyn_${createdNodes.length}`, tag);
        createdNodes.push(n);
        return n;
      },
      body: {
        appendChild: (n) => { createdNodes.push(n); return n; },
      },
      execCommand: (cmd) => {
        if (cmd === "copy" && execCopyOk) {
          execCopiedText = createdNodes._lastSelectedValue || "";
          return true;
        }
        return false;
      },
    },
    navigator: {
      clipboard: {
        writeText: async (txt) => {
          if (!clipWriteOk) throw new Error("NotAllowedError");
          asyncCopiedText = txt;
        },
      },
    },
    chrome: {
      cookies: {
        getAll: async ({ url }) => {
          if (url !== "https://gemini.google.com/app") return [];
          return cookiesList;
        },
      },
      runtime: {
        sendMessage: async (msg) => {
          if (swFails) return undefined;
          if (msg.type === "GET_STATUS") {
            return {
              cfg: { mode: "auto", enabled: true, endpoints: [] },
              lastState: { ok: false, status: "unmatched", message: "STATUS_FROM_SW" },
              localFingerprint: "fp",
              hasSessionCookies: true,
              cookieCount: cookiesList.length,
              probes: [],
            };
          }
          return undefined;
        },
      },
    },
  };

  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  // Đợi preloadCookies() hoàn tất
  await new Promise((r) => setTimeout(r, 30));
  // Bấm nút Copy Cookie
  await listeners["btn-copy-cookie:click"]();
  // Gọi render() sau khi copy để xác minh #copy-feedback không bị ghi đè
  sandbox.render({
    cfg: { mode: "auto", enabled: true, endpoints: [] },
    lastState: { ok: false, status: "unmatched", message: "LATE_RENDER_MSG" },
    localFingerprint: "fp",
    hasSessionCookies: true,
    cookieCount: cookiesList.length,
    probes: [],
  });

  return {
    execCopiedText,
    asyncCopiedText,
    feedbackText: elements["copy-feedback"].textContent,
    feedbackClass: elements["copy-feedback"].className,
    manualHidden: elements["manual-copy-wrap"].classList.contains("hidden"),
    manualValue: elements["manual-copy-box"].value,
    selectedManual,
    btnText: elements["btn-copy-cookie"].textContent,
    statusMsg: elements["status-msg"].textContent,
  };
}

(async () => {
  const fullCookies = [
    { name: "SID", value: "sid_123", domain: ".google.com", path: "/" },
    { name: "__Secure-1PSID", value: "psid_abc", domain: ".google.com", path: "/" },
    { name: "__Secure-1PSIDTS", value: "psidts_xyz", domain: ".google.com", path: "/" },
  ];
  const noSidCookies = [
    { name: "__Secure-1PSID", value: "psid_abc", domain: ".google.com", path: "/" },
    { name: "__Secure-1PSIDTS", value: "psidts_xyz", domain: ".google.com", path: "/" },
  ];

  const s1 = await runScenario({ cookiesList: fullCookies, execCopyOk: true, clipWriteOk: true, swFails: true });
  const s2 = await runScenario({ cookiesList: fullCookies, execCopyOk: false, clipWriteOk: false, swFails: true });
  const s3 = await runScenario({ cookiesList: noSidCookies, execCopyOk: true, clipWriteOk: true, swFails: true });
  console.log(JSON.stringify({ s1, s2, s3 }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        [node_exe, "-e", harness_js, str(ext_dir / "popup.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    )
    out = json.loads(proc.stdout.strip())

    # Kịch bản 1: Service Worker bản cũ (sendMessage=undefined) nhưng Copy vẫn thành công tức thì & render() không đè #copy-feedback
    s1 = out["s1"]
    assert "SID=sid_123" in s1["execCopiedText"] and "__Secure-1PSID=psid_abc" in s1["execCopiedText"]
    assert s1["asyncCopiedText"] == s1["execCopiedText"]
    assert "Đã copy 3 cookies" in s1["feedbackText"] and "is-ok" in s1["feedbackClass"]
    assert s1["manualHidden"] is True
    assert s1["statusMsg"] == "LATE_RENDER_MSG"  # status-msg bị render cập nhật nhưng copy-feedback vẫn còn nguyên!

    # Kịch bản 2: Trình duyệt chặn cả execCommand lẫn navigator.clipboard -> bung ô #manual-copy-box bôi đen sẵn
    s2 = out["s2"]
    assert s2["manualHidden"] is False
    assert "SID=sid_123" in s2["manualValue"] and "__Secure-1PSIDTS=psidts_xyz" in s2["manualValue"]
    assert s2["selectedManual"] is True
    assert "Ctrl+C" in s2["feedbackText"]

    # Kịch bản 3: Thiếu SID -> cảnh báo rõ ở #copy-feedback
    s3 = out["s3"]
    assert "thiếu SID" in s3["feedbackText"] and "is-warn" in s3["feedbackClass"]


def test_bug_117_model_congestion_circuit_breaker_triggers_after_two_errors_and_skips_429_and_refusal(
    tmp_path: Path,
):
    """BUG-117 (Phần 1 — Ngưỡng kích hoạt & phân loại lỗi):
    - HTTP 429 (1155) và refusal bộ lọc tuyệt đối KHÔNG làm tăng streak / KHÔNG mở mạch ngắt nghẽn.
    - 1 lỗi 504 đơn lẻ sau đó OK -> KHÔNG mở mạch ngắt, reset streak về 0.
    - 2 lỗi nghẽn liên tiếp trên toàn pool (504 treo stream / 502 phản hồi rỗng / requests.Timeout)
      -> mở mạch ngắt cố định 600s cho model chính VÀ chuyển ngay lượt thứ 2 đó sang model dự phòng
      (`gemini-everyday-help`, `high`) ngay cả khi `fallback_on_transient_errors=False`.
    - Các lượt kế tiếp trong 600s đi thẳng sang `gemini-everyday-help` (0 lượt gọi `deeper-analysis`).
    - `model_override` ép cứng 1 model vẫn được tôn trọng tuyệt đối."""
    eps5 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984, 4985)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps5[0],
        base_urls=eps5,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=5,
        max_retries=2,
        max_deadline_retries=1,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"abstract": "medium"},
            "gemini-everyday-help": {"abstract": "high"},
        },
    )
    client = OpenAICompatClient(cfg)

    def _ok_resp(model_name: str, text: str = "Tóm tắt chuẩn."):
        return _FakeResp(
            200,
            {
                "model": model_name,
                "requested_model": model_name,
                "choices": [{
                    "message": {
                        "content": json.dumps({"abstract": text, "note": "OK"}, ensure_ascii=False),
                        "reasoning_content": "Đang phân tích ngắn gọn...",
                    }
                }],
            },
        )

    # 1. HTTP 429 (1155) x2 + refusal x2 -> KHÔNG mở mạch ngắt nghẽn
    seq_non_congestion = [
        _FakeResp(429, {"error": {"message": "BardErrorInfo code [13 1155]: Too many requests. Try again later. (1155)"}}),
        _FakeResp(429, {"error": {"message": "BardErrorInfo code [13 1155]: Too many requests. Try again later. (1155)"}}),
        _ok_resp("gemini-deeper-analysis", "OK sau 429."),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": "Là một mô hình ngôn ngữ, tôi không được thiết kế để trợ giúp về điều đó."}}],
            },
        ),
        _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": "Tôi không thể trợ giúp về điều đó, vì tôi chỉ là một mô hình ngôn ngữ."}}],
            },
        ),
        _ok_resp("gemini-deeper-analysis", "OK sau refusal."),
    ]
    calls_1: list[tuple[str, str | None]] = []

    def fake_non_cong(url, *, headers, payload, timeout_s, cancel_ev):
        calls_1.append((payload["model"], payload.get("reasoning_effort")))
        return seq_non_congestion.pop(0)

    client._http_post = fake_non_cong  # type: ignore[method-assign]
    r1 = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    r2 = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert r1.model == "gemini-deeper-analysis" and r2.model == "gemini-deeper-analysis"
    assert all(m == "gemini-deeper-analysis" for m, _ in calls_1)
    assert client.get_model_outages_status() == []

    # 2. 1 lần 504 đơn lẻ rồi thành công -> KHÔNG mở mạch ngắt, reset streak về 0
    seq_single = [
        _FakeResp(504, {"error": {"message": "after 1 attempts: gemini stream stalled: no initial thinking (bytes=224, labels=0)"}}),
        _ok_resp("gemini-deeper-analysis", "OK lượt 2."),
    ]
    calls_2: list[str] = []

    def fake_single(url, *, headers, payload, timeout_s, cancel_ev):
        calls_2.append(payload["model"])
        return seq_single.pop(0)

    client._http_post = fake_single  # type: ignore[method-assign]
    r3 = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert r3.model == "gemini-deeper-analysis"
    assert calls_2 == ["gemini-deeper-analysis", "gemini-deeper-analysis"]
    assert client.get_model_outages_status() == []

    # 3. 2 lỗi nghẽn liên tiếp (504 + 502 rỗng) -> mở mạch ngắt 600s & chuyển ngay lượt đó sang everyday-help (high)
    calls_3: list[tuple[str, str | None]] = []
    deeper_fail_seq = [
        _FakeResp(504, {"error": {"message": "after 1 attempts: gemini stream stalled: no initial thinking (bytes=224, labels=0)"}}),
        _FakeResp(502, {"error": {"message": "after 1 attempts: gemini returned empty response text: stream ended before answer arrived (labels=2, bytes=15173)"}}),
    ]

    def fake_trip(url, *, headers, payload, timeout_s, cancel_ev):
        calls_3.append((payload["model"], payload.get("reasoning_effort")))
        if payload["model"] == "gemini-deeper-analysis":
            if deeper_fail_seq:
                return deeper_fail_seq.pop(0)
            return _FakeResp(504, {"error": {"message": "still stalled"}})
        return _ok_resp(payload["model"], "Fallback everyday-help OK.")

    client._http_post = fake_trip  # type: ignore[method-assign]
    r_trip = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert r_trip.model == "gemini-everyday-help"
    assert calls_3 == [
        ("gemini-deeper-analysis", "medium"),
        ("gemini-deeper-analysis", "medium"),
        ("gemini-everyday-help", "high"),
    ]
    outages = client.get_model_outages_status()
    assert len(outages) == 1
    assert outages[0]["model"] == "gemini-deeper-analysis"
    assert outages[0]["state"] == "cooldown"
    assert outages[0]["remaining_s"] > 500.0
    assert outages[0]["fallback_model"] == "gemini-everyday-help"

    # 4. Trong lúc đang hạ nhiệt 600s: lượt tiếp theo chạy thẳng everyday-help (0 lần gọi deeper-analysis)
    calls_4: list[tuple[str, str | None]] = []

    def fake_during_cd(url, *, headers, payload, timeout_s, cancel_ev):
        calls_4.append((payload["model"], payload.get("reasoning_effort")))
        return _ok_resp(payload["model"], "Chạy thẳng dự phòng.")

    client._http_post = fake_during_cd  # type: ignore[method-assign]
    for _ in range(5):
        res_cd = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
        assert res_cd.model == "gemini-everyday-help"
    assert len(calls_4) == 5
    assert all(m == "gemini-everyday-help" and eff == "high" for m, eff in calls_4)

    # 5. model_override ép cứng deeper-analysis vẫn PHẢI gọi deeper-analysis (không tự bỏ qua)
    calls_5: list[str] = []

    def fake_override(url, *, headers, payload, timeout_s, cancel_ev):
        calls_5.append(payload["model"])
        return _FakeResp(504, {"error": {"message": "stalled"}})

    client._http_post = fake_override  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA, model_override="gemini-deeper-analysis")
    assert calls_5 and all(m == "gemini-deeper-analysis" for m in calls_5)


def test_bug_117_half_open_single_probe_concurrency_recovery_reopen_and_cancel_cleanup(
    tmp_path: Path,
):
    """BUG-117 (Phần 2 — Thăm dò đơn lẻ mỗi 10 phút, phục hồi, tái hạ nhiệt & dọn cờ khi hủy):
    - Khi hết 10 phút hạ nhiệt, chỉ ĐÚNG 1 luồng đi thăm dò `deeper-analysis`; các luồng song song khác
      vẫn chạy thẳng `everyday-help` không bị chặn hay kéo chết chùm.
    - Thăm dò gặp lỗi nghẽn (`504`/`requests.Timeout`) -> mở lại đúng chu kỳ hạ nhiệt 600s và chuyển lượt
      thăm dò đó sang `everyday-help`.
    - Thăm dò bị hủy (`LLMCancelledError`) -> giải phóng cờ `probe_in_flight` sạch sẽ.
    - Thăm dò thành công (`200 OK`) -> đóng mạch ngắt ngay lập tức, đưa cả 5 tài khoản quay lại `deeper-analysis`."""
    import threading
    import requests as _requests
    from tomtat.llm.base import LLMCancelledError

    eps5 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983, 4984, 4985)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps5[0],
        base_urls=eps5,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=5,
        max_retries=2,
        max_deadline_retries=1,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"abstract": "medium"},
            "gemini-everyday-help": {"abstract": "high"},
        },
    )
    client = OpenAICompatClient(cfg)

    def _ok_resp(model_name: str, text: str = "OK."):
        return _FakeResp(
            200,
            {
                "model": model_name,
                "requested_model": model_name,
                "choices": [{
                    "message": {
                        "content": json.dumps({"abstract": text, "note": "OK"}, ensure_ascii=False),
                        "reasoning_content": "Thinking OK...",
                    }
                }],
            },
        )

    # Mở sẵn mạch ngắt bằng 2 lỗi Timeout
    client._record_model_congestion_failure("gemini-deeper-analysis", "ReadTimeout #1")
    active_now, _, _ = client._record_model_congestion_failure("gemini-deeper-analysis", "ReadTimeout #2")
    assert active_now is True

    # Giả lập đã hết 10 phút hạ nhiệt
    with client._pool_lock:
        client._model_outage_until["gemini-deeper-analysis"] = time.monotonic() - 1.0

    # 1. Hai luồng song song vào cùng lúc khi tới hạn thăm dò:
    #    - Luồng A thăm dò `deeper-analysis` (chặn trên gate) -> gặp requests.Timeout -> tái mở hạ nhiệt 600s & chạy fallback
    #    - Luồng B chạy đồng thời PHẢI đi thẳng sang `everyday-help`
    probe_entered = threading.Event()
    release_probe = threading.Event()
    peer_models: list[str] = []
    probe_calls: list[str] = []
    probe_status_during: list[dict] = []

    def fake_concurrent_probe(url, *, headers, payload, timeout_s, cancel_ev):
        m = payload["model"]
        if m == "gemini-deeper-analysis":
            probe_calls.append(m)
            probe_status_during.extend(client.get_model_outages_status())
            probe_entered.set()
            assert release_probe.wait(timeout=5.0)
            raise _requests.ReadTimeout("probe read timed out")
        peer_models.append(m)
        return _ok_resp(m, "Peer fallback OK.")

    client._http_post = fake_concurrent_probe  # type: ignore[method-assign]
    res_box: dict[str, object] = {}

    def _run_probe_worker():
        res_box["probe"] = client.generate_json("abstract", "Sys", "Prompt A", ABSTRACT_SCHEMA)

    t_probe = threading.Thread(target=_run_probe_worker)
    t_probe.start()
    assert probe_entered.wait(timeout=5.0), "Luồng A phải bắt đầu thăm dò deeper-analysis"
    assert probe_status_during and probe_status_during[0]["state"] == "probing"

    # Luồng B chạy trong khi luồng A đang thăm dò -> PHẢI chạy everyday-help ngay
    res_peer = client.generate_json("abstract", "Sys", "Prompt B", ABSTRACT_SCHEMA)
    assert res_peer.model == "gemini-everyday-help"
    assert probe_calls == ["gemini-deeper-analysis"]  # chỉ đúng 1 lượt thăm dò!

    # Cho luồng A kết thúc với ReadTimeout -> tái mở hạ nhiệt 600s & trượt ngay sang everyday-help
    release_probe.set()
    t_probe.join(timeout=5.0)
    assert res_box["probe"].model == "gemini-everyday-help"
    out_after = client.get_model_outages_status()
    assert len(out_after) == 1 and out_after[0]["state"] == "cooldown" and out_after[0]["remaining_s"] > 500.0

    # 2. Hủy lượt thăm dò bằng LLMCancelledError -> PHẢI giải phóng cờ probe_in_flight
    with client._pool_lock:
        client._model_outage_until["gemini-deeper-analysis"] = time.monotonic() - 1.0

    def fake_cancel_probe(url, *, headers, payload, timeout_s, cancel_ev):
        if payload["model"] == "gemini-deeper-analysis":
            raise LLMCancelledError("Người dùng bấm dừng")
        return _ok_resp(payload["model"])

    client._http_post = fake_cancel_probe  # type: ignore[method-assign]
    with pytest.raises(LLMCancelledError):
        client.generate_json("abstract", "Sys", "Prompt Cancel", ABSTRACT_SCHEMA)
    assert client._model_outage_probe_in_flight.get("gemini-deeper-analysis") is False

    # 3. Lượt thăm dò kế tiếp thành công -> đóng mạch ngắt hoàn toàn, khôi phục deeper-analysis cho cả pool
    recovery_calls: list[str] = []

    def fake_recover(url, *, headers, payload, timeout_s, cancel_ev):
        recovery_calls.append(payload["model"])
        return _ok_resp(payload["model"], "Model chính đã hồi phục!")

    client._http_post = fake_recover  # type: ignore[method-assign]
    r_rec1 = client.generate_json("abstract", "Sys", "Prompt Rec 1", ABSTRACT_SCHEMA)
    r_rec2 = client.generate_json("abstract", "Sys", "Prompt Rec 2", ABSTRACT_SCHEMA)
    assert r_rec1.model == "gemini-deeper-analysis"
    assert r_rec2.model == "gemini-deeper-analysis"
    assert recovery_calls == ["gemini-deeper-analysis", "gemini-deeper-analysis"]
    assert client.get_model_outages_status() == []


def test_bug_117_api_reset_outage_config_ui_and_proxy_env_130s_contract(tmp_path: Path):
    """BUG-117 (Phần 3 — Hợp đồng cấu hình, Proxy 130s / MAX_RETRIES=1, API & Web UI):
    - `config.yaml` giữ `model_outage_threshold: 0`, `model_outage_cooldown_s: 600` (tương thích ngược BUG-106);
      `config.local.gemini-web.example.yaml` bật `model_outage_threshold: 2`, `model_outage_cooldown_s: 600`.
    - `tools/gemini-web-proxy/proxy.env.example` và `proxy_account_service._FALLBACK_ENV_TEMPLATE` đặt đồng bộ
      `GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=130` và `GEMINI_MAX_RETRIES=1`.
    - `/api/provider/config`, `/api/provider/status`, `/api/batch/status`, `/api/provider/proxy-models/reset-outage`
      và giao diện Web UI (`index.html`, `provider.js`, `batch.js`, `sidebar.js`, `state.js`, `layout.css`)
      lưu, hiển thị và gỡ mạch ngắt nghẽn đồng bộ."""
    import shutil
    import yaml
    from tomtat.config import get_openai_compat_config
    from tomtat.services import proxy_account_service as pas
    from tomtat.web import create_app

    # 1. Hợp đồng YAML & defaults
    oc_def = get_openai_compat_config({})
    assert oc_def["model_outage_threshold"] == 0
    assert oc_def["model_outage_cooldown_s"] == 600.0

    base_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    ex_cfg = yaml.safe_load((PROJECT_ROOT / "config.local.gemini-web.example.yaml").read_text(encoding="utf-8"))
    assert base_cfg["openai_compat"]["model_outage_threshold"] == 0
    assert base_cfg["openai_compat"]["model_outage_cooldown_s"] == 600
    assert ex_cfg["openai_compat"]["model_outage_threshold"] == 2
    assert ex_cfg["openai_compat"]["model_outage_cooldown_s"] == 600
    assert ex_cfg["openai_compat"]["fallback_on_transient_errors"] is False

    # 2. Hợp đồng Proxy template (130s + MAX_RETRIES=1)
    ex_env = (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "proxy.env.example").read_text(encoding="utf-8")
    for body in (ex_env, pas._FALLBACK_ENV_TEMPLATE):
        assert "GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=130" in body
        assert "GEMINI_MAX_RETRIES=1" in body
        assert "GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=240" in body
        assert "GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=60" in body

    # 3. Hợp đồng API Flask (lưu config, báo trạng thái outage, reset-outage)
    ws = tmp_path / "ws_bug117"
    (ws / "input").mkdir(parents=True)
    (ws / "output").mkdir(parents=True)
    (ws / "work").mkdir(parents=True)
    shutil.copytree(PROJECT_ROOT / "prompts", ws / "prompts")
    shutil.copy2(PROJECT_ROOT / "config.yaml", ws / "config.yaml")
    cfg_ws = load_config(root=ws)
    app = create_app(cfg_ws)
    app.config["TESTING"] = True
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": "http://127.0.0.1:4981/openai/v1",
                "base_urls": [
                    "http://127.0.0.1:4981/openai/v1",
                    "http://127.0.0.1:4982/openai/v1",
                ],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "fallback_on_transient_errors": False,
                "model_outage_threshold": 2,
                "model_outage_cooldown_s": 600,
            },
        },
    )
    assert r_save.status_code == 200
    save_data = r_save.get_json()
    assert save_data["provider_info"]["model_outage_threshold"] == 2
    assert save_data["provider_info"]["model_outage_cooldown_s"] == 600.0

    # Tạo live client và mở mạch ngắt giả lập -> kiểm tra /api/provider/status, /api/batch/status & /reset-outage
    from tomtat.services.client_service import make_client, reset_cached_client

    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)
    live_cli._record_model_congestion_failure("gemini-deeper-analysis", "HTTP 504 stalled #1")
    live_cli._record_model_congestion_failure("gemini-deeper-analysis", "HTTP 504 stalled #2")

    st_prov = tc.get("/api/provider/status").get_json()
    assert st_prov["openai_compat"]["model_outage_threshold"] == 2
    assert st_prov["openai_compat"]["model_outage_cooldown_s"] == 600.0
    assert len(st_prov["model_outages"]) == 1
    assert st_prov["model_outages"][0]["model"] == "gemini-deeper-analysis"
    assert st_prov["model_outages"][0]["state"] == "cooldown"

    st_batch = tc.get("/api/batch/status").get_json()
    assert len(st_batch["proxy_model_outages"]) == 1
    assert st_batch["proxy_model_outages"][0]["model"] == "gemini-deeper-analysis"

    r_reset = tc.post("/api/provider/proxy-models/reset-outage", json={"model": "gemini-deeper-analysis"})
    assert r_reset.status_code == 200
    reset_data = r_reset.get_json()
    assert reset_data["ok"] is True
    assert reset_data["cleared"] == ["gemini-deeper-analysis"]
    assert reset_data["model_outages"] == []
    assert live_cli.get_model_outages_status() == []
    reset_cached_client()

    # 4. Hợp đồng Web UI
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    state_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "styles" / "layout.css").read_text(encoding="utf-8")

    assert 'id="proxy-model-outages"' in html
    assert "PROXY_MODEL_OUTAGES" in state_js
    assert "renderProxyModelOutages" in prov_js
    assert "proxy-modal-outage-banner" in prov_js
    assert "inp-proxy-outage-threshold" in prov_js
    assert "inp-proxy-outage-cooldown-min" in prov_js
    assert "/api/provider/proxy-models/reset-outage" in prov_js
    assert "renderProxyModelOutages" in batch_js and "proxy_model_outages" in batch_js
    assert "renderProxyModelOutages" in sidebar_js and "proxy_model_outages" in sidebar_js
    assert ".proxy-outage-pill" in css and ".proxy-modal-outage-banner" in css


def test_bug_118_new_vietnamese_refusal_patterns_and_bard_error_1211_circuit_breaker(
    tmp_path: Path,
):
    """BUG-118 (Phần 1 — Mẫu câu từ chối mới & lỗi backend BardErrorInfo [13 1211]):
    - `_is_canned_refusal` phải nhận diện các mẫu mới gặp ngày 02/12/2026 (`S84666`, `S84830`, `S84679`):
      "Tôi là một mô hình ngôn ngữ nên điều đó nằm ngoài mục đích mà tôi được tạo ra."
      và "Tôi là một công nghệ trí tuệ nhân tạo dựa trên văn bản, nên điều đó nằm ngoài khả năng của tôi."
    - `_is_proxy_backend_generate_error` nhận diện `BardErrorInfo code [13 1211]` / `Couldn't generate content`
      ở HTTP 500 (không nhận nhầm HTTP 400 hay 429 `1155`).
    - 2 lỗi HTTP 500 `BardErrorInfo [13 1211]` liên tiếp trên `gemini-deeper-analysis` khi bật
      `model_outage_threshold=2` phải mở mạch ngắt nghẽn 600s và trượt ngay sang `gemini-everyday-help` (`high`)
      kể cả khi `fallback_on_transient_errors=False`."""
    from tomtat.llm.openai_compat import (
        _is_canned_refusal,
        _is_proxy_backend_generate_error,
    )

    assert _is_canned_refusal(
        "Tôi là một mô hình ngôn ngữ nên điều đó nằm ngoài mục đích mà tôi được tạo ra."
    )
    assert _is_canned_refusal(
        "Tôi là một công nghệ trí tuệ nhân tạo dựa trên văn bản, nên điều đó nằm ngoài khả năng của tôi."
    )
    assert not _is_canned_refusal('{"abstract": "Nội dung bình thường.", "note": "OK"}')

    err_1211 = (
        "after 1 attempts: Google Gemini Web returned an error "
        "(BardErrorInfo code [13 1211]: Couldn't generate content. Try again. (1211))."
    )
    assert _is_proxy_backend_generate_error(500, err_1211) is True
    assert _is_proxy_backend_generate_error(400, err_1211) is False
    assert _is_proxy_backend_generate_error(429, "BardErrorInfo code [13 1155]: Too many requests") is False

    eps3 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps3[0],
        base_urls=eps3,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=3,
        max_retries=2,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"abstract": "medium"},
            "gemini-everyday-help": {"abstract": "high"},
        },
    )
    client = OpenAICompatClient(cfg)
    calls: list[tuple[str, str | None]] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        calls.append((payload["model"], payload.get("reasoning_effort")))
        if payload["model"] == "gemini-deeper-analysis":
            return _FakeResp(500, {"error": {"message": err_1211}})
        return _FakeResp(
            200,
            {
                "model": payload["model"],
                "requested_model": payload["model"],
                "choices": [{
                    "message": {
                        "content": json.dumps({"abstract": "Biên soạn sau 1211.", "note": "OK"}, ensure_ascii=False),
                        "reasoning_content": "Đang phân tích kỹ...",
                    }
                }],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res.model == "gemini-everyday-help"
    assert calls == [
        ("gemini-deeper-analysis", "medium"),
        ("gemini-deeper-analysis", "medium"),
        ("gemini-everyday-help", "high"),
    ]
    outages = client.get_model_outages_status()
    assert len(outages) == 1
    assert outages[0]["model"] == "gemini-deeper-analysis"
    assert outages[0]["state"] == "cooldown"


def test_bug_118_cross_file_zero_think_refusal_storm_opens_outage_and_probe_reopens(
    tmp_path: Path,
):
    """BUG-118 (Phần 2 — Bão từ chối tức thì 0-Thinking chéo nhiều file khác nhau):
    - 1 file cá biệt (`S84596`) thất bại vì 0-Thinking refusal (kể cả chạy lặp lại cùng file đó) KHÔNG mở mạch ngắt.
    - Từ chối có Thinking thật (`reasoning_content != ""`) KHÔNG tính vào bão từ chối 0-Thinking.
    - Khi 2 file khác nhau liên tiếp (`S84596`, `S84624`) cùng cạn vòng thử lại với 0-Thinking refusal trên
      `gemini-deeper-analysis` -> mở mạch ngắt nghẽn 600s và chuyển ngay file thứ 2 sang `gemini-everyday-help` (`high`).
    - File thứ 3 (`S84645`) trong thời gian hạ nhiệt đi thẳng sang `gemini-everyday-help` (`high`).
    - Hết hạ nhiệt, lượt thăm dò đơn lẻ (`is_probe=True`) gặp 0-Thinking refusal -> lập tức tái mở hạ nhiệt
      600s sau đúng 1 lượt và chuyển bài sang `gemini-everyday-help` (`high`)."""
    eps3 = [f"http://127.0.0.1:{p}/openai/v1" for p in (4981, 4982, 4983)]
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=eps3[0],
        base_urls=eps3,
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=3,
        max_retries=1,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "medium"},
        reasoning_effort_by_model={
            "gemini-deeper-analysis": {"abstract": "medium"},
            "gemini-everyday-help": {"abstract": "high"},
        },
    )
    client = OpenAICompatClient(cfg)

    def _refusal_resp(model_name: str, *, with_thinking: bool = False):
        msg = {
            "content": "Tôi là một mô hình ngôn ngữ nên điều đó nằm ngoài mục đích mà tôi được tạo ra.",
        }
        if with_thinking:
            msg["reasoning_content"] = "Đã cân nhắc kỹ nhưng nội dung vượt chính sách..."
        return _FakeResp(
            200,
            {
                "model": model_name,
                "requested_model": model_name,
                "choices": [{"message": msg}],
            },
        )

    def _ok_resp(model_name: str, text: str = "Tóm tắt chuẩn."):
        return _FakeResp(
            200,
            {
                "model": model_name,
                "requested_model": model_name,
                "choices": [{
                    "message": {
                        "content": json.dumps({"abstract": text, "note": "OK"}, ensure_ascii=False),
                        "reasoning_content": "Đang suy luận đầy đủ...",
                    }
                }],
            },
        )

    log_a = tmp_path / "work" / "S84596" / "logs"
    log_b = tmp_path / "work" / "S84624" / "logs"
    log_c = tmp_path / "work" / "S84645" / "logs"
    log_t = tmp_path / "work" / "S84666" / "logs"

    # 1. File S84596 bị 0-Thinking refusal lặp lại 2 lần trên CÙNG stem -> chưa đủ 2 file khác nhau -> KHÔNG mở mạch ngắt
    calls_1: list[str] = []

    def fake_refusal_only(url, *, headers, payload, timeout_s, cancel_ev):
        calls_1.append(payload["model"])
        return _refusal_resp(payload["model"], with_thinking=False)

    client._http_post = fake_refusal_only  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        client.generate_json("abstract", "Sys", "Prompt A", ABSTRACT_SCHEMA, log_dir=log_a)
    with pytest.raises(LLMError):
        client.generate_json("abstract", "Sys", "Prompt A retry", ABSTRACT_SCHEMA, log_dir=log_a)
    assert client.get_model_outages_status() == []
    assert all(m == "gemini-deeper-analysis" for m in calls_1)

    # 2. File S84666 bị refusal NHƯNG có Thinking thật -> KHÔNG tính vào bão 0-Thinking -> vẫn KHÔNG mở mạch ngắt
    def fake_refusal_with_thinking(url, *, headers, payload, timeout_s, cancel_ev):
        return _refusal_resp(payload["model"], with_thinking=True)

    client._http_post = fake_refusal_with_thinking  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        client.generate_json("abstract", "Sys", "Prompt T", ABSTRACT_SCHEMA, log_dir=log_t)
    assert client.get_model_outages_status() == []

    # 3. File thứ 2 khác stem (S84624) cạn retry với 0-Thinking refusal -> mở mạch ngắt 600s & trượt ngay sang everyday-help (high)
    calls_3: list[tuple[str, str | None]] = []

    def fake_storm_trip(url, *, headers, payload, timeout_s, cancel_ev):
        calls_3.append((payload["model"], payload.get("reasoning_effort")))
        if payload["model"] == "gemini-deeper-analysis":
            return _refusal_resp(payload["model"], with_thinking=False)
        return _ok_resp(payload["model"], "Fallback từ bão refusal OK.")

    client._http_post = fake_storm_trip  # type: ignore[method-assign]
    res_b = client.generate_json("abstract", "Sys", "Prompt B", ABSTRACT_SCHEMA, log_dir=log_b)
    assert res_b.model == "gemini-everyday-help"
    assert calls_3 == [
        ("gemini-deeper-analysis", "medium"),
        ("gemini-deeper-analysis", "medium"),
        ("gemini-everyday-help", "high"),
    ]
    outages = client.get_model_outages_status()
    assert len(outages) == 1
    assert outages[0]["model"] == "gemini-deeper-analysis"
    assert outages[0]["state"] == "cooldown"

    # 4. File thứ 3 (S84645) trong lúc hạ nhiệt -> đi thẳng everyday-help (0 lần gọi deeper-analysis)
    calls_4: list[tuple[str, str | None]] = []

    def fake_during_cd(url, *, headers, payload, timeout_s, cancel_ev):
        calls_4.append((payload["model"], payload.get("reasoning_effort")))
        return _ok_resp(payload["model"], "Đi thẳng everyday-help.")

    client._http_post = fake_during_cd  # type: ignore[method-assign]
    res_c = client.generate_json("abstract", "Sys", "Prompt C", ABSTRACT_SCHEMA, log_dir=log_c)
    assert res_c.model == "gemini-everyday-help"
    assert calls_4 == [("gemini-everyday-help", "high")]

    # 5. Giả lập hết hạ nhiệt -> lượt thăm dò (is_probe=True) gặp 0-Thinking refusal ở ngay lần 1 -> tái mở hạ nhiệt & chuyển everyday-help
    with client._pool_lock:
        client._model_outage_until["gemini-deeper-analysis"] = time.monotonic() - 1.0
    calls_5: list[tuple[str, str | None]] = []

    def fake_probe_refusal(url, *, headers, payload, timeout_s, cancel_ev):
        calls_5.append((payload["model"], payload.get("reasoning_effort")))
        if payload["model"] == "gemini-deeper-analysis":
            return _refusal_resp(payload["model"], with_thinking=False)
        return _ok_resp(payload["model"], "Fallback sau probe refusal.")

    client._http_post = fake_probe_refusal  # type: ignore[method-assign]
    res_probe = client.generate_json("abstract", "Sys", "Prompt Probe", ABSTRACT_SCHEMA, log_dir=log_c)
    assert res_probe.model == "gemini-everyday-help"
    assert calls_5 == [
        ("gemini-deeper-analysis", "medium"),
        ("gemini-everyday-help", "high"),
    ]
    outages_after = client.get_model_outages_status()
    assert len(outages_after) == 1 and outages_after[0]["state"] == "cooldown"
    assert outages_after[0]["remaining_s"] > 500.0


def test_bug_119_hard_exclusion_prevents_poisoned_endpoint_woodchipper_even_when_healthy_busy(
    tmp_path: Path,
):
    """BUG-119 (Phần 1 — Loại cứng tài khoản lỗi khi thử lại & nhận diện canned error reply tiếng Anh):
    - `_is_proxy_backend_generate_error` nhận diện HTTP 500 `gemini replied with a canned error message` /
      `I seem to be encountering an error` (không nhận nhầm HTTP 400 / 429); `_is_canned_refusal` cũng
      nhận diện mẫu câu lỗi cố định tiếng Anh nếu trả về ở HTTP 200.
    - Tái hiện chính xác kịch bản "máy xay file" (TK #4 trả từ chối 0-Thinking trong 1ms trong khi TK #1/#2
      khỏe đang bận xử lý bài mất 150ms): nhờ loại cứng `cur_ep_url` vào `excluded_by_model[cur_model]`
      khi thử lại, bài rơi vào TK #4 TUYỆT ĐỐI không quay lại TK #4 lần 2 mà chờ TK #1/#2 rảnh và
      thành công 100% (0 file lỗi)."""
    from tomtat.llm.openai_compat import (
        _is_canned_refusal,
        _is_proxy_backend_generate_error,
    )

    assert _is_proxy_backend_generate_error(
        500,
        "after 1 attempts: gemini replied with a canned error message: I seem to be encountering an error.",
    ) is True
    assert _is_proxy_backend_generate_error(400, "gemini replied with a canned error message") is False
    assert _is_proxy_backend_generate_error(429, "I seem to be encountering an error") is False
    assert _is_canned_refusal("I seem to be encountering an error. Can I try something else for you?") is True

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    ep4 = "http://127.0.0.1:4984/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2, ep4],
        model="gemini-everyday-help",
        fallback_models=[],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=3,
        max_retries=2,
        backoff_base_s=0.01,
        backoff_max_s=0.05,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "high"},
    )
    client = OpenAICompatClient(cfg)

    calls_lock = threading.Lock()
    calls_by_stem: dict[str, list[str]] = {}
    healthy_busy_barrier = threading.Barrier(2, timeout=3.0)

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_key = url.rsplit("/chat/completions", 1)[0]
        prompt_txt = payload["messages"][-1]["content"]
        stem_tag = prompt_txt.split("|", 1)[0]
        with calls_lock:
            calls_by_stem.setdefault(stem_tag, []).append(ep_key)
        if ep_key == ep4:
            # TK #4 lỗi ngay sau 1ms: xen kẽ HTTP 200 0-Thinking refusal và HTTP 500 canned error
            if stem_tag == "M5046":
                return _FakeResp(
                    500,
                    {
                        "error": {
                            "message": "after 1 attempts: gemini replied with a canned error message: I seem to be encountering an error."
                        }
                    },
                )
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": "gemini-everyday-help",
                    "choices": [
                        {
                            "message": {
                                "content": "Tôi chỉ là một mô hình ngôn ngữ nên tôi không thể giúp bạn việc đó.",
                                "reasoning_content": "",
                            }
                        }
                    ],
                },
            )
        # TK #1 & TK #2 đang bận xử lý lâu hơn nhiều so với TK #4
        try:
            healthy_busy_barrier.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass
        time.sleep(0.12)
        return _FakeResp(
            200,
            {
                "model": "gemini-everyday-help",
                "requested_model": "gemini-everyday-help",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"abstract": f"OK {stem_tag} on {ep_key}", "note": "OK"}),
                            "reasoning_content": "Đang phân tích văn bản...",
                        }
                    }
                ],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    results: dict[str, object] = {}
    errors: list[tuple[str, Exception]] = []

    def _run(stem_tag: str):
        try:
            log_d = tmp_path / "work" / stem_tag / "logs"
            results[stem_tag] = client.generate_json(
                "abstract", "Sys", f"{stem_tag}|Prompt", ABSTRACT_SCHEMA, log_dir=log_d
            )
        except Exception as exc:  # noqa: BLE001
            errors.append((stem_tag, exc))

    threads = [threading.Thread(target=_run, args=(s,)) for s in ("M5051", "M5047", "M5046")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8.0)

    assert not errors, f"Không được để file nào lỗi do TK#4: {errors}"
    assert set(results.keys()) == {"M5051", "M5047", "M5046"}
    # Mọi bài lỡ rơi vào TK #4 chỉ chạm TK #4 tối đa ĐÚNG 1 LẦN rồi chuyển chắc chắn sang TK #1 hoặc TK #2!
    for s, eps_used in calls_by_stem.items():
        assert eps_used.count(ep4) <= 1, f"{s} bị quay lại TK #4 nhiều lần: {eps_used}"
        assert eps_used[-1] in (ep1, ep2)


def test_bug_119_per_endpoint_refusal_cooldown_isolation_escalation_probe_failover_and_recovery(
    tmp_path: Path,
):
    """BUG-119 (Phần 2 — Tự tạm nghỉ leo thang 10p -> 20p -> 30p theo từng tài khoản, thăm dò không làm hỏng bài & hồi phục):
    - TK #4 gặp 0-Thinking refusal trên 2 file khác nhau (`M5051`, `M5047`) -> chỉ TK #4 tự vào trạng thái
      `refusal_cooldown_state='cooldown'` 600s (10 phút), KHÔNG mở mạch ngắt toàn pool; cả 2 file đều
      failover sang TK #1/#2 thành công (0 lỗi).
    - Trong thời gian tạm nghỉ, các file tiếp theo (kể cả khi nhiều worker chạy đồng thời vượt số TK khỏe)
      TUYỆT ĐỐI không đẩy vào TK #4.
    - Hết hạ nhiệt: thả đúng 1 lượt thăm dò (`endpoint_refusal_probe=True`); nếu TK #4 vẫn lỗi (ngay cả khi
      `max_retries=0`), bài của người dùng tự failover sạch sang TK khỏe (0 file lỗi) và TK #4 leo thang
      hạ nhiệt `600s -> 1200s -> 1800s` (trần 30 phút).
    - Khi TK #4 phục hồi ở lượt thăm dò kế tiếp -> xóa sạch cooldown và trở lại pool ngay lập tức.
    - Guard chống bỏ đói: không bao giờ tự tạm nghỉ nếu chỉ còn 1 tài khoản duy nhất mở."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    ep4 = "http://127.0.0.1:4984/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2, ep4],
        model="gemini-everyday-help",
        fallback_models=[],
        use_response_format=False,
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        model_outage_threshold=2,
        model_outage_cooldown_s=600.0,
        max_workers=3,
        max_retries=1,
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        reasoning_effort={"abstract": "high"},
    )
    client = OpenAICompatClient(cfg)
    ep4_healthy = False
    ep4_calls = 0
    seen_eps: list[str] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal ep4_calls
        ep_key = url.rsplit("/chat/completions", 1)[0]
        seen_eps.append(ep_key)
        if ep_key == ep4:
            ep4_calls += 1
            if not ep4_healthy:
                return _FakeResp(
                    200,
                    {
                        "model": "gemini-everyday-help",
                        "requested_model": "gemini-everyday-help",
                        "choices": [
                            {
                                "message": {
                                    "content": "Tôi không được lập trình để hỗ trợ yêu cầu này.",
                                    "reasoning_content": "",
                                }
                            }
                        ],
                    },
                )
        return _FakeResp(
            200,
            {
                "model": "gemini-everyday-help",
                "requested_model": "gemini-everyday-help",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"abstract": f"OK from {ep_key}", "note": "OK"}),
                            "reasoning_content": "Đang suy luận đầy đủ...",
                        }
                    }
                ],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]

    # Ép RR đi tới ep4 cho 2 file khác nhau M5051 và M5047
    client._rr_cursor = 2
    r1 = client.generate_json("abstract", "Sys", "P1", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5051" / "logs")
    assert r1.data["abstract"].startswith("OK from")
    snap_after_1 = client.get_endpoints_status()
    assert snap_after_1[2]["refusal_cooldown_state"] == ""  # mới 1 file -> chưa vào cooldown

    client._rr_cursor = 2
    r2 = client.generate_json("abstract", "Sys", "P2", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5047" / "logs")
    assert r2.data["abstract"].startswith("OK from")
    snap_after_2 = client.get_endpoints_status()
    assert snap_after_2[2]["refusal_cooldown_state"] == "cooldown"
    assert 550.0 < snap_after_2[2]["refusal_cooldown_remaining_s"] <= 600.5
    assert snap_after_2[2]["refusal_cooldown_models"] == ["gemini-everyday-help"]
    assert snap_after_2[2]["refusal_cooldown_until_epoch"] > time.time()
    assert snap_after_2[0]["refusal_cooldown_state"] == ""
    assert snap_after_2[1]["refusal_cooldown_state"] == ""
    assert client.get_model_outages_status() == []  # KHÔNG mở outage toàn pool!

    # Trong thời gian hạ nhiệt: chạy tiếp 6 lượt (kể cả ép rr_cursor=2) -> 0 lượt nào chạm TK #4!
    ep4_calls_before = ep4_calls
    for idx in range(6):
        client._rr_cursor = 2
        rx = client.generate_json(
            "abstract", "Sys", f"P_{idx}", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / f"M50{idx}" / "logs"
        )
        assert ep4 not in rx.data["abstract"]
    assert ep4_calls == ep4_calls_before

    # Giảm max_retries=0 để chứng minh lượt thăm dò thất bại VẪN tự failover sạch không làm hỏng bài của user!
    client.cfg["openai_compat"]["max_retries"] = 0

    # Hết 10p -> thăm dò #1 thất bại -> leo thang 20p (1200s) & failover thành công!
    with client._pool_lock:
        client._endpoints[2].refusal_cooldown_until_by_model["gemini-everyday-help"] = time.monotonic() - 1.0
    client._rr_cursor = 2
    r_p1 = client.generate_json("abstract", "Sys", "Probe1", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5091" / "logs")
    assert ep4 not in r_p1.data["abstract"]
    assert ep4_calls == ep4_calls_before + 1
    snap_p1 = client.get_endpoints_status()[2]
    assert snap_p1["refusal_cooldown_state"] == "cooldown"
    assert 1150.0 < snap_p1["refusal_cooldown_remaining_s"] <= 1200.5

    # Hết 20p -> thăm dò #2 thất bại -> leo thang trần 30p (1800s) & failover thành công!
    with client._pool_lock:
        client._endpoints[2].refusal_cooldown_until_by_model["gemini-everyday-help"] = time.monotonic() - 1.0
    client._rr_cursor = 2
    r_p2 = client.generate_json("abstract", "Sys", "Probe2", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5092" / "logs")
    assert ep4 not in r_p2.data["abstract"]
    snap_p2 = client.get_endpoints_status()[2]
    assert 1750.0 < snap_p2["refusal_cooldown_remaining_s"] <= 1800.5

    # Hết 30p -> thăm dò #3 vẫn thất bại -> giữ nguyên trần 1800s!
    with client._pool_lock:
        client._endpoints[2].refusal_cooldown_until_by_model["gemini-everyday-help"] = time.monotonic() - 1.0
    client._rr_cursor = 2
    r_p3 = client.generate_json("abstract", "Sys", "Probe3", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5093" / "logs")
    assert ep4 not in r_p3.data["abstract"]
    snap_p3 = client.get_endpoints_status()[2]
    assert 1750.0 < snap_p3["refusal_cooldown_remaining_s"] <= 1800.5

    # TK #4 hồi phục -> lượt thăm dò thành công -> xóa sạch cooldown và trở lại pool ngay!
    ep4_healthy = True
    with client._pool_lock:
        client._endpoints[2].refusal_cooldown_until_by_model["gemini-everyday-help"] = time.monotonic() - 1.0
    client._rr_cursor = 2
    r_rec = client.generate_json("abstract", "Sys", "Recover", ABSTRACT_SCHEMA, log_dir=tmp_path / "work" / "M5094" / "logs")
    assert ep4 in r_rec.data["abstract"]
    snap_rec = client.get_endpoints_status()[2]
    assert snap_rec["refusal_cooldown_state"] == ""
    assert snap_rec["refusal_cooldown_remaining_s"] == 0.0
    assert snap_rec["refusal_cooldown_models"] == []

    # Guard chống tự bỏ đói khi chỉ có 1 tài khoản mở
    cfg_single = _make_proxy_cfg(
        tmp_path, base_url=ep4, base_urls=[ep4], model="gemini-everyday-help", max_retries=0
    )
    c_single = OpenAICompatClient(cfg_single)
    cd_act, _, _ = c_single._record_endpoint_zero_think_refusal(
        c_single._endpoints[0], "gemini-everyday-help", "refusal", stem="A"
    )
    cd_act2, _, _ = c_single._record_endpoint_zero_think_refusal(
        c_single._endpoints[0], "gemini-everyday-help", "refusal", stem="B"
    )
    assert cd_act is False and cd_act2 is False


def test_bug_119_api_reset_endpoint_refusal_cooldown_ui_and_go_proxy_deadlock_contract(
    tmp_path: Path,
):
    """BUG-119 (Phần 3 — Hợp đồng API gỡ tạm nghỉ từng TK, Web UI & bản vá deadlock AB-BA của Go Proxy):
    - `GET /api/provider/status` & `GET /api/batch/status` phơi bày đủ trường `refusal_cooldown_*`.
    - `POST /api/provider/proxy-models/reset-outage` hỗ trợ `{base_url}` để gỡ tạm nghỉ từ chối cho đúng
      tài khoản đó (giữ nguyên tương thích ngược `{model}` và `{all: true}` của BUG-117).
    - Web UI (`provider.js`, `modals/logs.js`) hiển thị badge tạm nghỉ từ chối + nút `🔄 Thử lại ngay`.
    - Go Proxy (`gemini_service.go`, `gemini_session_expiry_test.go`) bảo toàn khóa chống AB-BA deadlock
      giữa `verifySessionAfterMissingReasoning` và `UpdateCookies` (`sessionCheckInFlight`, `sessionGeneration`)."""
    import shutil
    from tomtat.services.client_service import make_client, reset_cached_client
    from tomtat.web import create_app

    ws = tmp_path / "ws_bug119"
    (ws / "input").mkdir(parents=True)
    (ws / "output").mkdir(parents=True)
    (ws / "work").mkdir(parents=True)
    shutil.copytree(PROJECT_ROOT / "prompts", ws / "prompts")
    shutil.copy2(PROJECT_ROOT / "config.yaml", ws / "config.yaml")
    cfg_ws = load_config(root=ws)
    app = create_app(cfg_ws)
    app.config["TESTING"] = True
    tc = app.test_client()

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep4 = "http://127.0.0.1:4984/openai/v1"
    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": ep1,
                "base_urls": [ep1, ep4],
                "model": "gemini-everyday-help",
                "model_outage_threshold": 2,
                "model_outage_cooldown_s": 600,
            },
        },
    )
    assert r_save.status_code == 200

    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)
    live_cli._record_endpoint_zero_think_refusal(
        live_cli._endpoints[1], "gemini-everyday-help", "Từ chối 0-Thinking #1", stem="M5051"
    )
    act, _, _ = live_cli._record_endpoint_zero_think_refusal(
        live_cli._endpoints[1], "gemini-everyday-help", "Từ chối 0-Thinking #2", stem="M5047"
    )
    assert act is True

    st_prov = tc.get("/api/provider/status").get_json()
    ep4_st = st_prov["live_endpoints"][1]
    assert ep4_st["refusal_cooldown_state"] == "cooldown"
    assert ep4_st["refusal_cooldown_remaining_s"] > 500.0
    assert ep4_st["refusal_cooldown_models"] == ["gemini-everyday-help"]

    st_batch = tc.get("/api/batch/status").get_json()
    assert st_batch["proxy_endpoints"][1]["refusal_cooldown_state"] == "cooldown"

    r_reset = tc.post("/api/provider/proxy-models/reset-outage", json={"base_url": ep4})
    assert r_reset.status_code == 200
    rd = r_reset.get_json()
    assert rd["ok"] is True
    assert rd["cleared_endpoints"] == [ep4]
    assert rd["live_endpoints"][1]["refusal_cooldown_state"] == ""
    assert rd["live_endpoints"][1]["refusal_cooldown_remaining_s"] == 0.0
    reset_cached_client()

    # Hợp đồng Web UI
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    logs_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals" / "logs.js").read_text(encoding="utf-8")
    assert "refusal_cooldown_state" in prov_js
    assert "refusal_cooldown_until_epoch" in prov_js
    assert "data-modal-reset-refusal" in prov_js
    assert "_handleResetEndpointRefusalCooldown" in prov_js
    assert "endpoint_refusal_failover" in logs_js

    # Hợp đồng bản vá deadlock AB-BA trong Go Proxy cục bộ
    go_srv = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_service.go"
    go_test = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_session_expiry_test.go"
    if go_srv.exists():
        gtxt = go_srv.read_text(encoding="utf-8")
        assert "sessionCheckInFlight" in gtxt
        assert "sessionGeneration" in gtxt
        assert "Lock ordering" in gtxt
    if go_test.exists():
        ttxt = go_test.read_text(encoding="utf-8")
        assert "TestVerifySessionAfterMissingReasoningAndUpdateCookiesNoDeadlock" in ttxt


def test_bug_121_go_proxy_neon_anti_hang_tool_flag_candidate37_reasoning_1061_fallback_and_cleanup_contract():
    """BUG-121: Sửa triệt để lỗi treo `gemini-deeper-analysis` (4 Neon, ModelNumber=3) & 4 Carbon (8)
    trong Go Proxy `tools/gemini-web-proxy/src`:
    1. Gửi `inner[49]=40` (`geminiAntiHangToolMode`) cho ModelNumber 3 và 8 khi đã đăng nhập (có cookie),
       không đụng các model khác (Hydrogen/Auto) hay tool Video/Music/Canvas.
    2. Tự phát hiện `BardErrorInfo 1061` (Google Workspace for Education / `.edu`) qua
       `IsToolFlagUnsupportedError`, đặt `toolFlag40Rejected=true`, thử lại ngay không gửi `inner[49]=40`
       kể cả khi `GEMINI_MAX_RETRIES=1`, và reset cờ khi `UpdateCookies`.
    3. Trích `ReasoningText` từ `candidates[0][37][0]` (`extractThoughtText` + `normalizeThoughtText`) khi
       `payload[2]["7"][5][0]` vắng mặt (không lặp rich-text mirror ở `[37][1]`), đồng thời coi stream kết
       thúc chỉ có `lastThoughtText` mà không có answer là `errEmptyGenerateResponse` (HTTP 502).
    4. Xóa hội thoại tạm bằng RPC `GzXR5e` (`deleteConversation`) khi `defaultTemporary && usedAntiHangToolFlag
       && metadata == nil && strings.HasPrefix(ConversationID, "c_")` để không làm rác lịch sử chat."""
    providers_dir = (
        PROJECT_ROOT / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers"
    )
    srv_txt = (providers_dir / "gemini_service.go").read_text(encoding="utf-8")
    stream_txt = (providers_dir / "gemini_stream.go").read_text(encoding="utf-8")
    cookies_txt = (providers_dir / "gemini_cookies.go").read_text(encoding="utf-8")
    gen_test_txt = (providers_dir / "gemini_generation_test.go").read_text(encoding="utf-8")
    reason_test_txt = (providers_dir / "gemini_reasoning_test.go").read_text(encoding="utf-8")

    # 1. Anti-hang tool flag 40 cho ModelNumber 3 (4 Neon) và 8 (4 Carbon)
    assert "geminiAntiHangToolMode = 40" in srv_txt
    assert "func antiHangToolFlagForModel(modelNumber int)" in srv_txt
    assert "case 3, 8:" in srv_txt
    assert "inner[49] = toolFlag" in srv_txt

    # 2. Tự động phục hồi BardErrorInfo 1061 cho tài khoản .edu / Workspace & reset khi đổi cookie
    assert "toolFlag40Rejected" in srv_txt
    assert "IsToolFlagUnsupportedError" in srv_txt
    assert "be.hasCode(1061)" in srv_txt
    assert "c.toolFlag40Rejected = false" in cookies_txt

    # 3. Trích Thinking từ candidates[0][37][0] không lặp rich-text [37][1] & nhận diện empty stream
    assert "normalizeThoughtText" in stream_txt
    assert "collectStrings(outer[0], 1)" in stream_txt
    assert "normalizeThoughtText(lastThoughtText)" in srv_txt
    assert "lastThoughtText != \"\"" in srv_txt

    # 4. Dọn hội thoại tạm bằng GzXR5e khi inner[49]=40 vô hiệu hóa inner[45]=1
    assert 'geminiDeleteConversationRPC = "GzXR5e"' in srv_txt
    assert "func (c *Client) deleteConversation(" in srv_txt
    assert 'strings.HasPrefix(result.ConversationID, "c_")' in srv_txt

    # 5. Đủ 4 unit test Go tương ứng
    assert "TestGenerateContentSetsAntiHangToolFlag40OnlyForNeonAndCarbonSignedIn" in gen_test_txt
    assert "TestGenerateContentDisablesToolFlag40AndRetriesOn1061WorkspaceError" in gen_test_txt
    assert "TestGenerateContentDeletesTemporaryConversationWhenToolFlag40Used" in gen_test_txt
    assert "TestParseResponseExtractsCandidate37ThoughtWhenStatusLabelsAbsent" in reason_test_txt


def test_bug_123_extract_helper_prefers_idle_edu_uses_pro_when_busy_and_keeps_abstract_100_percent_on_pro(
    tmp_path: Path,
):
    """BUG-123 / BUG-141: Phân vai tài khoản Proxy (`endpoint_policies`):
    - Policy `custom` với `prefer_for_allowed_steps=True` + `disabled_models` (TK Edu): bỏ qua
      `gemini-deeper-analysis` (0 lượt gọi lỗi 1061/504), ưu tiên gánh `label_extract`/`judge` bằng
      `gemini-everyday-help` mức `high` khi đang rảnh; khi Edu đang bận, TK Pro lập tức chạy
      `label_extract` (0s chờ); `abstract` TUYỆT ĐỐI giữ 100% trên TK Pro (`gemini-deeper-analysis`, `medium`).
    - `model_override="gemini-deeper-analysis"` bỏ qua TK Edu và chạy trên TK Pro.
    - Policy `custom` chỉ chặn `disabled_models` (không giới hạn bước): giữ Pro ưu tiên khi rảnh, và khi
      mọi Pro bận thì Edu phụ chạy cả `abstract` bằng `everyday-help` (`high`).
    - BUG-141: `build_policy_for_role` từ chối `extract_helper` / `fallback_all`; đọc YAML cũ (`strict=False`)
      vẫn hạ cấp an toàn không crash."""
    import threading
    from tomtat.config import Config
    from tomtat.llm.openai_compat import (
        OpenAICompatClient,
        build_policy_for_role,
        normalize_endpoint_policy,
    )

    with pytest.raises(ValueError):
        build_policy_for_role("extract_helper", primary_model="gemini-deeper-analysis")
    with pytest.raises(ValueError):
        build_policy_for_role("fallback_all", primary_model="gemini-deeper-analysis")
    legacy_norm = normalize_endpoint_policy(
        {
            "role": "extract_helper",
            "label": "TK Edu",
            "allowed_steps": ["label_extract", "judge"],
            "disabled_models": ["gemini-deeper-analysis"],
            "prefer_for_allowed_steps": True,
        },
        primary_model="gemini-deeper-analysis",
        strict=False,
    )
    assert legacy_norm is not None and legacy_norm["role"] == "custom"
    assert normalize_endpoint_policy({"role": "fallback_all"}, strict=False) is None

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    def _make_cfg(edu_policy: dict) -> Config:
        c = Config(
            {
                "paths": {"input": "input", "output": "output", "work": "work", "prompts": "prompts"},
                "llm": {"provider": "openai_compat"},
                "openai_compat": {
                    "base_url": pro1,
                    "base_urls": [pro1, pro2, edu5],
                    "model": "gemini-deeper-analysis",
                    "fallback_models": ["gemini-everyday-help"],
                    "strict_model": True,
                    "require_reasoning": True,
                    "fallback_on_transient_errors": False,
                    "min_interval_s": 0.0,
                    "jitter_s": [0.0, 0.0],
                    "backoff_base_s": 0.01,
                    "backoff_max_s": 0.02,
                    "max_retries": 1,
                    "max_workers": 3,
                    "reasoning_effort_by_model": {
                        "gemini-deeper-analysis": "medium",
                        "gemini-everyday-help": "high",
                    },
                    "endpoint_policies": {edu5: edu_policy},
                },
            }
        )
        c.root = tmp_path
        (tmp_path / "work").mkdir(exist_ok=True)
        return c

    cli = OpenAICompatClient(
        _make_cfg(
            {
                "role": "custom",
                "label": "TK Edu",
                "allowed_steps": ["label", "extract", "label_extract", "judge"],
                "disabled_models": ["gemini-deeper-analysis"],
                "prefer_for_allowed_steps": True,
            }
        )
    )
    calls: list[tuple[str, str, str]] = []
    call_lock = threading.Lock()
    edu_busy_entered = threading.Event()
    edu_busy_release = threading.Event()
    hold_edu_once = {"flag": False}
    fail_edu_once = {"flag": False}

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        with call_lock:
            calls.append((ep_u, m, eff))
            should_hold = ep_u == edu5 and hold_edu_once["flag"]
            if should_hold:
                hold_edu_once["flag"] = False
            should_fail = ep_u == edu5 and fail_edu_once["flag"]
            if should_fail:
                fail_edu_once["flag"] = False
        if should_hold:
            edu_busy_entered.set()
            edu_busy_release.wait(timeout=3.0)
        if should_fail:
            return _FakeResp(502, {"error": {"message": "empty upstream"}})
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{
                    "message": {
                        "content": '{"abstract": "OK", "note": "ok"}',
                        "reasoning_content": "Real thinking trace",
                    }
                }],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]

    # 1. Cả 3 rảnh -> label_extract ưu tiên giao TK Edu (gemini-everyday-help, high)
    r1 = cli.generate_json("label_extract", "Sys", "Doc1", ABSTRACT_SCHEMA)
    assert r1.model == "gemini-everyday-help"
    assert calls[-1] == (edu5, "gemini-everyday-help", "high")

    # 2. Khi TK Edu đang bận (in_flight=1), label_extract song song lập tức chạy trên Pro (0s chờ)
    hold_edu_once["flag"] = True
    t_res: dict[str, str] = {}

    def _run_bg_le():
        res = cli.generate_json("label_extract", "Sys", "Doc2-edu", ABSTRACT_SCHEMA)
        t_res["model"] = res.model

    th = threading.Thread(target=_run_bg_le)
    th.start()
    assert edu_busy_entered.wait(timeout=2.0)
    r_pro_le = cli.generate_json("label_extract", "Sys", "Doc3-pro", ABSTRACT_SCHEMA)
    assert r_pro_le.model == "gemini-deeper-analysis"
    assert calls[-1][0] in (pro1, pro2)
    assert calls[-1][1:] == ("gemini-deeper-analysis", "medium")
    edu_busy_release.set()
    th.join(timeout=3.0)
    assert t_res["model"] == "gemini-everyday-help"

    # 3. Bước abstract: dù TK Edu rảnh, 100% phải chạy trên TK Pro (gemini-deeper-analysis)
    calls_before_abs = len(calls)
    for idx in range(4):
        ra = cli.generate_json("abstract", "Sys", f"Abs{idx}", ABSTRACT_SCHEMA)
        assert ra.model == "gemini-deeper-analysis"
    abs_calls = calls[calls_before_abs:]
    assert all(ep in (pro1, pro2) and m == "gemini-deeper-analysis" for ep, m, _ in abs_calls)
    assert not any(ep == edu5 for ep, _, _ in abs_calls)

    # 4. Khi TK Edu lỗi tạm trên label_extract, lượt retry tự chuyển sang TK Pro
    fail_edu_once["flag"] = True
    calls_before_retry = len(calls)
    rr = cli.generate_json("label_extract", "Sys", "Doc-retry", ABSTRACT_SCHEMA)
    assert rr.model == "gemini-deeper-analysis"
    retry_pair = calls[calls_before_retry:]
    assert retry_pair[0][0] == edu5
    assert retry_pair[1][0] in (pro1, pro2)

    # 5. model_override khóa cứng gemini-deeper-analysis -> bỏ qua Edu
    ro = cli.generate_json(
        "label_extract", "Sys", "Doc-override", ABSTRACT_SCHEMA, model_override="gemini-deeper-analysis"
    )
    assert ro.model == "gemini-deeper-analysis"
    assert calls[-1][0] in (pro1, pro2)

    # Tuyệt đối không có bất kỳ lượt gemini-deeper-analysis nào gửi tới Edu
    assert not any(ep == edu5 and m == "gemini-deeper-analysis" for ep, m, _ in calls)

    # 6. Chế độ custom chỉ chặn model chính (không khóa bước): khi cả 2 Pro đang bận (in_flight=1), Edu phụ chạy cả abstract bằng everyday-help (high)
    cli_fb = OpenAICompatClient(
        _make_cfg({"role": "custom", "disabled_models": ["gemini-deeper-analysis"]})
    )
    fb_calls: list[tuple[str, str, str]] = []
    pro_entered = threading.Barrier(3, timeout=3.0)
    pro_release = threading.Event()

    def fake_post_fb(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        with call_lock:
            fb_calls.append((ep_u, m, eff))
        if ep_u in (pro1, pro2):
            pro_entered.wait()
            pro_release.wait(timeout=3.0)
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": '{"abstract": "OK", "note": "ok"}', "reasoning_content": "Think"}}],
            },
        )

    cli_fb._http_post = fake_post_fb  # type: ignore[method-assign]
    t1 = threading.Thread(target=lambda: cli_fb.generate_json("abstract", "Sys", "A1", ABSTRACT_SCHEMA))
    t2 = threading.Thread(target=lambda: cli_fb.generate_json("abstract", "Sys", "A2", ABSTRACT_SCHEMA))
    t1.start()
    t2.start()
    pro_entered.wait()
    r_fb_abs = cli_fb.generate_json("abstract", "Sys", "A3-edu", ABSTRACT_SCHEMA)
    pro_release.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert r_fb_abs.model == "gemini-everyday-help"
    assert (edu5, "gemini-everyday-help", "high") in fb_calls


def test_bug_123_no_eligible_endpoint_fails_fast_and_tool40_rejected_never_poisons_pool_outage(
    tmp_path: Path,
):
    """BUG-123:
    1. Khi khóa hết TK Pro và chỉ còn 1 TK Edu (`extract_helper`, `unlocked_count == 1`):
       - `label_extract` vẫn chạy sạch trên `gemini-everyday-help` (policy `disabled_models` giữ hiệu lực cả khi chỉ còn 1 TK mở).
       - `abstract` báo lỗi `LLMError` ngay lập tức (không treo deadlock, không vi phạm âm thầm `allowed_steps`).
    2. Khi 1 TK Edu CHƯA gán vai trò gửi header `X-Gemini-Tool40-Rejected: 1` và gặp HTTP 504 / từ chối 0-Thinking:
       - Ghi nhận `ep.tool40_rejected = True` trong `get_endpoints_status()`.
       - TUYỆT ĐỐI không kích hoạt mạch ngắt nghẽn toàn pool (`model_outage`) làm ảnh hưởng TK Pro khỏe.
       - Tự loại cứng TK đó khỏi lượt gọi và chuyển sang TK Pro thành công trên `gemini-deeper-analysis`."""
    from tomtat.config import Config
    from tomtat.llm.base import LLMError
    from tomtat.llm.openai_compat import OpenAICompatClient

    pro1 = "http://127.0.0.1:4981/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    (tmp_path / "work").mkdir(exist_ok=True)

    # Part A: Khóa Pro, chỉ còn Edu (extract_helper)
    cfg_a = Config(
        {
            "paths": {"input": "input", "output": "output", "work": "work", "prompts": "prompts"},
            "llm": {"provider": "openai_compat"},
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, edu5],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "min_interval_s": 0.0,
                "jitter_s": [0.0, 0.0],
                "backoff_base_s": 0.0,
                "backoff_max_s": 0.0,
                "max_retries": 0,
                "endpoint_policies": {
                    edu5: {
                        "role": "custom",
                        "allowed_steps": ["label", "extract", "label_extract", "judge"],
                        "disabled_models": ["gemini-deeper-analysis"],
                        "prefer_for_allowed_steps": True,
                    }
                },
            },
        }
    )
    cfg_a.root = tmp_path
    cli_a = OpenAICompatClient(cfg_a)
    cli_a.lock_account(pro1, note="Pro chạm limit")
    seen_a: list[tuple[str, str]] = []

    def fake_post_a(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        seen_a.append((ep_u, m))
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": '{"abstract": "OK", "note": "ok"}', "reasoning_content": "T"}}],
            },
        )

    cli_a._http_post = fake_post_a  # type: ignore[method-assign]
    r_le = cli_a.generate_json("label_extract", "Sys", "Doc", ABSTRACT_SCHEMA)
    assert r_le.model == "gemini-everyday-help"
    assert seen_a == [(edu5, "gemini-everyday-help")]
    assert cli_a.has_any_healthy_endpoint(model="gemini-deeper-analysis") is False
    assert cli_a.has_any_healthy_endpoint(model="gemini-everyday-help", step="abstract") is False
    assert cli_a.has_any_healthy_endpoint(model="gemini-everyday-help", step="label_extract") is True

    with pytest.raises(LLMError) as exc_info:
        cli_a.generate_json("abstract", "Sys", "Doc", ABSTRACT_SCHEMA)
    err_msg = str(exc_info.value)
    assert "abstract" in err_msg
    assert "khóa tạm" in err_msg
    assert len(seen_a) == 1, "Không được gọi Edu cho bước abstract"

    # Part B: Cô lập lỗi X-Gemini-Tool40-Rejected: 1 không làm mở model_outage toàn pool
    work_b = tmp_path / "work_b"
    work_b.mkdir(exist_ok=True)
    cfg_b = Config(
        {
            "paths": {"input": "input", "output": "output", "work": "work_b", "prompts": "prompts"},
            "llm": {"provider": "openai_compat"},
            "openai_compat": {
                "base_url": edu5,
                "base_urls": [edu5, pro1],  # Đặt Edu đứng đầu để chắc chắn bị gọi trước
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "fallback_on_transient_errors": False,
                "model_outage_threshold": 2,
                "model_outage_cooldown_s": 600.0,
                "min_interval_s": 0.0,
                "jitter_s": [0.0, 0.0],
                "backoff_base_s": 0.0,
                "backoff_max_s": 0.0,
                "max_retries": 1,
            },
        }
    )
    cfg_b.root = tmp_path
    cli_b = OpenAICompatClient(cfg_b)
    edu_hits = {"n": 0}

    def fake_post_b(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        if ep_u == edu5:
            edu_hits["n"] += 1
            if edu_hits["n"] <= 2:
                return _FakeResp(
                    504,
                    {"error": {"message": "gemini stream stalled waiting for thinking"}},
                    headers={"X-Gemini-Tool40-Rejected": "1"},
                )
            return _FakeResp(
                200,
                {
                    "model": m,
                    "requested_model": m,
                    "choices": [{"message": {"content": "Tôi là một mô hình ngôn ngữ nên điều đó nằm ngoài mục đích mà tôi được tạo ra.", "reasoning_content": ""}}],
                },
                headers={"X-Gemini-Tool40-Rejected": "1"},
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": '{"abstract": "OK Pro", "note": "ok"}', "reasoning_content": "Deep think"}}],
            },
        )

    cli_b._http_post = fake_post_b  # type: ignore[method-assign]
    for i in range(3):
        cli_b._rr_cursor = 0  # Ép mỗi lần bắt đầu từ Edu để kiểm chứng 3 lỗi liên tiếp (504, 504, 0-Thinking refusal)
        res = cli_b.generate_json("abstract", "Sys", f"File-{i}", ABSTRACT_SCHEMA)
        assert res.model == "gemini-deeper-analysis"
        assert res.data["abstract"] == "OK Pro"

    assert cli_b.get_model_outages_status() == [], "Lỗi từ TK .edu (tool40_rejected) không được mở model_outage toàn pool"
    ep_status = cli_b.get_endpoints_status()
    assert ep_status[0]["tool40_rejected"] is True
    assert ep_status[1]["tool40_rejected"] is False


def test_bug_123_policy_api_hot_sync_yaml_reset_ui_and_go_cookie_rotation_contract(
    tmp_path: Path, monkeypatch
):
    """BUG-123: Hợp đồng API nóng `POST /api/provider/proxy-accounts/policy` (hoạt động cả khi batch đang chạy),
    xóa sạch khóa YAML khi đặt lại `full`, bảo toàn `endpoint_policies` khi lưu config chung,
    Web UI (`provider.js`, `layout.css`) và bản vá xoay cookie Go Proxy (`gemini_cookies.go`, `openai_controller.go`)."""
    import yaml
    from tomtat.config import load_config
    from tomtat.llm.openai_compat import OpenAICompatClient
    from tomtat.services.client_service import make_client, reset_cached_client
    from tomtat.web import create_app

    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for d in ("input", "output", "work"):
        (tmp_path / d).mkdir(exist_ok=True)

    pro1 = "http://127.0.0.1:4981/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    app = create_app(load_config(root=tmp_path))
    app.config["TESTING"] = True
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, edu5],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "max_workers": 2,
            },
        },
    )
    assert r_save.status_code == 200

    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)

    # Giả lập batch đang chạy -> /api/provider/config trả 409 nhưng /policy VẪN đổi nóng 200!
    monkeypatch.setattr("tomtat.services.provider_service._is_batch_busy", lambda _m: True)
    r_busy = tc.post("/api/provider/config", json={"provider": "openai_compat", "model": "gemini-auto"})
    assert r_busy.status_code == 409

    r_pol = tc.post(
        "/api/provider/proxy-accounts/policy",
        json={"base_url": edu5, "role": "judge_only", "label": "TK Edu"},
    )
    assert r_pol.status_code == 200
    pd = r_pol.get_json()
    assert pd["ok"] is True
    assert pd["policy"]["role"] == "judge_only"
    assert pd["policy"]["disabled_models"] == ["gemini-deeper-analysis"]
    assert pd["policy"]["allowed_steps"] == ["judge"]
    assert "abstract" not in pd["policy"]["allowed_steps"]
    assert pd["policy"]["prefer_for_allowed_steps"] is True
    assert pd["policy"]["exclusive_for_allowed_steps"] is True
    assert live_cli._endpoints[1].policy_role == "judge_only"
    assert live_cli._endpoints[1].policy_label == "TK Edu"

    # Hiện đầy đủ trong /api/provider/status và /api/batch/status (BUG-141: chỉ còn 2 preset full & judge_only)
    st_p = tc.get("/api/provider/status").get_json()
    assert st_p["live_endpoints"][1]["policy_role"] == "judge_only"
    assert st_p["live_endpoints"][1]["policy_short_badge"] == "🎯 TK Edu"
    assert st_p["provider_info"]["helper_endpoint_count"] == 1
    assert st_p["provider_info"]["has_judge_only_endpoint"] is True
    assert st_p["provider_info"]["allow_pro_judge_backfill"] is False
    assert len(st_p["policy_presets"]) == 2
    assert [p["role"] for p in st_p["policy_presets"]] == ["full", "judge_only"]

    st_b = tc.get("/api/batch/status").get_json()
    assert st_b["proxy_endpoints"][1]["policy_role"] == "judge_only"

    # Lưu config chung (không gửi endpoint_policies) PHẢI giữ nguyên policy đã cấu hình
    monkeypatch.setattr("tomtat.services.provider_service._is_batch_busy", lambda _m: False)
    r_save2 = tc.post(
        "/api/provider/config",
        json={"provider": "openai_compat", "openai_compat": {"min_interval_s": 10.0}},
    )
    assert r_save2.status_code == 200
    raw_yaml = yaml.safe_load((tmp_path / "config.local.yaml").read_text(encoding="utf-8"))
    assert edu5 in (raw_yaml.get("openai_compat") or {}).get("endpoint_policies", {})

    # Đặt vai trò không hợp lệ (gồm cả 2 vai trò đã bỏ extract_helper/fallback_all) hoặc URL lạ -> 400
    assert tc.post("/api/provider/proxy-accounts/policy", json={"base_url": edu5, "role": "invalid"}).status_code == 400
    assert tc.post("/api/provider/proxy-accounts/policy", json={"base_url": edu5, "role": "extract_helper"}).status_code == 400
    assert tc.post("/api/provider/proxy-accounts/policy", json={"base_url": edu5, "role": "fallback_all"}).status_code == 400
    assert tc.post("/api/provider/proxy-accounts/policy", json={"base_url": "http://127.0.0.1:4999/openai/v1", "role": "judge_only"}).status_code == 400

    # Đặt lại về "full" PHẢI xóa sạch khóa cũ khỏi config.local.yaml (không bị _deep_merge giữ zombie)
    r_reset = tc.post("/api/provider/proxy-accounts/policy", json={"base_url": edu5, "role": "full"})
    assert r_reset.status_code == 200
    assert r_reset.get_json()["endpoint_policies"] == {}
    raw_yaml_after = yaml.safe_load((tmp_path / "config.local.yaml").read_text(encoding="utf-8"))
    assert "endpoint_policies" not in (raw_yaml_after.get("openai_compat") or {})
    reset_cached_client()

    # Hợp đồng Web UI
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    layout_css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "styles" / "layout.css").read_text(encoding="utf-8")
    assert "/api/provider/proxy-accounts/policy" in prov_js
    assert "sel-proxy-lock-role" in prov_js
    assert "btn-proxy-policy-save" in prov_js
    assert "data-modal-role-url" in prov_js
    assert "proxy-lock-edu-hint" in prov_js
    assert "extract_helper" not in prov_js
    assert "fallback_all" not in prov_js
    assert ".proxy-role-badge" in layout_css
    assert ".proxy-policy-section" in layout_css
    assert ".is-role-fallback_all" not in layout_css

    # Hợp đồng Go Proxy (giữ toolFlag40Rejected khi xoay 1PSIDTS cùng tài khoản + phát header X-Gemini-Tool40-Rejected)
    go_root = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "src" / "internal" / "modules"
    cookies_txt = (go_root / "providers" / "gemini_cookies.go").read_text(encoding="utf-8")
    cookies_test_txt = (go_root / "providers" / "gemini_cookies_test.go").read_text(encoding="utf-8")
    srv_txt = (go_root / "providers" / "gemini_service.go").read_text(encoding="utf-8")
    ctrl_txt = (go_root / "openai" / "openai_controller.go").read_text(encoding="utf-8")
    assert "currentPSID := c.cookies.Secure1PSID" in cookies_txt
    assert "if psid != currentPSID" in cookies_txt
    assert "func (c *Client) ToolFlag40Rejected() bool" in srv_txt
    assert '"X-Gemini-Tool40-Rejected"' in ctrl_txt
    assert "TestUpdateCookiesPreservesToolFlag40RejectedOnSamePSIDAndResetsOnAccountChange" in cookies_test_txt


def test_bug_124_downgrade_two_strike_saves_transient_fluke_and_recovers_on_success(tmp_path: Path):
    """BUG-124 (1/3): Hạ cấp thoáng qua 1 lượt đơn lẻ (vd TK#2 lúc 13:39:51 dù còn 49% quota):
    - Lần 1/2: vẫn từ chối kết quả hạ cấp (`strict_model=true`), chuyển bài sang TK Pro khỏe trên model chính,
      đặt hạ nhiệt ngắn 30s trên TK vừa hạ cấp nhưng CHƯA cách ly (`disabled=False`).
    - Lượt gọi kế tiếp thành công trên TK đó -> xóa sạch streak về 0 (lần hạ cấp thoáng qua sau vẫn chỉ là 1/2)."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        backoff_base_s=0.0,
        backoff_max_s=10.0,
        max_retries=0,
        max_workers=2,
    )
    cli = OpenAICompatClient(cfg)
    ep1_mode = {"downgrade": True}
    calls: list[tuple[str, str]] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        calls.append((ep_u, m))
        if ep_u == ep1 and m == "gemini-deeper-analysis" and ep1_mode["downgrade"]:
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": m,
                    "choices": [{"message": {"content": '{"abstract": "Hạ cấp", "note": "x"}', "reasoning_content": "T"}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": '{"abstract": "OK 4 Neon", "note": "ok"}', "reasoning_content": "Deep"}}],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "work" / "M6863_T" / "logs"

    # File 1: EP1 hạ cấp lần 1/2 -> bài chuyển sạch sang EP2 (gemini-deeper-analysis), EP1 KHÔNG bị cách ly
    cli._rr_cursor = 0
    r1 = cli.generate_json("abstract", "Sys", "M6863", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)
    assert r1.model == "gemini-deeper-analysis"
    assert calls == [(ep1, "gemini-deeper-analysis"), (ep2, "gemini-deeper-analysis")]
    st1 = cli.get_endpoints_status()
    assert st1[0]["disabled"] is False
    assert st1[0]["downgrade_cooldown_state"] == ""
    assert cli._endpoints[0].downgrade_streak_by_model.get("gemini-deeper-analysis") == 1
    assert cli._endpoints[0].next_dispatch_ts > time.monotonic() + 20.0
    logs = sorted(log_dir.glob("*.json"))
    assert json.loads(logs[0].read_text(encoding="utf-8"))["action"] == "endpoint_downgrade_retry"

    # Hết 30s hạ nhiệt ngắn -> EP1 gọi lại thành công trên gemini-deeper-analysis -> xóa sạch streak về 0
    cli._endpoints[0].next_dispatch_ts = 0.0
    ep1_mode["downgrade"] = False
    cli._rr_cursor = 0
    r2 = cli.generate_json("abstract", "Sys", "M6864", ABSTRACT_SCHEMA)
    assert r2.model == "gemini-deeper-analysis"
    assert calls[-1] == (ep1, "gemini-deeper-analysis")
    assert cli._endpoints[0].downgrade_streak_by_model.get("gemini-deeper-analysis", 0) == 0

    # Nếu EP1 sau đó lại gặp 1 lần hạ cấp thoáng qua khác -> vẫn chỉ là strike 1/2 (không cách ly oan)
    ep1_mode["downgrade"] = True
    cli._rr_cursor = 0
    r3 = cli.generate_json("abstract", "Sys", "M6865", ABSTRACT_SCHEMA)
    assert r3.model == "gemini-deeper-analysis"
    assert cli.get_endpoints_status()[0]["disabled"] is False
    assert cli._endpoints[0].downgrade_streak_by_model.get("gemini-deeper-analysis") == 1


def test_bug_124_downgrade_two_strikes_cooldown_escalation_half_open_probe_recovery_and_breather(
    tmp_path: Path,
):
    """BUG-124 (2/3):
    1. 2 lần hạ cấp liên tiếp trên cùng tài khoản -> vào tạm nghỉ hạ cấp có hẹn giờ (`downgrade_cooldown_state='cooldown'`),
       trong lúc hạ nhiệt vẫn chạy dự phòng song song (`gemini-everyday-help` mức `high`) khi TK Pro khác bận (BUG-104).
    2. Hết thời gian hạ nhiệt -> tự thả đúng 1 lượt thăm dò hồi phục về `gemini-deeper-analysis`:
       - Vẫn hạ cấp -> leo thang 2× thời gian nghỉ và failover bài sạch sang TK Pro khỏe (không làm lỗi bài).
       - Hết đợt nghỉ tiếp theo thăm dò thành công -> tự gỡ sạch cách ly `downgrade` về chạy `4 Neon`.
    3. Khoảng thở sau khi hoàn tất lượt gọi thật (`_release_endpoint` với `min_interval_s > 0`)."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        fallback_models=["gemini-everyday-help"],
        strict_model=True,
        require_reasoning=True,
        fallback_on_transient_errors=False,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        max_retries=0,
        max_workers=2,
        reasoning_effort_by_model={
            "gemini-deeper-analysis": "medium",
            "gemini-everyday-help": "high",
        },
    )
    cli = OpenAICompatClient(cfg)
    cli._downgrade_base_cooldown_s = 0.08  # 80ms cơ sở -> 160ms leo thang
    ep1_downgrades = {"active": True}
    calls: list[tuple[str, str, str | None]] = []
    ep2_hold = threading.Event()
    ep2_entered = threading.Event()
    hold_ep2_once = {"flag": False}

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = payload.get("reasoning_effort")
        calls.append((ep_u, m, eff))
        if ep_u == ep2 and hold_ep2_once["flag"]:
            hold_ep2_once["flag"] = False
            ep2_entered.set()
            ep2_hold.wait(timeout=3.0)
        if ep_u == ep1 and m == "gemini-deeper-analysis" and ep1_downgrades["active"]:
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": m,
                    "choices": [{"message": {"content": '{"abstract": "Hạ cấp", "note": "x"}', "reasoning_content": "T"}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": '{"abstract": "OK", "note": "ok"}', "reasoning_content": "Think"}}],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]

    # Strike 1 trên EP1 -> chưa cách ly, failover sang EP2
    cli._rr_cursor = 0
    assert cli.generate_json("abstract", "Sys", "F1", ABSTRACT_SCHEMA).model == "gemini-deeper-analysis"
    assert cli.get_endpoints_status()[0]["disabled"] is False

    # Strike 2 liên tiếp trên EP1 -> vào tạm nghỉ hạ cấp (cooldown ~0.08s), failover sang EP2
    cli._rr_cursor = 0
    assert cli.generate_json("abstract", "Sys", "F2", ABSTRACT_SCHEMA).model == "gemini-deeper-analysis"
    st_cd = cli.get_endpoints_status()[0]
    assert st_cd["disabled"] is True
    assert st_cd["disabled_kind"] == "downgrade"
    assert st_cd["fully_disabled"] is False
    assert st_cd["downgrade_cooldown_state"] == "cooldown"
    assert st_cd["downgrade_cooldown_models"] == ["gemini-deeper-analysis"]

    # Trong lúc EP1 đang hạ nhiệt & EP2 đang bận -> EP1 vẫn phụ chạy song song bằng everyday-help (high)
    hold_ep2_once["flag"] = True
    t_bg = threading.Thread(target=lambda: cli.generate_json("abstract", "Sys", "F3-pro", ABSTRACT_SCHEMA))
    t_bg.start()
    assert ep2_entered.wait(timeout=2.0)
    r_fb_par = cli.generate_json("abstract", "Sys", "F4-fb", ABSTRACT_SCHEMA)
    ep2_hold.set()
    t_bg.join(timeout=3.0)
    assert r_fb_par.model == "gemini-everyday-help"
    assert (ep1, "gemini-everyday-help", "high") in calls

    # Chờ hết 80ms -> tự thăm dò hồi phục trên EP1; vẫn hạ cấp -> leo thang lên 160ms & failover sạch sang EP2
    time.sleep(0.11)
    assert cli.get_endpoints_status()[0]["downgrade_cooldown_state"] == "ready_to_probe"
    cli._rr_cursor = 0
    calls_before_probe1 = len(calls)
    r_p1 = cli.generate_json("abstract", "Sys", "F5-probe1", ABSTRACT_SCHEMA)
    assert r_p1.model == "gemini-deeper-analysis"
    assert calls[calls_before_probe1:] == [
        (ep1, "gemini-deeper-analysis", "medium"),
        (ep2, "gemini-deeper-analysis", "medium"),
    ]
    assert cli._endpoints[0].downgrade_cooldown_count_by_model.get("gemini-deeper-analysis") == 2
    assert cli.get_endpoints_status()[0]["downgrade_cooldown_state"] == "cooldown"

    # Chờ hết 160ms leo thang -> EP1 đã hồi quota, thăm dò thành công -> tự gỡ sạch cách ly downgrade!
    time.sleep(0.20)
    ep1_downgrades["active"] = False
    cli._rr_cursor = 0
    calls_before_probe2 = len(calls)
    r_p2 = cli.generate_json("abstract", "Sys", "F6-recover", ABSTRACT_SCHEMA)
    assert r_p2.model == "gemini-deeper-analysis"
    assert calls[calls_before_probe2:] == [(ep1, "gemini-deeper-analysis", "medium")]
    st_rec = cli.get_endpoints_status()[0]
    assert st_rec["disabled"] is False
    assert st_rec["disabled_kind"] == ""
    assert st_rec["disabled_models"] == []
    assert st_rec["downgrade_cooldown_state"] == ""

    # Kiểm tra khoảng thở sau khi hoàn tất lượt gọi thật (`min_interval_s > 0`)
    cli.min_interval_s = 0.15
    ep_test = cli._endpoints[0]
    ep_test.in_flight = 1
    ep_test.next_dispatch_ts = 0.0
    t_rel = time.monotonic()
    cli._release_endpoint(ep_test, completed_request=True)
    assert ep_test.next_dispatch_ts >= t_rel + 0.04
    # Hủy trước khi gọi thật (`completed_request=False`) không cộng thêm breather
    ep_test.in_flight = 1
    ep_test.next_dispatch_ts = 0.0
    cli._release_endpoint(ep_test, completed_request=False)
    assert ep_test.next_dispatch_ts == 0.0


def test_bug_124_api_reset_downgrade_quarantine_and_ui_contract(tmp_path: Path, monkeypatch):
    """BUG-124 (3/3):
    - `/api/provider/status` & `/api/batch/status` trả đủ 5 trường `downgrade_cooldown_*`.
    - `GET /api/provider/status?check_proxy=1` VẪN giữ bất biến BUG-091 (không tự gỡ `downgrade`).
    - `POST /api/provider/proxy-models/reset-outage {base_url}` gỡ ngay cách ly `downgrade` của riêng TK đó.
    - Hợp đồng Web UI `provider.js` và `modals/logs.js`."""
    from tomtat.config import load_config
    from tomtat.services.client_service import make_client, reset_cached_client
    from tomtat.web import create_app

    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for d in ("input", "output", "work"):
        (tmp_path / d).mkdir(exist_ok=True)

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"

    app = create_app(load_config(root=tmp_path))
    app.config["TESTING"] = True
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": ep1,
                "base_urls": [ep1, ep2],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "strict_model": True,
                "max_workers": 2,
            },
        },
    )
    assert r_save.status_code == 200

    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)

    act, _, cd_s = live_cli._record_endpoint_downgrade(
        live_cli._endpoints[1],
        "gemini-deeper-analysis",
        "Hạ cấp sang gemini-everyday-help",
        force_cooldown=True,
    )
    assert act is True and cd_s >= 800.0

    # /api/provider/status và /api/batch/status phản ánh đủ downgrade_cooldown_*
    st_p = tc.get("/api/provider/status").get_json()
    ep2_st = st_p["live_endpoints"][1]
    assert ep2_st["disabled"] is True
    assert ep2_st["disabled_kind"] == "downgrade"
    assert ep2_st["downgrade_cooldown_state"] == "cooldown"
    assert ep2_st["downgrade_cooldown_remaining_s"] > 800.0
    assert ep2_st["downgrade_cooldown_models"] == ["gemini-deeper-analysis"]

    st_b = tc.get("/api/batch/status").get_json()
    assert st_b["proxy_endpoints"][1]["downgrade_cooldown_state"] == "cooldown"

    # GET ?check_proxy=1 vẫn KHÔNG tự gỡ downgrade (bảo toàn BUG-091)
    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _c, timeout_s=5.0: {
            "ok": True,
            "all_ok": True,
            "reachable": True,
            "base_url": ep1,
            "base_urls": [ep1, ep2],
            "configured_model": "gemini-deeper-analysis",
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis", "gemini-everyday-help"],
            "latency_ms": 12,
            "error": "",
            "healthy_endpoints": 2,
            "total_endpoints": 2,
            "endpoints": [
                {"base_url": ep1, "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 10, "error": ""},
                {"base_url": ep2, "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 12, "error": ""},
            ],
        },
    )
    st_probe = tc.get("/api/provider/status?check_proxy=1").get_json()
    assert st_probe["live_endpoints"][1]["disabled_kind"] == "downgrade"

    # Bấm nút Thử lại model chính (POST /api/provider/proxy-models/reset-outage {base_url}) -> gỡ sạch ngay!
    r_reset = tc.post("/api/provider/proxy-models/reset-outage", json={"base_url": ep2})
    assert r_reset.status_code == 200
    rd = r_reset.get_json()
    assert rd["ok"] is True
    assert rd["cleared_endpoints"] == [ep2]
    assert rd["live_endpoints"][1]["disabled"] is False
    assert rd["live_endpoints"][1]["disabled_kind"] == ""
    assert rd["live_endpoints"][1]["downgrade_cooldown_state"] == ""
    reset_cached_client()

    # Hợp đồng Frontend UI
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    logs_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals" / "logs.js").read_text(encoding="utf-8")
    assert "_formatDowngradeCooldownRemSec" in prov_js
    assert "_hasEndpointDowngradeCooldown" in prov_js
    assert "btn-proxy-lock-reset-cooldown" in prov_js
    assert "data-modal-reset-downgrade" in prov_js
    assert "endpoint_downgrade_retry" in logs_js
    assert "endpoint_downgrade_cooldown" in logs_js
    assert "endpoint_downgrade_probe_failover" in logs_js


def test_bug_125_judge_only_exclusive_routing_waits_for_edu_and_never_spills_to_pro(
    tmp_path: Path,
):
    """BUG-125: Vai trò `judge_only` (`exclusive_for_allowed_steps=True`) cho tài khoản Edu:
    1. `label_extract` / `abstract` chạy 100% trên cụm Pro (`gemini-deeper-analysis`), tuyệt đối không đụng Edu.
    2. `judge` chạy độc quyền trên Edu bằng `gemini-everyday-help` mức `high`.
    3. Khi Edu đang bận chấm bài #1 trong khi cả 2 Pro đều rảnh, bài #2 vào `judge` PHẢI chờ Edu xong
       rồi chấm trên Edu (tuyệt đối không tràn sang đốt quota Pro), trong khi `abstract` vẫn chạy song song trên Pro.
    4. Khi Edu bị khóa tạm hoặc cách ly (`session_expired`), `judge` fail-fast với thông báo rõ ràng
       (0 request tới Pro) để batch tự bỏ qua G-Eval an toàn, còn `abstract` vẫn chạy bình thường trên Pro.
    5. Khi gỡ Edu khỏi `base_urls`, bước `judge` tự hoạt động lại bình thường trên Pro (không bị khóa zombie)."""
    import threading
    from tomtat.config import Config
    from tomtat.llm.base import LLMError
    from tomtat.llm.openai_compat import OpenAICompatClient
    from tomtat.prompts import JUDGE_SCHEMA

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = Config(
        {
            "paths": {"input": "input", "output": "output", "work": "work", "prompts": "prompts"},
            "llm": {"provider": "openai_compat"},
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, pro2, edu5],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "model_by_step": {
                    "judge": "gemini-everyday-help",
                    "distill_rules": "gemini-deeper-analysis",
                },
                "strict_model": True,
                "require_reasoning": True,
                "fallback_on_transient_errors": False,
                "min_interval_s": 0.0,
                "jitter_s": [0.0, 0.0],
                "backoff_base_s": 0.01,
                "backoff_max_s": 0.02,
                "max_retries": 0,
                "max_workers": 3,
                "reasoning_effort": {
                    "label_extract": "medium",
                    "abstract": "medium",
                    "judge": "high",
                },
                "reasoning_effort_by_model": {
                    "gemini-deeper-analysis": {"label_extract": "medium", "abstract": "medium"},
                    "gemini-everyday-help": {"judge": "high"},
                },
                "endpoint_policies": {
                    edu5: {"role": "judge_only", "label": "TK Edu"},
                },
            },
        }
    )
    cfg.root = tmp_path
    cli = OpenAICompatClient(cfg)

    calls: list[tuple[str, str, str, str]] = []
    call_lock = threading.Lock()
    edu_hold_entered = threading.Event()
    edu_hold_release = threading.Event()
    hold_edu_once = {"flag": False}
    expire_edu_once = {"flag": False}

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        prompt_txt = str((payload.get("messages") or [{}])[-1].get("content") or "")
        is_judge = "JUDGE:" in prompt_txt
        with call_lock:
            calls.append((ep_u, "judge" if is_judge else "main", m, eff))
            do_hold = ep_u == edu5 and hold_edu_once["flag"]
            if do_hold:
                hold_edu_once["flag"] = False
            do_expire = ep_u == edu5 and expire_edu_once["flag"]
            if do_expire:
                expire_edu_once["flag"] = False
        if do_hold:
            edu_hold_entered.set()
            edu_hold_release.wait(timeout=3.0)
        if do_expire:
            return _FakeResp(503, {"error": {"message": "GEMINI_COOKIES is invalid or expired"}})
        if is_judge:
            content = (
                '{"issues": [], "summary": "Tốt", '
                '"relevance": 4.5, "coherence": 4.5, "consistency": 5.0, "fluency": 4.5}'
            )
        else:
            content = '{"abstract": "OK", "note": "ok"}'
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": content, "reasoning_content": "Deep thinking trace"}}],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]

    # 1. label_extract & abstract chạy 100% trên Pro, tuyệt đối không gọi Edu
    for step_name in ("label_extract", "abstract", "label_extract", "abstract"):
        r_main = cli.generate_json(step_name, "Sys", f"MAIN:{step_name}", ABSTRACT_SCHEMA)
        assert r_main.model == "gemini-deeper-analysis"
    assert all(ep in (pro1, pro2) for ep, _, _, _ in calls)
    assert not any(ep == edu5 for ep, _, _, _ in calls)

    # 2. judge chạy trên Edu với gemini-everyday-help + high
    r_j1 = cli.generate_json("judge", "Sys", "JUDGE:1", JUDGE_SCHEMA)
    assert r_j1.model == "gemini-everyday-help"
    assert calls[-1] == (edu5, "judge", "gemini-everyday-help", "high")

    # 3. Edu đang bận Judge #2, cả 2 Pro rảnh -> Judge #3 PHẢI chờ Edu (không tràn sang Pro),
    #    đồng thời abstract vẫn chạy song song trên Pro ngay lập tức!
    hold_edu_once["flag"] = True
    j2_box: dict[str, object] = {}
    j3_box: dict[str, object] = {}

    def _run_j2():
        j2_box["res"] = cli.generate_json("judge", "Sys", "JUDGE:2", JUDGE_SCHEMA)

    def _run_j3():
        j3_box["res"] = cli.generate_json("judge", "Sys", "JUDGE:3", JUDGE_SCHEMA)

    t_j2 = threading.Thread(target=_run_j2)
    t_j2.start()
    assert edu_hold_entered.wait(timeout=2.0)

    t_j3 = threading.Thread(target=_run_j3)
    t_j3.start()
    # Trong lúc t_j3 đang chờ Edu, abstract chạy ngay trên Pro
    r_abs_par = cli.generate_json("abstract", "Sys", "MAIN:parallel", ABSTRACT_SCHEMA)
    assert r_abs_par.model == "gemini-deeper-analysis"
    assert t_j3.is_alive(), "Judge #3 phải đang chờ Edu rảnh thay vì chạy tràn sang Pro"

    edu_hold_release.set()
    t_j2.join(timeout=3.0)
    t_j3.join(timeout=3.0)
    assert j2_box["res"].model == "gemini-everyday-help"
    assert j3_box["res"].model == "gemini-everyday-help"
    judge_calls = [c for c in calls if c[1] == "judge"]
    assert len(judge_calls) == 3
    assert all(ep == edu5 and m == "gemini-everyday-help" and eff == "high" for ep, _, m, eff in judge_calls)

    # 4. Khóa tạm Edu -> judge fail-fast ngay (0 request sang Pro), abstract vẫn OK trên Pro
    cli.lock_account(edu5, note="Edu nghỉ tạm")
    calls_before_lock = len(calls)
    with pytest.raises(LLMError) as lock_exc:
        cli.generate_json("judge", "Sys", "JUDGE:locked", JUDGE_SCHEMA)
    assert "độc quyền" in str(lock_exc.value)
    assert "khóa tạm" in str(lock_exc.value)
    assert len(calls) == calls_before_lock, "Không được gọi Pro khi tài khoản độc quyền G-Eval đang khóa tạm"
    assert cli.generate_json("abstract", "Sys", "MAIN:after_lock", ABSTRACT_SCHEMA).model == "gemini-deeper-analysis"

    # 5. Mở khóa Edu rồi gặp session_expired -> cách ly Edu, lượt judge kế tiếp fail-fast (0 request sang Pro)
    cli.unlock_account(edu5)
    expire_edu_once["flag"] = True
    with pytest.raises(LLMError):
        cli.generate_json("judge", "Sys", "JUDGE:expire1", JUDGE_SCHEMA)
    calls_after_expire = len(calls)
    with pytest.raises(LLMError) as exp_exc2:
        cli.generate_json("judge", "Sys", "JUDGE:expire2", JUDGE_SCHEMA)
    assert "độc quyền" in str(exp_exc2.value)
    assert len(calls) == calls_after_expire, "Sau khi Edu bị cách ly, judge vẫn không được tràn sang Pro"
    assert cli.generate_json("abstract", "Sys", "MAIN:after_expire", ABSTRACT_SCHEMA).model == "gemini-deeper-analysis"

    # 6. Khi gỡ Edu khỏi base_urls (dù endpoint_policies còn khóa cũ) -> judge chạy lại trên Pro bình thường
    cfg["openai_compat"]["base_urls"] = [pro1, pro2]
    cli.sync_config(cfg)
    r_j_pro = cli.generate_json("judge", "Sys", "JUDGE:pro_after_remove", JUDGE_SCHEMA)
    assert r_j_pro.model == "gemini-everyday-help"
    assert calls[-1][0] in (pro1, pro2)


def test_bug_125_judge_only_api_add_account_slot_preselect_and_ui_contract(
    tmp_path: Path, monkeypatch
):
    """BUG-125: Hợp đồng API `judge_only`, `list_proxy_slots` trả `policy_role`/`policy_label` sẵn có,
    `add_proxy_account` hỗ trợ gắn vai trò ngay lúc tạo slot, và Web UI (`provider.js`, `layout.css`)."""
    import yaml
    from tomtat.config import load_config
    from tomtat.services.client_service import reset_cached_client
    from tomtat.services.proxy_account_service import add_proxy_account, list_proxy_slots
    from tomtat.web import create_app

    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for d in ("input", "output", "work"):
        (tmp_path / d).mkdir(exist_ok=True)
    proxy_dir = tmp_path / "tools" / "gemini-web-proxy"
    proxy_dir.mkdir(parents=True, exist_ok=True)
    (proxy_dir / "proxy.env.example").write_text(
        (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "proxy.env.example").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    pro1 = "http://127.0.0.1:4981/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    # Ghi trước config.local.yaml với model_by_step.judge=gemini-everyday-help và policy pre-set cho :4985
    (tmp_path / "config.local.yaml").write_text(
        yaml.safe_dump(
            {
                "llm": {"provider": "openai_compat"},
                "judge": {"enabled": True, "only_if_checks_ok": True, "rewrite_once_if_below": False},
                "openai_compat": {
                    "base_url": pro1,
                    "base_urls": [pro1],
                    "model": "gemini-deeper-analysis",
                    "fallback_models": [],
                    "model_by_step": {"judge": "gemini-everyday-help"},
                    "max_workers": 1,
                    "endpoint_policies": {
                        edu5: {"role": "judge_only", "label": "TK Edu"},
                    },
                },
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    cfg = load_config(root=tmp_path)
    slots_res = list_proxy_slots(cfg, probe_running=False, check_docker=False)
    slot5 = next(s for s in slots_res["slots"] if s["slot"] == 5)
    assert slot5["policy_role"] == "judge_only"
    assert slot5["policy_label"] == "TK Edu"

    # Thêm TK #5 kèm role="judge_only" qua add_proxy_account (giả lập Docker & probe OK)
    def fake_docker(args, *, timeout_s=30.0):
        if args and args[0] == "info":
            return 0, "27.0.0", ""
        if args and args[0] == "image":
            return 0, "ok", ""
        return 0, "cid", ""

    def fake_port_probe(port, *, timeout_s=1.5):
        return {
            "online": True,
            "reachable": True,
            "status_code": 200,
            "models": ["gemini-everyday-help", "gemini-auto"],
            "models_count": 2,
            "latency_ms": 15,
            "error": "",
        }

    body, code = add_proxy_account(
        cfg,
        {
            "slot": 5,
            "cookies": "__Secure-1PSID=edu_psid_test_123456; __Secure-1PSIDTS=edu_ts_test_123456; SID=edu_sid_123456",
            "role": "judge_only",
            "label": "TK Edu",
            "auto_add_to_config": True,
            "auto_scale_workers": True,
            "probe": False,
        },
        docker_runner=fake_docker,
        port_prober=fake_port_probe,
        sleep_fn=lambda _s: None,
    )
    assert code == 200
    assert body["ok"] is True
    ep5 = next(e for e in body["live_endpoints"] if e["base_url"] == edu5)
    assert ep5["policy_role"] == "judge_only"
    assert ep5["policy_exclusive_for_allowed_steps"] is True
    assert ep5["policy_allowed_steps"] == ["judge"]
    assert ep5["policy_short_badge"] == "🎯 TK Edu"

    # Kiểm tra API /policy với role=judge_only không báo cảnh báo thiếu fallback_models khi đã có model_by_step.judge
    app = create_app(load_config(root=tmp_path))
    app.config["TESTING"] = True
    tc = app.test_client()
    r_pol = tc.post(
        "/api/provider/proxy-accounts/policy",
        json={"base_url": edu5, "role": "judge_only", "label": "TK Edu"},
    )
    assert r_pol.status_code == 200
    pd = r_pol.get_json()
    assert pd["policy"]["role"] == "judge_only"
    assert pd["policy"]["exclusive_for_allowed_steps"] is True
    assert pd["warnings"] == []
    reset_cached_client()

    # Hợp đồng Frontend UI
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    layout_css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "styles" / "layout.css").read_text(encoding="utf-8")
    assert 'value="judge_only"' in prov_js
    assert "sel-proxy-add-role" in prov_js
    assert "inp-proxy-add-label" in prov_js
    assert ".proxy-role-badge.is-role-judge_only" in layout_css


def test_bug_128_judge_always_rejects_missing_reasoning_at_medium_high_and_allows_low(
    tmp_path: Path, monkeypatch
):
    """BUG-128 (1/2): Bước chấm G-Eval (`judge`) LUÔN từ chối phản hồi 0-Thinking khi
    `reasoning_effort` ở mức `medium`/`high` kể cả khi `require_reasoning=False` toàn cục,
    vẫn cho phép `low`/`minimal`, và `step_judge` có lớp phòng thủ chiều sâu không lưu điểm
    hay kích hoạt `rewrite_once_if_below` nếu nhận `LLMResult(missing_reasoning=True)`."""
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import process_file
    from tomtat.pipeline.steps import step_judge
    from tomtat.prompts import JUDGE_SCHEMA, PromptRenderer
    from tomtat.state import FileWorkspace
    from ._helpers import _setup_version_test_env

    ep1 = "http://127.0.0.1:4985/openai/v1"
    judge_ok_json = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Tốt",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        },
        ensure_ascii=False,
    )

    def _run_case(step: str, effort: str, *, with_reasoning: bool):
        cfg = _make_proxy_cfg(
            tmp_path,
            base_url=ep1,
            base_urls=[ep1],
            model="gemini-everyday-help",
            fallback_models=[],
            strict_model=False,
            require_reasoning=False,  # Tắt toàn cục — judge medium/high VẪN phải chặn!
            min_interval_s=0.0,
            jitter_s=[0.0, 0.0],
            backoff_base_s=0.0,
            backoff_max_s=0.0,
            max_retries=0,
            max_workers=1,
        )
        cfg["openai_compat"]["reasoning_effort"] = {step: effort}
        cli = OpenAICompatClient(cfg)

        def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
            body_text = judge_ok_json if step == "judge" else '{"abstract": "OK", "note": "ok"}'
            msg: dict = {"content": body_text}
            if with_reasoning:
                msg["reasoning_content"] = "Phân tích kỹ lưỡng từng tiêu chí."
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": "gemini-everyday-help",
                    "choices": [{"message": msg}],
                },
            )

        cli._http_post = fake_post  # type: ignore[method-assign]
        schema = JUDGE_SCHEMA if step == "judge" else ABSTRACT_SCHEMA
        return cli.generate_json(step, "Sys", "User", schema)

    # judge @ high / medium với 0-Thinking -> BẮT BUỘC từ chối kể cả khi require_reasoning=False
    with pytest.raises(LLMError):
        _run_case("judge", "high", with_reasoning=False)
    with pytest.raises(LLMError):
        _run_case("judge", "medium", with_reasoning=False)

    # judge @ high có reasoning_content -> hợp lệ
    r_ok = _run_case("judge", "high", with_reasoning=True)
    assert r_ok.missing_reasoning is False
    assert r_ok.data["consistency"] == 5

    # judge @ low với 0-Thinking -> vẫn cho phép (tương thích config.yaml mặc định / gemini-auto)
    r_low = _run_case("judge", "low", with_reasoning=False)
    assert r_low.data["coherence"] == 5

    # Bước khác (abstract @ high) khi require_reasoning=False -> giữ hành vi cũ (cho qua, đánh dấu missing_reasoning)
    r_abs = _run_case("abstract", "high", with_reasoning=False)
    assert r_abs.missing_reasoning is True
    assert r_abs.data["abstract"] == "OK"

    # Phòng thủ chiều sâu trong step_judge: dù client trả LLMResult(missing_reasoning=True)
    # cũng KHÔNG được lưu st["judge"] và KHÔNG được chạy rewrite_once_if_below
    cfg_doc, inp = _setup_version_test_env(tmp_path / "doc_case", monkeypatch)
    cfg_doc["judge"]["enabled"] = False
    from tomtat.llm import MockClient

    process_file(inp, cfg_doc, MockClient(cfg_doc), force=True, restart=True)
    cfg_doc["judge"]["enabled"] = True
    cfg_doc["judge"]["rewrite_once_if_below"] = True
    ws = FileWorkspace(cfg_doc.work_dir, inp)
    units_data = ws.load_units()
    st = ws.load_state()
    st["judge"] = None
    ws.save_state(st)

    called_steps: list[str] = []

    class _ZeroThinkingJudgeClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            called_steps.append(step)
            if step == "judge":
                return LLMResult(
                    data={
                        "extract_ok": False,
                        "extract_issue": "fake",
                        "issues": ["fake"],
                        "summary": "0-thinking score",
                        "relevance": 2,
                        "coherence": 2,
                        "consistency": 2,
                        "fluency": 2,
                    },
                    text=judge_ok_json,
                    model="gemini-everyday-help",
                    missing_reasoning=True,
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    renderer = PromptRenderer(cfg_doc.prompts_dir)
    with pytest.raises(LLMError, match="Thinking"):
        step_judge(ws, units_data, _ZeroThinkingJudgeClient(cfg_doc), renderer, cfg_doc, st)

    assert called_steps == ["judge"], "Không được kích hoạt rewrite khi judge mất Thinking"
    assert ws.load_state().get("judge") is None, "Không được lưu điểm G-Eval 0-Thinking vào state"


def test_bug_128_missing_reasoning_fixed_10min_cooldown_single_probe_and_reset_api(
    tmp_path: Path, monkeypatch
):
    """BUG-128 (2/2):
    - Chu kỳ tạm nghỉ mặc định `_EP_MISSING_REASONING_COOLDOWN_S == 600.0` (cố định 10 phút, KHÔNG leo thang).
    - Sau khi TK Edu (`judge_only`) mất Thinking -> vào tạm nghỉ `disabled_kind='missing_reasoning'`,
      `get_step_wait_info('judge')` trả `recoverable=True, kind='missing_reasoning'`, KHÔNG tràn sang Pro.
    - Hết chu kỳ -> thả ĐÚNG 1 lượt thăm dò đơn lẻ (không retry storm 2–3 lần bên trong);
      nếu vẫn 0-Thinking -> ghi log `endpoint_missing_reasoning_probe_failover` và đặt lại ĐÚNG chu kỳ cố định.
    - Thăm dò thành công -> tự gỡ sạch cách ly `missing_reasoning`.
    - `GET /api/provider/status?check_proxy=1` VẪN giữ `missing_reasoning` (`BUG-091`);
      `POST /api/provider/proxy-models/reset-outage {base_url}` gỡ ngay lập tức.
    - Lỗi cứng `session_expired` -> `get_step_wait_info('judge')` trả `recoverable=False`."""
    from tomtat.config import load_config
    from tomtat.llm.openai_compat.pool import _EP_MISSING_REASONING_COOLDOWN_S
    from tomtat.prompts import JUDGE_SCHEMA
    from tomtat.services.client_service import make_client, reset_cached_client
    from tomtat.web import create_app

    assert _EP_MISSING_REASONING_COOLDOWN_S == 600.0

    pro1 = "http://127.0.0.1:4981/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=pro1,
        base_urls=[pro1, edu5],
        model="gemini-deeper-analysis",
        fallback_models=[],
        strict_model=True,
        require_reasoning=False,
        min_interval_s=0.0,
        jitter_s=[0.0, 0.0],
        backoff_base_s=0.0,
        backoff_max_s=0.0,
        max_retries=2,  # Bình thường retry 3 lượt, nhưng probe CHỈ được gọi 1 lượt!
        max_workers=2,
    )
    cfg["openai_compat"]["model_by_step"] = {"judge": "gemini-everyday-help"}
    cfg["openai_compat"]["reasoning_effort"] = {"judge": "high"}
    cfg["openai_compat"]["endpoint_policies"] = {
        edu5: {"role": "judge_only", "label": "TK Edu"},
    }
    cli = OpenAICompatClient(cfg)
    cli._missing_reasoning_base_cooldown_s = 0.09  # Cố định 90ms cho test nhanh

    edu_state = {"with_reasoning": False}
    calls: list[tuple[str, str]] = []
    judge_json = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "OK",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        }
    )

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        calls.append((ep_u, m))
        msg: dict = {"content": judge_json}
        if edu_state["with_reasoning"]:
            msg["reasoning_content"] = "Deep G-Eval reasoning restored."
        return _FakeResp(
            200,
            {"model": m, "requested_model": m, "choices": [{"message": msg}]},
        )

    cli._http_post = fake_post  # type: ignore[method-assign]
    assert cli.get_eligible_endpoint_count("judge") == 1
    assert cli.get_step_wait_info("judge") is None

    # 1. Lần đầu mất Thinking -> retry ban đầu trên Edu rồi vào cooldown cố định, KHÔNG tràn sang Pro
    log_dir1 = tmp_path / "logs1"
    with pytest.raises(LLMError):
        cli.generate_json("judge", "Sys", "Doc1", JUDGE_SCHEMA, log_dir=log_dir1)
    assert all(u == edu5 for u, _ in calls), f"judge không được tràn sang Pro: {calls}"
    assert len(calls) >= 2

    st_cd1 = cli.get_endpoints_status()[1]
    assert st_cd1["disabled"] is True
    assert st_cd1["disabled_kind"] == "missing_reasoning"
    assert st_cd1["missing_reasoning_cooldown_state"] == "cooldown"
    assert st_cd1["missing_reasoning_cooldown_models"] == ["gemini-everyday-help"]
    assert st_cd1["missing_reasoning_cooldown_remaining_s"] > 0.0

    wi1 = cli.get_step_wait_info("judge")
    assert wi1 is not None and wi1["recoverable"] is True and wi1["kind"] == "missing_reasoning"

    # 2. Chờ hết 90ms -> ready_to_probe; probe #1 vẫn 0-Thinking -> CHỈ gọi ĐÚNG 1 lượt (không retry storm)
    #    và chu kỳ nghỉ vẫn CỐ ĐỊNH 90ms (không leo thang 180ms)
    time.sleep(0.12)
    assert cli.get_endpoints_status()[1]["missing_reasoning_cooldown_state"] == "ready_to_probe"
    assert cli.get_step_wait_info("judge") is None

    calls_before_probe1 = len(calls)
    log_dir_p1 = tmp_path / "logs_p1"
    t_before_p1 = time.monotonic()
    with pytest.raises(LLMError):
        cli.generate_json("judge", "Sys", "Doc2-probe1", JUDGE_SCHEMA, log_dir=log_dir_p1)
    assert len(calls) - calls_before_probe1 == 1, "Thăm dò hồi phục chỉ được gửi đúng 1 request đơn lẻ"
    assert calls[-1] == (edu5, "gemini-everyday-help")
    until_p1 = cli._endpoints[1].missing_reasoning_cooldown_until_by_model["gemini-everyday-help"]
    assert (until_p1 - t_before_p1) < 0.16, "Cooldown missing_reasoning phải cố định, không leo thang 2x"
    assert cli._endpoints[1].missing_reasoning_cooldown_count_by_model["gemini-everyday-help"] == 2
    p1_logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_p1.glob("*.json"))]
    assert any(lg.get("action") == "endpoint_missing_reasoning_probe_failover" for lg in p1_logs)

    # 3. Chờ hết 90ms nữa (nếu leo thang 180ms thì chưa ready!) -> đã ready_to_probe & probe #2 thành công -> gỡ sạch cách ly
    time.sleep(0.12)
    assert cli.get_endpoints_status()[1]["missing_reasoning_cooldown_state"] == "ready_to_probe"
    edu_state["with_reasoning"] = True
    calls_before_probe2 = len(calls)
    r_rec = cli.generate_json("judge", "Sys", "Doc3-recover", JUDGE_SCHEMA)
    assert len(calls) - calls_before_probe2 == 1
    assert r_rec.data["consistency"] == 5
    st_rec = cli.get_endpoints_status()[1]
    assert st_rec["disabled"] is False
    assert st_rec["disabled_kind"] == ""
    assert st_rec["missing_reasoning_cooldown_state"] == ""
    assert cli.get_step_wait_info("judge") is None

    # 4. API reset-outage & bất biến BUG-091 (?check_proxy=1 không tự gỡ missing_reasoning)
    web_root = tmp_path / "web_case"
    web_root.mkdir(exist_ok=True)
    (web_root / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for d in ("input", "output", "work"):
        (web_root / d).mkdir(exist_ok=True)
    app = create_app(load_config(root=web_root))
    app.config["TESTING"] = True
    tc = app.test_client()
    r_cfg = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, edu5],
                "model": "gemini-deeper-analysis",
                "fallback_models": [],
                "model_by_step": {"judge": "gemini-everyday-help"},
                "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
                "max_workers": 2,
            },
        },
    )
    assert r_cfg.status_code == 200
    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)

    active, cd_s = live_cli._record_endpoint_missing_reasoning(
        live_cli._endpoints[1], "gemini-everyday-help", "Trả 0-Thinking"
    )
    assert active is True and cd_s == 600.0

    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _c, timeout_s=5.0: {
            "ok": True,
            "all_ok": True,
            "reachable": True,
            "base_url": pro1,
            "base_urls": [pro1, edu5],
            "configured_model": "gemini-deeper-analysis",
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis", "gemini-everyday-help"],
            "latency_ms": 12,
            "endpoints": [
                {"base_url": pro1, "ok": True, "reachable": True, "remote_models": ["gemini-deeper-analysis"]},
                {"base_url": edu5, "ok": True, "reachable": True, "remote_models": ["gemini-everyday-help"]},
            ],
        },
    )
    st_probe = tc.get("/api/provider/status?check_proxy=1").get_json()
    ep_edu_probe = st_probe["live_endpoints"][1]
    assert ep_edu_probe["disabled"] is True
    assert ep_edu_probe["disabled_kind"] == "missing_reasoning"
    assert ep_edu_probe["missing_reasoning_cooldown_state"] == "cooldown"

    # Bấm "Thử lại ngay" (POST /api/provider/proxy-models/reset-outage {base_url}) -> gỡ sạch
    r_rst = tc.post("/api/provider/proxy-models/reset-outage", json={"base_url": edu5})
    assert r_rst.status_code == 200
    ep_edu_after = r_rst.get_json()["live_endpoints"][1]
    assert ep_edu_after["disabled"] is False
    assert ep_edu_after["disabled_kind"] == ""
    assert ep_edu_after["missing_reasoning_cooldown_state"] == ""

    # Lỗi cứng session_expired -> get_step_wait_info trả recoverable=False
    live_cli._endpoints[1].disabled_reason = "Hết hạn cookie"
    live_cli._endpoints[1].disabled_kind = "session_expired"
    wi_hard = live_cli.get_step_wait_info("judge")
    assert wi_hard is not None and wi_hard["recoverable"] is False and wi_hard["kind"] == "session_expired"
    reset_cached_client()


def test_bug_130_chrome_profile_discovery_and_one_click_dbsc_sync_orchestration(tmp_path):
    """BUG-130:
    1. `discover_chrome_sync_profiles` phát hiện đúng các Chrome profile đang bật `cookie-sync-extension`
       (kể cả khi Chrome lược bỏ trường `state` trong `Secure Preferences`), bỏ qua extension bị tắt
       (`state=0` / `disable_reasons`), sắp xếp tự nhiên và hỗ trợ `explicit_profiles`.
    2. `trigger_chrome_dbsc_sync`:
       - Mở từng profile với URL `?ttbs_autosync=1&minimize=1`, chờ tất cả slot từ `models_ok=False` -> `True`.
       - Bỏ qua nhanh (`skipped_fresh=True`) không mở Chrome khi `--if-stale` và cookie còn mới.
       - Tương thích Firefox (`skipped_no_extension=True` vẫn `ok=True` nếu container đã lên model).
       - Không mở Chrome thừa khi mọi container đều offline `/health`."""
    from tomtat.services.proxy_chrome_sync import (
        discover_chrome_sync_profiles,
        get_configured_proxy_slots,
        trigger_chrome_dbsc_sync,
    )

    proxy_dir = tmp_path / "tools" / "gemini-web-proxy"
    ext_dir = proxy_dir / "cookie-sync-extension"
    ext_dir.mkdir(parents=True)
    (ext_dir / "defaults.json").write_text(
        json.dumps({"apiKey": "test-cookie-api-key", "endpoints": []}),
        encoding="utf-8",
    )
    (proxy_dir / "proxy.env").write_text("GEMINI_COOKIES=__Secure-1PSID=aaa; __Secure-1PSIDTS=bbb\n", encoding="utf-8")
    (proxy_dir / "cookies").mkdir()
    (proxy_dir / "cookies2").mkdir()
    (proxy_dir / "cookies2" / "pushed-session.json").write_text("{}", encoding="utf-8")
    (proxy_dir / "proxy3.env").write_text("GEMINI_COOKIES=\n", encoding="utf-8")

    slots = get_configured_proxy_slots(proxy_dir)
    assert [(s["slot"], s["port"]) for s in slots] == [(1, 4981), (2, 4982)]

    # Dựng Chrome User Data giả lập
    ud = tmp_path / "ChromeUserData"
    ud.mkdir()
    (ud / "Local State").write_text(
        json.dumps(
            {
                "profile": {
                    "info_cache": {
                        "Default": {"name": "Main"},
                        "Profile 2": {"name": "AccTwo"},
                        "Profile 10": {"name": "AccDisabled"},
                        "Profile 11": {"name": "AccEdu"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    for prof_dir, ext_settings in [
        ("Default", {}),
        (
            "Profile 2",
            {"ext_id_1": {"path": str(ext_dir.resolve()), "location": 4}},  # state lược bỏ (enabled)
        ),
        (
            "Profile 10",
            {"ext_id_1": {"path": str(ext_dir.resolve()), "state": 0, "disable_reasons": [1]}},
        ),
        (
            "Profile 11",
            {"ext_id_1": {"path": str(ext_dir.resolve()), "state": 1, "disable_reasons": []}},
        ),
    ]:
        pdir = ud / prof_dir
        pdir.mkdir()
        (pdir / "Secure Preferences").write_text(
            json.dumps({"extensions": {"settings": ext_settings}}),
            encoding="utf-8",
        )

    found = discover_chrome_sync_profiles(user_data_dir=ud, extension_dir=ext_dir)
    assert [p["profile_dir"] for p in found] == ["Profile 2", "Profile 11"]
    assert [p["display_name"] for p in found] == ["AccTwo", "AccEdu"]

    explicit = discover_chrome_sync_profiles(
        user_data_dir=ud,
        extension_dir=ext_dir,
        explicit_profiles=["Profile 11", "Profile 2", "profile 11"],
    )
    assert [p["profile_dir"] for p in explicit] == ["Profile 11", "Profile 2"]

    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_text("stub", encoding="utf-8")

    # 1. Khởi động nguội: container đã lên /health nhưng chưa có model -> mở Chrome & chờ lên model
    launched: list[tuple[str, str]] = []
    probe_state = {
        4981: {"health_ok": True, "models_ok": False, "models": [], "model_count": 0, "updated_at": "", "cache_age_seconds": 9999},
        4982: {"health_ok": True, "models_ok": False, "models": [], "model_count": 0, "updated_at": "", "cache_age_seconds": 9999},
    }

    def fake_launch(_exe, prof_dir, url):
        launched.append((prof_dir, url))
        if len(launched) >= 2:
            probe_state[4981].update({"models_ok": True, "models": ["gemini-deeper-analysis"], "model_count": 1, "updated_at": "2026-12-05T00:10:00Z", "cache_age_seconds": 1})
            probe_state[4982].update({"models_ok": True, "models": ["gemini-everyday-help"], "model_count": 1, "updated_at": "2026-12-05T00:10:01Z", "cache_age_seconds": 1})

    res_cold = trigger_chrome_dbsc_sync(
        proxy_dir,
        minimize=True,
        wait_timeout_s=10.0,
        chrome_exe=fake_chrome,
        user_data_dir=ud,
        launch_fn=fake_launch,
        probe_fn=lambda port, _key: dict(probe_state[port], port=port),
        sleep_fn=lambda _s: None,
        stagger_s=0.0,
    )
    assert res_cold["ok"] is True
    assert res_cold["ready_count"] == 2 and res_cold["total_count"] == 2
    assert [x[0] for x in launched] == ["Profile 2", "Profile 11"]
    assert all("http://127.0.0.1:4981/health?ttbs_autosync=1&minimize=1" in x[1] for x in launched)

    # 2. --if-stale khi cookie còn mới -> bỏ qua nhanh không mở Chrome
    launched.clear()
    res_fresh = trigger_chrome_dbsc_sync(
        proxy_dir,
        if_stale_seconds=2700.0,
        chrome_exe=fake_chrome,
        user_data_dir=ud,
        launch_fn=fake_launch,
        probe_fn=lambda port, _key: dict(probe_state[port], port=port),
        sleep_fn=lambda _s: None,
    )
    assert res_fresh["ok"] is True and res_fresh["skipped_fresh"] is True
    assert launched == []

    # 3. Người dùng Firefox (không có profile Chrome nào cài extension) nhưng container đã lên model -> ok=True
    empty_ud = tmp_path / "EmptyChrome"
    empty_ud.mkdir()
    res_ff = trigger_chrome_dbsc_sync(
        proxy_dir,
        chrome_exe=fake_chrome,
        user_data_dir=empty_ud,
        launch_fn=fake_launch,
        probe_fn=lambda port, _key: dict(probe_state[port], port=port),
        sleep_fn=lambda _s: None,
    )
    assert res_ff["ok"] is True and res_ff["skipped_no_extension"] is True
    assert launched == []

    # 4. Tất cả container offline -> báo lỗi sạch, không mở Chrome
    res_off = trigger_chrome_dbsc_sync(
        proxy_dir,
        chrome_exe=fake_chrome,
        user_data_dir=ud,
        launch_fn=fake_launch,
        probe_fn=lambda port, _key: {"port": port, "health_ok": False, "models_ok": False, "models": [], "model_count": 0},
        sleep_fn=lambda _s: None,
    )
    assert res_off["ok"] is False and launched == []


def test_bug_130_extension_autosync_contract_web_api_recovery_and_bat_scripts(tmp_path, monkeypatch):
    """BUG-130:
    1. `cookie-sync-extension` v1.2.0 (`manifest.json`, `autosync.js`, `background.js`):
       - Khai báo `content_scripts` cho `/health*`, giữ nguyên quyền `BUG-102`/`BUG-116`.
       - Kiểm chứng thực thi Node.js: bỏ qua `/health` thường; gửi `AUTO_SYNC_TRIGGER` khi có `?ttbs_autosync=1`;
         `finishAutoSyncTab` đóng tab khi `tabs.length > 1`, thu nhỏ cửa sổ khi `tabs.length === 1 && minimize`,
         giữ nguyên khi lỗi (`ok=False`).
    2. API `POST /api/provider/proxy-accounts/sync-chrome` gỡ cách ly `session_expired` trên TK hồi phục
       nhưng giữ nguyên TK đang `manual_locked=True` (`BUG-110`).
    3. Hợp đồng tĩnh Web UI (`index.html`, `app.js`, `provider.js`) và batch scripts (`start_proxy.bat`,
       `khoi_dong_all.bat`: CRLF, không `EnableDelayedExpansion`, gọi `proxy_chrome_sync`, kiểm tra `/health` + `"data":[`)."""
    import shutil
    import subprocess
    from tomtat.config import load_config
    from tomtat.llm.openai_compat import OpenAICompatClient
    from tomtat.services.client_service import make_client, reset_cached_client
    from tomtat.web import create_app

    ext_dir = PROJECT_ROOT / "tools" / "gemini-web-proxy" / "cookie-sync-extension"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("version") == "1.2.0"
    assert {"cookies", "alarms", "storage", "clipboardWrite"}.issubset(set(manifest.get("permissions") or []))
    cscripts = manifest.get("content_scripts") or []
    assert any(
        "autosync.js" in (cs.get("js") or [])
        and "http://127.0.0.1/health*" in (cs.get("matches") or [])
        for cs in cscripts
    )

    autosync_path = ext_dir / "autosync.js"
    bg_path = ext_dir / "background.js"
    assert autosync_path.is_file()
    bg_txt = bg_path.read_text(encoding="utf-8")
    assert "AUTO_SYNC_TRIGGER" in bg_txt and "finishAutoSyncTab" in bg_txt

    node_exe = shutil.which("node")
    assert node_exe, "Cần Node.js để kiểm chứng thực thi autosync.js và finishAutoSyncTab"

    # Kiểm chứng thực thi autosync.js (URL thường vs URL kích hoạt ?ttbs_autosync=1)
    autosync_harness = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

async function runAutoSync(search, resp) {
  const sent = [];
  function makeEl(tag) {
    return {
      tagName: tag, id: "", type: "", textContent: "", innerHTML: "", disabled: false,
      style: {}, children: [],
      appendChild(c) { this.children.push(c); return c; },
      addEventListener() {},
    };
  }
  const body = makeEl("body");
  const doc = { title: "init", body, createElement: (t) => makeEl(t) };
  const win = { location: { search } };
  const ctx = {
    window: win,
    document: doc,
    URLSearchParams,
    chrome: {
      runtime: {
        sendMessage: async (msg) => { sent.push(msg); return resp; },
      },
    },
  };
  vm.runInNewContext(code, ctx);
  await new Promise((r) => setTimeout(r, 20));
  return { sent, title: doc.title, childCount: body.children.length };
}

(async () => {
  const rPlain = await runAutoSync("", { ok: true, state: { ok: true } });
  const rTrig = await runAutoSync("?ttbs_autosync=1&minimize=1", {
    ok: true,
    action: "minimized",
    state: { ok: true, targetLabel: "TK #1 (:4981)", message: "Đã cập nhật cookie." },
  });
  const rErr = await runAutoSync("?ttbs_autosync=1&minimize=1", {
    ok: false,
    action: "kept_open",
    state: { ok: false, message: "Chưa đăng nhập." },
  });
  console.log(JSON.stringify({ rPlain, rTrig, rErr }));
})();
"""
    res_as = subprocess.run(
        [node_exe, "-e", autosync_harness, str(autosync_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    )
    as_out = json.loads(res_as.stdout.strip())
    assert as_out["rPlain"]["sent"] == [] and as_out["rPlain"]["childCount"] == 0
    assert as_out["rTrig"]["sent"] == [{"type": "AUTO_SYNC_TRIGGER", "minimize": True}]
    assert "TK #1 (:4981)" in as_out["rTrig"]["title"]
    assert "Lỗi" in as_out["rErr"]["title"]

    # Kiểm chứng thực thi finishAutoSyncTab trong background.js
    m_fn = re.search(r"async function finishAutoSyncTab\([\s\S]*?\n\}", bg_txt)
    assert m_fn is not None
    finish_harness = (
        m_fn.group(0)
        + r"""
async function testFinish(tabCount, ok, minimize) {
  const removedTabs = [];
  const updatedWins = [];
  global.setTimeout = (fn) => { fn(); return 0; };
  global.chrome = {
    tabs: {
      query: async () => Array.from({ length: tabCount }, (_, i) => ({ id: i + 1 })),
      remove: async (id) => { removedTabs.push(id); },
    },
    windows: {
      update: async (wid, opts) => { updatedWins.push({ wid, opts }); },
    },
  };
  const action = await finishAutoSyncTab({ tab: { id: 99, windowId: 7 } }, { ok, minimize });
  return { action, removedTabs, updatedWins };
}
(async () => {
  const multi = await testFinish(3, true, true);
  const singleMin = await testFinish(1, true, true);
  const singleNoMin = await testFinish(1, true, false);
  const failed = await testFinish(1, false, true);
  console.log(JSON.stringify({ multi, singleMin, singleNoMin, failed }));
})();
"""
    )
    res_fin = subprocess.run(
        [node_exe, "-e", finish_harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    )
    fin_out = json.loads(res_fin.stdout.strip())
    assert fin_out["multi"]["action"] == "closed_tab" and fin_out["multi"]["removedTabs"] == [99]
    assert fin_out["singleMin"]["action"] == "minimized" and fin_out["singleMin"]["removedTabs"] == []
    assert fin_out["singleMin"]["updatedWins"] == [{"wid": 7, "opts": {"state": "minimized"}}]
    assert fin_out["singleNoMin"]["action"] == "kept_open" and fin_out["singleNoMin"]["updatedWins"] == []
    assert fin_out["failed"]["action"] == "kept_open" and fin_out["failed"]["updatedWins"] == []

    # 2. Kiểm chứng API POST /api/provider/proxy-accounts/sync-chrome + gỡ session_expired + giữ manual_locked
    (tmp_path / "input").mkdir()
    (tmp_path / "work").mkdir()
    (tmp_path / "output").mkdir()
    u1 = "http://127.0.0.1:4981/openai/v1"
    u2 = "http://127.0.0.1:4982/openai/v1"
    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    app = create_app(load_config(root=tmp_path))
    app.config["TESTING"] = True
    tc = app.test_client()
    r_cfg = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "base_url": u1,
                "base_urls": [u1, u2],
                "model": "gemini-deeper-analysis",
                "max_workers": 2,
            },
        },
    )
    assert r_cfg.status_code == 200
    reset_cached_client()
    cfg_live = app.config["TOMTAT_CFG"]
    cfg_live.reload()
    live_cli = make_client(cfg_live)
    assert isinstance(live_cli, OpenAICompatClient)

    live_cli._endpoints[0].disabled_kind = "session_expired"
    live_cli._endpoints[0].disabled_reason = "Cookie hết hạn"
    r_lock = tc.post(
        "/api/provider/proxy-accounts/lock",
        json={"base_url": u2, "reason": "Khóa tay để test"},
    )
    assert r_lock.status_code == 200

    monkeypatch.setattr(
        "tomtat.web.routes.system.trigger_chrome_dbsc_sync",
        lambda *_a, **_kw: {
            "ok": True,
            "ready_count": 2,
            "total_count": 2,
            "profiles_triggered": [{"profile_dir": "Profile 2", "display_name": "Acc1"}],
            "slots": [
                {"slot": 1, "port": 4981, "base_url": u1, "health_ok": True, "models_ok": True, "model_count": 2},
                {"slot": 2, "port": 4982, "base_url": u2, "health_ok": True, "models_ok": True, "model_count": 2},
            ],
            "message": "Đã đồng bộ 2/2 tài khoản.",
        },
    )
    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _c, timeout_s=5.0: {
            "ok": True,
            "all_ok": True,
            "reachable": True,
            "base_url": u1,
            "base_urls": [u1, u2],
            "configured_model": "gemini-deeper-analysis",
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis"],
            "latency_ms": 10,
            "endpoints": [
                {"base_url": u1, "ok": True, "reachable": True, "remote_models": ["gemini-deeper-analysis"]},
                {"base_url": u2, "ok": True, "reachable": True, "remote_models": ["gemini-deeper-analysis"]},
            ],
        },
    )

    resp = tc.post("/api/provider/proxy-accounts/sync-chrome", json={"minimize": True})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert "provider_status" in body
    eps_after = body["provider_status"]["live_endpoints"]
    assert eps_after[0]["disabled"] is False and eps_after[0]["disabled_kind"] == ""
    assert eps_after[1]["manual_locked"] is True
    reset_cached_client()

    # 3. Hợp đồng tĩnh Web UI và batch scripts
    html_txt = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'id="btn-proxy-sync-chrome"' in html_txt
    assert "syncProxyChromeDbsc" in app_js and "btn-proxy-sync-chrome" in app_js
    assert "btn-proxy-modal-sync-chrome" in prov_js and "/api/provider/proxy-accounts/sync-chrome" in prov_js

    real_proxy_dir = PROJECT_ROOT / "tools" / "gemini-web-proxy"
    sb_raw = (real_proxy_dir / "start_proxy.bat").read_bytes()
    ab_raw = (real_proxy_dir / "khoi_dong_all.bat").read_bytes()
    assert sb_raw.count(b"\n") == sb_raw.count(b"\r\n")
    assert ab_raw.count(b"\n") == ab_raw.count(b"\r\n")
    sb_txt = sb_raw.decode("utf-8")
    ab_txt = ab_raw.decode("utf-8")
    assert "tomtat.services.proxy_chrome_sync" in sb_txt and "--skip-chrome-sync" in sb_txt
    assert "tomtat.services.proxy_chrome_sync" in ab_txt and "--if-stale" in ab_txt
    assert "/health" in sb_txt and "/health" in ab_txt and '\\"data\\":[' in ab_txt


def test_bug_131_bat_proxy_dir_trailing_backslash_does_not_swallow_args(tmp_path):
    """BUG-131: `"%~dp0"` kết thúc bằng `\\` làm `\\"` thành dấu nháy literal -> Python nhận
    `--proxy-dir 'D:\\...\\gemini-web-proxy" --wait 40'` và báo "Chưa tìm thấy slot Proxy nào".
    1. Các .bat KHÔNG được truyền `"%DIR%"` / `"%PROXY_DIR%"` (có `\\` cuối) làm tham số; phải dùng biến `*_ARG` đã cắt `\\`.
    2. Gọi qua `-c ... main()` (không `-m tomtat.services.proxy_chrome_sync` gây RuntimeWarning runpy).
    3. Kiểm chứng thực thi cmd.exe: mẫu `set "X_ARG=%X:~0,-1%"` cho argv tách đúng.
    4. `resolve_proxy_dir_arg` tự sửa chuỗi đã bị dính rác và lùi về mặc định nếu không tồn tại."""
    import os
    import subprocess
    import sys
    from tomtat.services.proxy_chrome_sync import resolve_proxy_dir_arg

    real_proxy_dir = PROJECT_ROOT / "tools" / "gemini-web-proxy"
    for name, var in (("start_proxy.bat", "DIR"), ("khoi_dong_all.bat", "PROXY_DIR")):
        txt = (real_proxy_dir / name).read_bytes().decode("utf-8")
        assert f'set "{var}_ARG=%{var}:~0,-1%"' in txt
        assert f'--proxy-dir "%{var}%"' not in txt
        assert f'--proxy-dir "%{var}_ARG%"' in txt
        assert "-m tomtat.services.proxy_chrome_sync" not in txt
        assert "from tomtat.services.proxy_chrome_sync import main" in txt

    # 3. Thực thi thật trên cmd.exe
    if os.name == "nt":
        sub = tmp_path / "proxy dir (x)"
        sub.mkdir()
        bat = sub / "argv_probe.bat"
        bat.write_bytes(
            (
                "@echo off\r\n"
                'set "DIR=%~dp0"\r\n'
                'set "DIR_ARG=%DIR:~0,-1%"\r\n'
                f'"{sys.executable}" -c "import sys, json; print(json.dumps(sys.argv[1:]))" --proxy-dir "%DIR_ARG%" --wait 40\r\n'
            ).encode("utf-8")
        )
        res = subprocess.run(["cmd.exe", "/c", str(bat)], capture_output=True, text=True, timeout=30)
        argv = json.loads(res.stdout.strip().splitlines()[-1])
        assert argv == ["--proxy-dir", str(sub), "--wait", "40"]

    # 4. Bộ chuẩn hóa phòng thủ chiều sâu
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    good = tmp_path / "gemini-web-proxy"
    good.mkdir()
    assert resolve_proxy_dir_arg(f'{good}" --wait 40', default_dir) == good.resolve()
    assert resolve_proxy_dir_arg(f"{good}\\", default_dir) == good.resolve()
    assert resolve_proxy_dir_arg(f'"{good}"', default_dir) == good.resolve()
    assert resolve_proxy_dir_arg("", default_dir) == default_dir
    assert resolve_proxy_dir_arg(str(tmp_path / "missing"), default_dir) == default_dir


def test_bug_134_save_provider_config_syncs_primary_model_reasoning_effort_by_model_and_ui_reads_effective_effort(
    tmp_path: Path,
):
    """BUG-134: Lưu `reasoning_effort` từ Web UI (không gửi `reasoning_effort_by_model`) PHẢI đồng bộ
    cả bản ghi `reasoning_effort_by_model` của model chính (kể cả dạng dict lẫn shorthand string),
    tránh bị mức cũ trong `reasoning_effort_by_model` âm thầm đè lại trong khi vẫn bảo toàn nguyên vẹn
    các bước chưa chỉnh (vd `distill_rules`) và mức riêng của model dự phòng (`BUG-094`).
    Đồng thời nếu caller gửi tường minh `reasoning_effort_by_model` thì tôn trọng nguyên vẹn,
    và Web UI (`provider.js`) phải đọc mức Thinking thực tế của model chính khi mở hộp thoại."""
    import shutil
    import yaml
    from tomtat.config import load_config
    from tomtat.services.client_service import reset_cached_client
    from tomtat.web import create_app

    ws = tmp_path / "ws_bug134"
    (ws / "input").mkdir(parents=True)
    (ws / "output").mkdir(parents=True)
    (ws / "work").mkdir(parents=True)
    shutil.copytree(PROJECT_ROOT / "prompts", ws / "prompts")
    shutil.copy2(PROJECT_ROOT / "config.yaml", ws / "config.yaml")

    local_init = {
        "llm": {"provider": "openai_compat"},
        "openai_compat": {
            "base_url": "http://127.0.0.1:4981/openai/v1",
            "base_urls": ["http://127.0.0.1:4981/openai/v1"],
            "model": "gemini-deeper-analysis",
            "fallback_models": ["gemini-everyday-help"],
            "model_by_step": {
                "judge": "gemini-everyday-help",
                "distill_rules": "gemini-deeper-analysis",
            },
            "reasoning_effort": {
                "label": "low",
                "label_extract": "medium",
                "extract": "medium",
                "abstract": "medium",
                "judge": "high",
                "distill_rules": "medium",
            },
            "reasoning_effort_by_model": {
                "gemini-deeper-analysis": {
                    "label_extract": "medium",
                    "extract": "medium",
                    "abstract": "medium",
                    "distill_rules": "medium",
                },
                "gemini-everyday-help": {
                    "label_extract": "high",
                    "extract": "high",
                    "abstract": "high",
                    "judge": "high",
                    "distill_rules": "high",
                },
            },
        },
    }
    (ws / "config.local.yaml").write_text(
        yaml.safe_dump(local_init, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    cfg_ws = load_config(root=ws)
    app = create_app(cfg_ws)
    app.config["TESTING"] = True
    tc = app.test_client()

    # 1. Mô phỏng Web UI chỉnh 2 bước chính lên "high" (chỉ gửi `reasoning_effort`, không gửi `reasoning_effort_by_model`)
    r_up = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "model": "gemini-deeper-analysis",
                "reasoning_effort": {
                    "label_extract": "high",
                    "extract": "high",
                    "abstract": "high",
                },
            },
        },
    )
    assert r_up.status_code == 200
    cfg_after_up = load_config(root=ws)
    cli_up = OpenAICompatClient(cfg_after_up)
    assert cli_up._reasoning_effort_for_step("label_extract", "gemini-deeper-analysis") == "high"
    assert cli_up._reasoning_effort_for_step("extract", "gemini-deeper-analysis") == "high"
    assert cli_up._reasoning_effort_for_step("abstract", "gemini-deeper-analysis") == "high"
    assert cli_up._reasoning_effort_for_step("distill_rules", "gemini-deeper-analysis") == "medium"
    assert cli_up._reasoning_effort_for_step("label_extract", "gemini-everyday-help") == "high"
    assert cli_up._reasoning_effort_for_step("abstract", "gemini-everyday-help") == "high"

    # 2. Hạ ngược lại về "medium" trên Web UI -> model chính về medium, model dự phòng vẫn giữ high (BUG-094)
    r_down = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "model": "gemini-deeper-analysis",
                "reasoning_effort": {
                    "label_extract": "medium",
                    "extract": "medium",
                    "abstract": "medium",
                },
            },
        },
    )
    assert r_down.status_code == 200
    cli_down = OpenAICompatClient(load_config(root=ws))
    assert cli_down._reasoning_effort_for_step("label_extract", "gemini-deeper-analysis") == "medium"
    assert cli_down._reasoning_effort_for_step("abstract", "gemini-deeper-analysis") == "medium"
    assert cli_down._reasoning_effort_for_step("label_extract", "gemini-everyday-help") == "high"
    assert cli_down._reasoning_effort_for_step("abstract", "gemini-everyday-help") == "high"

    # 3. Trường hợp `reasoning_effort_by_model` ban đầu viết dạng shorthand string ("medium")
    r_str = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "reasoning_effort_by_model": {
                    "gemini-deeper-analysis": "medium",
                },
            },
        },
    )
    assert r_str.status_code == 200
    r_str_up = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "reasoning_effort": {
                    "label_extract": "high",
                    "extract": "high",
                    "abstract": "high",
                },
            },
        },
    )
    assert r_str_up.status_code == 200
    cli_str = OpenAICompatClient(load_config(root=ws))
    assert cli_str._reasoning_effort_for_step("label_extract", "gemini-deeper-analysis") == "high"
    assert cli_str._reasoning_effort_for_step("abstract", "gemini-deeper-analysis") == "high"
    assert cli_str._reasoning_effort_for_step("distill_rules", "gemini-deeper-analysis") == "medium"

    # 4. Nếu caller truyền tường minh `reasoning_effort_by_model` -> tôn trọng đúng giá trị truyền vào
    r_explicit = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "openai_compat": {
                "reasoning_effort": {
                    "label_extract": "high",
                    "extract": "high",
                    "abstract": "high",
                },
                "reasoning_effort_by_model": {
                    "gemini-deeper-analysis": {
                        "label_extract": "low",
                        "extract": "low",
                        "abstract": "medium",
                    },
                },
            },
        },
    )
    assert r_explicit.status_code == 200
    cli_exp = OpenAICompatClient(load_config(root=ws))
    assert cli_exp._reasoning_effort_for_step("label_extract", "gemini-deeper-analysis") == "low"
    assert cli_exp._reasoning_effort_for_step("abstract", "gemini-deeper-analysis") == "medium"
    reset_cached_client()

    # 5. Hợp đồng Web UI: hiển thị mức Thinking thực tế của model chính (xét `reasoning_effort_by_model` trước)
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert "function _resolveEffectiveProxyEffort(" in prov_js
    assert '_resolveEffectiveProxyEffort(oc, "label_extract", oc.model)' in prov_js
    assert '_resolveEffectiveProxyEffort(oc, "abstract", oc.model)' in prov_js


def test_bug_140_judge_all_accounts_routing_uses_primary_model_on_pro_and_prefers_edu_when_idle(
    tmp_path: Path,
):
    """BUG-140:
    Khi chạy trong ngữ cảnh `bind_judge_all_accounts_context(True)` trên cụm có TK `judge_only` (Edu) + cụm Pro:
    1. Ngữ cảnh mặc định (`False`): giữ nguyên độc quyền `BUG-125` (0 gọi sang Pro).
    2. Ngữ cảnh toàn cụm (`True`):
       - Khi cả Edu và Pro đều mở & rảnh: bài lẻ đầu tiên ưu tiên TK Edu (`gemini-everyday-help`, `high`) để tiết kiệm quota Pro;
         khi Edu đang bận hoặc bị khóa, các TK Pro lập tức chạy song song bằng model chính `gemini-deeper-analysis` (`high`).
       - Khi 1 TK Pro bị hạ cấp/mất Thinking ở `gemini-deeper-analysis`: tự trượt sang `gemini-everyday-help` (`high`).
       - `get_step_wait_info("judge", allow_all_accounts=True)`:
         + Edu khóa tạm vô thời hạn nhưng Pro khỏe -> `None` (sẵn sàng chạy ngay trên Pro).
         + Edu khóa tạm và MỌI Pro đều tạm nghỉ `missing_reasoning` trên cả 2 model -> `{recoverable: True}`.
         + Edu khóa tạm và MỌI Pro đều `session_expired` -> `{recoverable: False}`."""
    import threading
    from tomtat.config import Config
    from tomtat.llm import LLMError, bind_judge_all_accounts_context
    from tomtat.llm.openai_compat import OpenAICompatClient
    from tomtat.prompts import JUDGE_SCHEMA

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = Config(
        {
            "paths": {"input": "input", "output": "output", "work": "work", "prompts": "prompts"},
            "llm": {"provider": "openai_compat"},
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, pro2, edu5],
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "model_by_step": {"judge": "gemini-everyday-help"},
                "strict_model": True,
                "require_reasoning": True,
                "fallback_on_transient_errors": False,
                "min_interval_s": 0.0,
                "jitter_s": [0.0, 0.0],
                "backoff_base_s": 0.01,
                "backoff_max_s": 0.02,
                "max_retries": 0,
                "max_workers": 3,
                "reasoning_effort": {"abstract": "high", "judge": "high"},
                "reasoning_effort_by_model": {
                    "gemini-deeper-analysis": {"abstract": "high"},
                    "gemini-everyday-help": {"judge": "high"},
                },
                "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
            },
        }
    )
    cfg.root = tmp_path
    cli = OpenAICompatClient(cfg)
    assert cli.has_exclusive_judge_owner() is True
    assert cli.models_chain_for_step("judge", allow_all_accounts=False) == ["gemini-everyday-help"]
    assert cli.models_chain_for_step("judge", allow_all_accounts=True) == [
        "gemini-deeper-analysis",
        "gemini-everyday-help",
    ]
    assert cli.get_eligible_endpoint_count("judge", allow_all_accounts=False) == 1
    assert cli.get_eligible_endpoint_count("judge", allow_all_accounts=True) == 3

    calls: list[tuple[str, str, str]] = []
    call_lock = threading.Lock()
    edu_hold_entered = threading.Event()
    edu_hold_release = threading.Event()
    behavior = {"hold_edu": False, "downgrade_pro_neon": False}
    judge_json = (
        '{"extract_ok": true, "extract_issue": "", "issues": [], "summary": "Tốt", '
        '"relevance": 4.5, "coherence": 4.5, "consistency": 5.0, "fluency": 4.5}'
    )

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        with call_lock:
            calls.append((ep_u, m, eff))
            do_hold = ep_u == edu5 and behavior["hold_edu"]
            if do_hold:
                behavior["hold_edu"] = False
            do_dg = ep_u in (pro1, pro2) and m == "gemini-deeper-analysis" and behavior["downgrade_pro_neon"]
        if do_hold:
            edu_hold_entered.set()
            edu_hold_release.wait(timeout=3.0)
        if do_dg:
            return _FakeResp(
                200,
                {
                    "model": "gemini-fast",
                    "requested_model": m,
                    "choices": [{"message": {"content": judge_json, "reasoning_content": "Thought"}}],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": judge_json, "reasoning_content": "Deep thinking"}}],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]

    # 1. Cả Edu và Pro đều mở & rảnh -> bài lẻ đầu tiên trong ngữ cảnh toàn cụm vẫn ưu tiên TK Edu
    with bind_judge_all_accounts_context(True):
        r1 = cli.generate_json("judge", "Sys", "J:1", JUDGE_SCHEMA)
    assert r1.model == "gemini-everyday-help"
    assert calls[-1] == (edu5, "gemini-everyday-help", "high")

    # 2. Khi Edu đang bận chấm -> bài song song thứ 2 lập tức chạy trên Pro bằng model chính deeper-analysis (high)
    behavior["hold_edu"] = True
    res_box: dict[str, object] = {}

    def _run_edu():
        with bind_judge_all_accounts_context(True):
            res_box["edu"] = cli.generate_json("judge", "Sys", "J:edu_busy", JUDGE_SCHEMA)

    t_edu = threading.Thread(target=_run_edu, daemon=True)
    t_edu.start()
    assert edu_hold_entered.wait(timeout=2.0)

    with bind_judge_all_accounts_context(True):
        r_pro_par = cli.generate_json("judge", "Sys", "J:pro_parallel", JUDGE_SCHEMA)
    assert r_pro_par.model == "gemini-deeper-analysis"
    assert calls[-1][0] in (pro1, pro2)
    assert calls[-1][1:] == ("gemini-deeper-analysis", "high")
    edu_hold_release.set()
    t_edu.join(timeout=3.0)
    assert res_box["edu"].model == "gemini-everyday-help"

    # 3. Khóa tạm TK Edu vô thời hạn:
    #    - Mặc định (không bật ngữ cảnh toàn cụm): vẫn fail-fast (bảo toàn BUG-125 trong batch chính)
    #    - Ngữ cảnh toàn cụm: get_step_wait_info trả None và Pro chạy ngay bằng deeper-analysis (high)
    cli.lock_account(edu5, note="Edu hạ cấp liên tục")
    assert cli.get_step_wait_info("judge", allow_all_accounts=False)["recoverable"] is False
    assert cli.get_step_wait_info("judge", allow_all_accounts=True) is None
    assert cli.get_eligible_endpoint_count("judge", allow_all_accounts=True) == 2
    with pytest.raises(LLMError):
        cli.generate_json("judge", "Sys", "J:strict_blocked", JUDGE_SCHEMA)
    with bind_judge_all_accounts_context(True):
        r_pro_locked = cli.generate_json("judge", "Sys", "J:pro_when_edu_locked", JUDGE_SCHEMA)
    assert r_pro_locked.model == "gemini-deeper-analysis"
    assert calls[-1][0] in (pro1, pro2) and calls[-1][2] == "high"

    # 4. Khi cả 2 Pro bị hạ cấp ở deeper-analysis -> tự lùi sạch sang everyday-help (high) trên Pro
    behavior["downgrade_pro_neon"] = True
    with bind_judge_all_accounts_context(True):
        r_pro_fb = cli.generate_json("judge", "Sys", "J:pro_fallback", JUDGE_SCHEMA)
    assert r_pro_fb.model == "gemini-everyday-help"
    assert calls[-1][0] in (pro1, pro2) and calls[-1][1:] == ("gemini-everyday-help", "high")
    behavior["downgrade_pro_neon"] = False

    # 5. Khi Edu khóa & cả 2 Pro đều đang missing_reasoning ở cả 2 model -> wait_info báo recoverable=True
    cli.reset_endpoint_downgrade_cooldowns()
    cli._missing_reasoning_base_cooldown_s = 60.0
    for ep_p in (e for e in cli._endpoints if e.base_url in (pro1, pro2)):
        cli._record_endpoint_missing_reasoning(ep_p, "gemini-deeper-analysis", "0-Thinking")
        cli._record_endpoint_missing_reasoning(ep_p, "gemini-everyday-help", "0-Thinking")
    w_rec = cli.get_step_wait_info("judge", allow_all_accounts=True)
    assert isinstance(w_rec, dict) and w_rec["recoverable"] is True and w_rec["kind"] == "missing_reasoning"

    # 6. Khi Edu khóa & cả 2 Pro đều session_expired -> wait_info báo recoverable=False
    cli.reset_endpoint_missing_reasoning_cooldowns()
    for ep_p in (e for e in cli._endpoints if e.base_url in (pro1, pro2)):
        cli._quarantine_endpoint(ep_p, "session_expired", "Cookie hết hạn")
    w_hard = cli.get_step_wait_info("judge", allow_all_accounts=True)
    assert isinstance(w_hard, dict) and w_hard["recoverable"] is False and w_hard["kind"] == "session_expired"


def test_bug_146_remove_response_format_default_send_system_as_user_and_auto_rebuild_proxy_image(tmp_path: Path):
    """BUG-146:
    1. Xóa hoàn toàn tùy chọn `use_response_format` cho gọn (cả YAML, config, API, OpenAICompatClient và Web UI);
       kể cả khi máy cũ còn `use_response_format: true` trong `config.local.yaml`, client tuyệt đối KHÔNG gửi
       `response_format` (tránh Go Proxy chèn câu 'running behind a bridge to Gemini web' gây từ chối 0-Thinking)
       và luôn chèn chỉ dẫn JSON Schema tiếng Việt gọn ở cuối prompt.
    2. Đặt mặc định `send_system_as_user: true` (doc-first, không vỏ `System: ... User: ...`) ở `config.yaml`,
       `_DEFAULT_OPENAI_COMPAT` và `provider.js` (kèm cảnh báo `#proxy-sys-as-user-warn` nếu bị tắt).
    3. Tự động phát hiện thay đổi mã nguồn `tools/gemini-web-proxy/src` qua dấu vân tay SHA-256 + nhãn Docker
       `tomtat.proxy.src_sha256`, tự động build lại `gemini-web-to-api:10m` và tạo lại container trong
       `proxy_sync.py`, `proxy_account_service.py`, `start_proxy.bat` và `khoi_dong_all.bat`."""
    import shutil
    import yaml
    from tomtat.config import get_openai_compat_config, load_config, save_local_config_override
    from tomtat.proxy_sync import (
        PROXY_IMAGE_NAME,
        PROXY_SRC_HASH_LABEL,
        compute_proxy_src_fingerprint,
        ensure_proxy_docker_image_built,
        inspect_proxy_docker_image_status,
    )
    from tomtat.services.proxy_account_service import add_proxy_account
    from tomtat.web import create_app

    # 1. Hợp đồng YAML, config & loại bỏ hoàn toàn use_response_format + mặc định send_system_as_user=True
    oc_def = get_openai_compat_config({})
    assert "use_response_format" not in oc_def
    assert oc_def["send_system_as_user"] is True

    base_yaml = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    ex_yaml = yaml.safe_load((PROJECT_ROOT / "config.local.gemini-web.example.yaml").read_text(encoding="utf-8"))
    assert "use_response_format" not in base_yaml["openai_compat"]
    assert "use_response_format" not in ex_yaml["openai_compat"]
    assert base_yaml["openai_compat"]["send_system_as_user"] is True
    assert ex_yaml["openai_compat"]["send_system_as_user"] is True

    # Máy cũ có sẵn config.local.yaml chứa use_response_format: true -> bị bỏ qua hoàn toàn và bị dọn khi lưu lại
    legacy_ws = tmp_path / "legacy_ws"
    (legacy_ws / "input").mkdir(parents=True)
    (legacy_ws / "output").mkdir(parents=True)
    (legacy_ws / "work").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config.yaml", legacy_ws / "config.yaml")
    (legacy_ws / "config.local.yaml").write_text(
        "llm:\n  provider: openai_compat\nopenai_compat:\n"
        "  base_url: http://127.0.0.1:4981/openai/v1\n"
        "  model: gemini-deeper-analysis\n"
        "  use_response_format: true\n",
        encoding="utf-8",
    )
    legacy_cfg = load_config(root=legacy_ws)
    oc_legacy = get_openai_compat_config(legacy_cfg)
    assert "use_response_format" not in oc_legacy
    assert oc_legacy["send_system_as_user"] is True

    legacy_cli = OpenAICompatClient(legacy_cfg)
    payload = legacy_cli._build_payload(
        model="gemini-deeper-analysis",
        step="abstract",
        system="Nguyên tắc hệ thống.",
        prompt="Nội dung bài gốc.",
        schema=ABSTRACT_SCHEMA,
    )
    assert "response_format" not in payload
    assert len(payload["messages"]) == 1 and payload["messages"][0]["role"] == "user"
    assert "ĐỊNH DẠNG ĐẦU RA JSON" in payload["messages"][0]["content"]
    assert "NGUYÊN TẮC HỆ THỐNG:" in payload["messages"][0]["content"]

    # Lưu cấu hình qua save_local_config_override / API -> tự dọn sạch khóa cũ use_response_format
    save_local_config_override(legacy_ws, {"openai_compat": {"min_interval_s": 12.0}})
    saved_local = yaml.safe_load((legacy_ws / "config.local.yaml").read_text(encoding="utf-8"))
    assert "use_response_format" not in saved_local["openai_compat"]

    app = create_app(legacy_cfg, mock=True)
    tc = app.test_client()
    r_st = tc.get("/api/provider/status").get_json()
    assert "use_response_format" not in r_st["openai_compat"]
    assert "use_response_format" not in r_st["provider_info"]
    assert r_st["openai_compat"]["send_system_as_user"] is True

    # 2. Hợp đồng giao diện provider.js: không còn chk-proxy-response-format, mặc định bật chk-proxy-sys-as-user + cảnh báo
    provider_js = (
        PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js"
    ).read_text(encoding="utf-8")
    assert "chk-proxy-response-format" not in provider_js
    assert 'id="chk-proxy-sys-as-user" type="checkbox" checked' in provider_js
    assert 'id="proxy-sys-as-user-warn"' in provider_js

    # 3. Dấu vân tay nguồn Go Proxy: ổn định giữa CRLF/LF, bỏ qua .git/.cookies/tmp, đổi khi sửa mã Go
    pdir = tmp_path / "proxy_dir"
    src_dir = pdir / "src"
    (src_dir / "internal").mkdir(parents=True)
    (src_dir / "Dockerfile").write_bytes(b"FROM alpine\r\nCOPY . .\r\n")
    (src_dir / "internal" / "main.go").write_bytes(b"package main\r\nfunc main() {}\r\n")
    h1 = compute_proxy_src_fingerprint(src_dir)
    assert len(h1) == 16

    # Đổi CRLF -> LF + thêm thư mục rác bị bỏ qua -> mã băm KHÔNG đổi
    (src_dir / "Dockerfile").write_bytes(b"FROM alpine\nCOPY . .\n")
    (src_dir / "internal" / "main.go").write_bytes(b"package main\nfunc main() {}\n")
    (src_dir / ".git").mkdir()
    (src_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (src_dir / "tmp").mkdir()
    (src_dir / "tmp" / "scratch.log").write_text("temp\n", encoding="utf-8")
    assert compute_proxy_src_fingerprint(src_dir) == h1

    # Sửa mã Go -> mã băm ĐỔI ngay
    (src_dir / "internal" / "main.go").write_bytes(b"package main\nfunc main() { println(40) }\n")
    h2 = compute_proxy_src_fingerprint(src_dir)
    assert h2 != h1 and len(h2) == 16

    # 4. inspect_proxy_docker_image_status & ensure_proxy_docker_image_built
    # 4a. Image cũ không có nhãn (máy cài trước BUG-121) -> phải báo needs_rebuild & needs_recreate + build kèm --label
    def dk_old_unlabeled(args, *, timeout_s=10.0):
        if args[:2] == ["image", "inspect"]:
            return 0, "sha256:old111|\n", ""
        if args[:2] == ["ps", "-q"]:
            return 0, "cid_1\n", ""
        if args[0] == "inspect":
            return 0, "/gemini-web-to-api|sha256:old111\n", ""
        return 0, "", ""

    st_old = inspect_proxy_docker_image_status(pdir, docker_runner=dk_old_unlabeled)
    assert st_old["image_exists"] is True
    assert st_old["image_outdated"] is True
    assert st_old["needs_rebuild"] is True
    assert st_old["needs_recreate"] is True
    assert st_old["stale_containers"] == ["gemini-web-to-api"]

    built_cmds: list[list[str]] = []
    rc_bld = ensure_proxy_docker_image_built(
        pdir,
        docker_runner=dk_old_unlabeled,
        build_runner=lambda cmd: (built_cmds.append(list(cmd)) or 0),
    )
    assert rc_bld == 0 and len(built_cmds) == 1
    assert "--label" in built_cmds[0]
    assert f"{PROXY_SRC_HASH_LABEL}={h2}" in built_cmds[0]
    assert PROXY_IMAGE_NAME in built_cmds[0]

    # 4b. Image đã khớp nhãn nhưng container đang chạy bám image ID cũ -> không cần rebuild nhưng needs_recreate=True
    def dk_stale_container(args, *, timeout_s=10.0):
        if args[:2] == ["image", "inspect"]:
            return 0, f"sha256:new222|{h2}\n", ""
        if args[:2] == ["ps", "-q"]:
            return 0, "cid_1\n", ""
        if args[0] == "inspect":
            return 0, "/gemini-web-to-api|sha256:old111\n", ""
        return 0, "", ""

    st_stale = inspect_proxy_docker_image_status(pdir, docker_runner=dk_stale_container)
    assert st_stale["needs_rebuild"] is False
    assert st_stale["needs_recreate"] is True
    assert st_stale["stale_containers"] == ["gemini-web-to-api"]
    built_cmds.clear()
    assert ensure_proxy_docker_image_built(
        pdir,
        docker_runner=dk_stale_container,
        build_runner=lambda cmd: (built_cmds.append(list(cmd)) or 0),
    ) == 0
    assert built_cmds == [], "Image đã khớp nhãn không được build lại thừa"

    # 4c. Image & container đều khớp hoàn toàn -> needs_rebuild=False, needs_recreate=False
    def dk_fresh(args, *, timeout_s=10.0):
        if args[:2] == ["image", "inspect"]:
            return 0, f"sha256:new222|{h2}\n", ""
        if args[:2] == ["ps", "-q"]:
            return 0, "cid_1\n", ""
        if args[0] == "inspect":
            return 0, "/gemini-web-to-api|sha256:new222\n", ""
        return 0, "", ""

    st_fresh = inspect_proxy_docker_image_status(pdir, docker_runner=dk_fresh)
    assert st_fresh["needs_rebuild"] is False
    assert st_fresh["needs_recreate"] is False
    assert st_fresh["stale_containers"] == []

    # 5. add_proxy_account tự build lại image khi src/Dockerfile tồn tại và nhãn image đã cũ
    add_ws = tmp_path / "add_ws"
    (add_ws / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config.yaml", add_ws / "config.yaml")
    (add_ws / "tools" / "gemini-web-proxy" / "proxy.env.example").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    (add_ws / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    add_hash = compute_proxy_src_fingerprint(add_ws / "tools" / "gemini-web-proxy" / "src")
    add_cfg = load_config(root=add_ws)

    add_docker_calls: list[list[str]] = []

    def fake_add_docker(args, *, timeout_s=30.0):
        add_docker_calls.append(list(args))
        if args[0] == "info":
            return 0, "27.0.0", ""
        if args[:2] == ["image", "inspect"]:
            return 0, "", ""  # image cũ chưa có nhãn
        if args[0] == "build":
            return 0, "built", ""
        if args[0] == "run":
            return 0, "cid_1", ""
        if args[0] == "inspect":
            return 0, "true", ""
        return 0, "", ""

    body_add, code_add = add_proxy_account(
        add_cfg,
        {"slot": 1, "cookies": "SID=s1; __Secure-1PSID=psid_146; __Secure-1PSIDTS=ts_146", "probe": False},
        docker_runner=fake_add_docker,
        port_prober=lambda p: {"online": True, "reachable": True, "status_code": 200, "models": ["gemini-deeper-analysis"], "models_count": 1, "latency_ms": 10, "error": ""},
        reset_client_fn=lambda: None,
        sleep_fn=lambda _s: None,
    )
    assert code_add == 200 and body_add["ok"] is True
    build_calls = [c for c in add_docker_calls if c and c[0] == "build"]
    assert len(build_calls) == 1
    assert f"{PROXY_SRC_HASH_LABEL}={add_hash}" in build_calls[0]

    # 6. Hợp đồng script start_proxy.bat & khoi_dong_all.bat (tự kiểm tra/build lại, thuần ASCII & CRLF)
    start_bat = (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_text(encoding="ascii")
    all_bat = (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "khoi_dong_all.bat").read_text(encoding="ascii")
    assert "cli_ensure_image_built" in start_bat
    assert "cli_check_refresh" in all_bat
    assert ":need_rebuild_proxy" in all_bat


def test_bug_149_docker_image_inspect_json_null_labels_missing_dockerfile_and_clear_diagnostics(
    tmp_path: Path, capsys
):
    """BUG-149:
    1. `inspect_proxy_docker_image_status` & `add_proxy_account` PHẢI gọi `docker image inspect <image>`
       (JSON chuẩn, KHÔNG dùng Go template `-f {{index .Config.Labels ...}}` bị lỗi `map has no entry for key "Labels"`
       khi image cũ có `"Labels": null`).
    2. Khi thiếu `src/Dockerfile`: vẫn phải kiểm tra Docker image — nếu image đã có sẵn thì in `[CANH BAO]` và trả `0`
       (không chặn khởi động im lặng); nếu chưa có image thì in rõ đường dẫn thiếu `Dockerfile` rồi trả `1`.
    3. Khi Docker không phản hồi/quá hạn (`docker_reachable=False`): tuyệt đối KHÔNG trả `1` im lặng,
       phải in rõ `[LOI] Khong kiem tra duoc image Docker ...: <chi_tiet>`."""
    import shutil
    from tomtat.config import load_config
    from tomtat.proxy_sync import (
        PROXY_IMAGE_NAME,
        PROXY_SRC_HASH_LABEL,
        compute_proxy_src_fingerprint,
        ensure_proxy_docker_image_built,
        inspect_proxy_docker_image_status,
    )
    from tomtat.services.proxy_account_service import add_proxy_account

    pdir = tmp_path / "proxy_b149"
    src_dir = pdir / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    src_hash = compute_proxy_src_fingerprint(src_dir)

    # 1. Image cũ có `"Labels": null` (JSON thật từ Docker Engine) -> phải nhận diện image_exists=True, không dùng -f
    seen_cmds: list[list[str]] = []

    def dk_null_labels(args, *, timeout_s=25.0):
        seen_cmds.append(list(args))
        if args[:2] == ["image", "inspect"]:
            assert "-f" not in args, "Không được dùng Go template -f trên .Config.Labels dễ lỗi khi Labels=null"
            return 0, json.dumps([{"Id": "sha256:oldnull", "Config": {"Labels": None}}]), ""
        if args[:2] == ["ps", "-q"]:
            return 0, "", ""
        return 0, "", ""

    st_null = inspect_proxy_docker_image_status(pdir, docker_runner=dk_null_labels)
    assert st_null["image_exists"] is True
    assert st_null["image_id"] == "sha256:oldnull"
    assert st_null["image_hash"] == ""
    assert st_null["image_outdated"] is True
    assert st_null["needs_rebuild"] is True

    # 2. Image mới có nhãn khớp -> needs_rebuild=False
    def dk_labeled_ok(args, *, timeout_s=25.0):
        if args[:2] == ["image", "inspect"]:
            return 0, json.dumps([{"Id": "sha256:newok", "Config": {"Labels": {PROXY_SRC_HASH_LABEL: src_hash}}}]), ""
        if args[:2] == ["ps", "-q"]:
            return 0, "", ""
        return 0, "", ""

    st_ok = inspect_proxy_docker_image_status(pdir, docker_runner=dk_labeled_ok)
    assert st_ok["image_exists"] is True and st_ok["image_hash"] == src_hash and st_ok["needs_rebuild"] is False

    # 3. Thiếu src/Dockerfile nhưng image đã tồn tại -> in [CANH BAO] và trả 0 (không chặn im lặng)
    no_df_dir = tmp_path / "proxy_no_df"
    no_df_dir.mkdir()
    capsys.readouterr()
    rc_fallback = ensure_proxy_docker_image_built(no_df_dir, docker_runner=dk_null_labels)
    out_fb = capsys.readouterr().out
    assert rc_fallback == 0
    assert "[CANH BAO]" in out_fb and "Dockerfile" in out_fb

    # Thiếu src/Dockerfile và chưa có image -> in rõ đường dẫn [LOI] và trả 1
    def dk_no_image(args, *, timeout_s=25.0):
        if args[:2] == ["image", "inspect"]:
            return 1, "", "Error: No such image: gemini-web-to-api:10m"
        return 0, "", ""

    capsys.readouterr()
    rc_missing = ensure_proxy_docker_image_built(no_df_dir, docker_runner=dk_no_image)
    out_ms = capsys.readouterr().out
    assert rc_missing == 1
    assert "[LOI]" in out_ms and "Dockerfile" in out_ms

    # 4. Docker quá hạn / không kết nối được -> in rõ lý do lỗi (tuyệt đối không im lặng)
    def dk_timeout(args, *, timeout_s=25.0):
        return -1, "", "Command timed out after 25.0 seconds"

    capsys.readouterr()
    rc_to = ensure_proxy_docker_image_built(pdir, docker_runner=dk_timeout)
    out_to = capsys.readouterr().out
    assert rc_to == 1
    assert "[LOI]" in out_to and "timed out" in out_to

    # 5. add_proxy_account cũng không dùng -f trên .Config.Labels và xử lý sạch JSON Labels: null
    add_ws = tmp_path / "add_ws_149"
    (add_ws / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config.yaml", add_ws / "config.yaml")
    (add_ws / "tools" / "gemini-web-proxy" / "proxy.env.example").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    (add_ws / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    add_hash = compute_proxy_src_fingerprint(add_ws / "tools" / "gemini-web-proxy" / "src")
    add_cfg = load_config(root=add_ws)

    add_cmds: list[list[str]] = []

    def fake_add_dk(args, *, timeout_s=30.0):
        add_cmds.append(list(args))
        if args[0] == "info":
            return 0, "27.0.0", ""
        if args[:2] == ["image", "inspect"]:
            assert "-f" not in args
            return 0, json.dumps([{"Id": "sha256:oldnull", "Config": {"Labels": None}}]), ""
        if args[0] == "build":
            return 0, "built", ""
        if args[0] == "run":
            return 0, "cid_1", ""
        if args[0] == "inspect":
            return 0, "true", ""
        return 0, "", ""

    body_add, code_add = add_proxy_account(
        add_cfg,
        {"slot": 1, "cookies": "SID=s1; __Secure-1PSID=psid_149; __Secure-1PSIDTS=ts_149", "probe": False},
        docker_runner=fake_add_dk,
        port_prober=lambda p: {"online": True, "reachable": True, "status_code": 200, "models": ["gemini-deeper-analysis"], "models_count": 1, "latency_ms": 10, "error": ""},
        reset_client_fn=lambda: None,
        sleep_fn=lambda _s: None,
    )
    assert code_add == 200 and body_add["ok"] is True
    assert any(c and c[0] == "build" and f"{PROXY_SRC_HASH_LABEL}={add_hash}" in c for c in add_cmds)

    # 6. start_proxy.bat và khoi_dong_all.bat truyền -u (unbuffered) để không nuốt dòng chẩn đoán
    assert '"%PY_EXE%" -u -c' in (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_text(encoding="ascii")
    assert '"%PY_EXE%" -u -c' in (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "khoi_dong_all.bat").read_text(encoding="ascii")


def test_bug_150_windows_docker_executable_skips_extensionless_posix_shim_and_winerror_193_fallback(
    tmp_path, monkeypatch, capsys
):
    """BUG-150: Trên Windows, Docker Desktop đặt song song file shell script không đuôi `docker` (`#!/usr/bin/env sh`)
    và `docker.exe` trong cùng `resources\\bin\\`. Phải luôn loại bỏ script không đuôi / shebang POSIX khỏi danh sách
    ứng viên, tự tìm `docker.exe` kể cả khi `shutil.which("docker")` trả về shim không đuôi hoặc `PATHEXT` hỏng,
    và tự chuyển sang ứng viên kế tiếp nếu `subprocess.run` gặp `[WinError 193]` / `ENOEXEC`.
    """
    import subprocess
    from types import SimpleNamespace
    import tomtat.proxy_sync as ps
    import tomtat.services.proxy_account_service as pas

    bin_dir = tmp_path / "docker_bin"
    bin_dir.mkdir()
    docker_shim = bin_dir / "docker"
    docker_shim.write_bytes(b"#!/usr/bin/env sh\nexec docker.exe \"$@\"\n")
    docker_sh = bin_dir / "docker.sh"
    docker_sh.write_bytes(b"#!/bin/sh\necho hi\n")
    shebang_exe = bin_dir / "fake_shebang.exe"
    shebang_exe.write_bytes(b"#!/usr/bin/env bash\necho nope\n")
    docker_exe = bin_dir / "docker.exe"
    docker_exe.write_bytes(b"MZ\x90\x00")
    docker_cmd = bin_dir / "docker.cmd"
    docker_cmd.write_text("@echo off\r\necho ok\r\n", encoding="ascii")

    # 1. Xác thực kiểm tra đường dẫn thực thi hợp lệ trên Windows vs POSIX
    assert ps._is_valid_docker_executable_path(docker_shim, is_windows=True) is False
    assert ps._is_valid_docker_executable_path(docker_sh, is_windows=True) is False
    assert ps._is_valid_docker_executable_path(shebang_exe, is_windows=True) is False
    assert ps._is_valid_docker_executable_path(docker_exe, is_windows=True) is True
    assert ps._is_valid_docker_executable_path(docker_cmd, is_windows=True) is True
    assert ps._is_valid_docker_executable_path(docker_shim, is_windows=False) is True

    # 2. Giả lập môi trường Windows khi shutil.which("docker") trả về shim không đuôi và PATHEXT hỏng
    empty_prog = tmp_path / "empty_prog"
    empty_prog.mkdir()
    monkeypatch.setattr(ps.os, "name", "nt", raising=False)
    monkeypatch.setenv("ProgramFiles", str(empty_prog))
    monkeypatch.setenv("ProgramW6432", str(empty_prog))
    monkeypatch.setenv("LocalAppData", str(empty_prog))
    monkeypatch.setenv("PATH", str(bin_dir))

    def _broken_which(name: str):
        if name == "docker":
            return str(docker_shim)
        return None

    monkeypatch.setattr(ps.shutil, "which", _broken_which)
    resolved_ps = ps._find_docker_executable()
    resolved_pas = pas.find_docker_executable()
    assert resolved_ps is not None and resolved_ps.lower().endswith("docker.exe")
    assert Path(resolved_ps) == docker_exe
    assert resolved_pas == resolved_ps
    cands = ps.iter_docker_executables()
    assert str(docker_shim) not in cands
    assert str(docker_exe) in cands

    # 2b. Ngay cả khi PATH rỗng nhưng shutil.which("docker") trỏ vào shim không đuôi, vẫn tìm ra anh em docker.exe
    monkeypatch.setenv("PATH", "")
    assert Path(ps._find_docker_executable() or "") == docker_exe

    # 3. Tự động fallback sang ứng viên kế tiếp khi ứng viên đầu dính WinError 193
    bad_exe = str(tmp_path / "bad_docker.exe")
    good_exe = str(docker_exe)

    def _make_winerror_193():
        exc = OSError(8, "%1 is not a valid Win32 application")
        exc.winerror = 193
        return exc

    monkeypatch.setattr(ps, "iter_docker_executables", lambda: [bad_exe, good_exe])
    monkeypatch.setattr(pas, "iter_docker_executables", lambda: [bad_exe, good_exe])

    seen_proxy: list[list[str]] = []

    def _fake_run_proxy(cmd, **_kwargs):
        seen_proxy.append(list(cmd))
        if cmd[0] == bad_exe:
            raise _make_winerror_193()
        return SimpleNamespace(returncode=0, stdout="ok-proxy", stderr="")

    monkeypatch.setattr(ps.subprocess, "run", _fake_run_proxy)
    rc_p, out_p, err_p = ps._default_proxy_docker_runner(["image", "inspect", "gemini-web-to-api:10m"])
    assert (rc_p, out_p, err_p) == (0, "ok-proxy", "")
    assert [c[0] for c in seen_proxy] == [bad_exe, good_exe]

    seen_svc: list[list[str]] = []

    def _fake_run_svc(cmd, **_kwargs):
        seen_svc.append(list(cmd))
        if cmd[0] == bad_exe:
            raise _make_winerror_193()
        return SimpleNamespace(returncode=0, stdout="ok-svc", stderr="")

    monkeypatch.setattr(pas.subprocess, "run", _fake_run_svc)
    rc_s, out_s, err_s = pas._default_docker_runner(["info"])
    assert (rc_s, out_s, err_s) == (0, "ok-svc", "")
    assert [c[0] for c in seen_svc] == [bad_exe, good_exe]

    # 4. ensure_proxy_docker_image_built (nhánh gọi subprocess.run thật) fallback khi build dính WinError 193
    pdir = tmp_path / "proxy_build_150"
    (pdir / "src").mkdir(parents=True)
    (pdir / "src" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (pdir / "src" / "main.go").write_text("package main\n", encoding="utf-8")

    def _fake_inspect_missing(args, **_kwargs):
        if args[:2] == ["image", "inspect"]:
            return 1, "", "Error: No such image: gemini-web-to-api:10m"
        return 0, "", ""

    build_calls: list[list[str]] = []

    def _fake_build_run_fallback(cmd, **_kwargs):
        build_calls.append(list(cmd))
        if cmd[0] == bad_exe:
            raise _make_winerror_193()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ps.subprocess, "run", _fake_build_run_fallback)
    rc_b = ps.ensure_proxy_docker_image_built(pdir, docker_runner=_fake_inspect_missing)
    assert rc_b == 0
    assert [c[0] for c in build_calls] == [bad_exe, good_exe]
    assert build_calls[1][1] == "build"

    # 4b. Nếu mọi ứng viên đều dính WinError 193, trả về rc=1 gọn gàng kèm [LOI] (không văng traceback)
    def _fake_build_all_fail(_cmd, **_kwargs):
        raise _make_winerror_193()

    monkeypatch.setattr(ps.subprocess, "run", _fake_build_all_fail)
    capsys.readouterr()
    rc_fail = ps.ensure_proxy_docker_image_built(pdir, docker_runner=_fake_inspect_missing)
    out_fail = capsys.readouterr().out
    assert rc_fail == 1
    assert "[LOI] Khong chay duoc lenh 'docker build'" in out_fail

    # 5. Hợp đồng tĩnh start_proxy.bat: ưu tiên `where docker.exe` trước `where docker`, thuần ASCII + CRLF
    start_bat_raw = (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_bytes()
    assert b"\r\n" in start_bat_raw
    assert b"\n" not in start_bat_raw.replace(b"\r\n", b"")
    start_bat_txt = start_bat_raw.decode("ascii")
    idx_exe = start_bat_txt.find("where docker.exe >nul 2>&1")
    idx_plain = start_bat_txt.find("where docker >nul 2>&1")
    assert idx_exe != -1 and idx_plain != -1 and idx_exe < idx_plain














