"""Bộ test tự động cho nhà cung cấp OpenAI-Compatible (gemini-web-to-api)."""
from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from tomtat import STYLES
from tomtat.cli import build_parser, cmd_process
from tomtat.config import (
    Config,
    clamp_workers,
    get_llm_provider,
    get_openai_compat_config,
    get_pool_scaling,
    load_config,
    save_local_config_override,
)
from tomtat.llm import (
    LLMCancelledError,
    LLMError,
    OpenAICompatClient,
    bind_cancel_event,
    bind_model_override,
    get_configured_models,
    get_provider_summary,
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
from tomtat.prompts import ABSTRACT_SCHEMA, LABEL_SCHEMA
from tomtat.services import FileService, batch_service
from tomtat.web import create_app


class _FakeResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
        self.content = self.text.encode("utf-8")
        self.headers = headers or {}

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _make_proxy_cfg(tmp_path: Path, **oc_overrides) -> Config:
    base = load_config()
    cfg = Config(copy.deepcopy(dict(base)))
    cfg.root = tmp_path
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(base.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg["llm"] = {"provider": "openai_compat"}
    oc = copy.deepcopy(cfg.get("openai_compat") or {})
    oc.update({
        "base_url": "http://127.0.0.1:4981/openai/v1",
        "api_key": "",
        "model": "gemini-4-neon",
        "fallback_models": [],
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 2,
        "strict_model": True,
        "max_workers": 1,
    })
    oc.update(oc_overrides)
    cfg["openai_compat"] = oc
    return cfg


def test_config_provider_defaults_and_scaling(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, max_workers=1)
    assert get_llm_provider(cfg) == "openai_compat"
    assert cfg.validate(raise_on_error=False) == []

    scaling = get_pool_scaling(cfg, api_keys=["k1"] * 15)
    assert scaling["provider"] == "openai_compat"
    assert scaling["max_workers"] == 1
    assert scaling["recommended_workers"] == 1
    assert clamp_workers(3, cfg, api_keys=["k1"] * 15) == 1

    # Danh sách model và RPD status tách biệt hoàn toàn với Gemini AI Studio
    assert get_configured_models(cfg) == ["gemini-4-neon"]
    assert get_rpd_status(cfg, api_keys=["k1"] * 15) == []

    # Chuyển về gemini vẫn hoạt động y nguyên
    cfg["llm"] = {"provider": "gemini"}
    assert get_llm_provider(cfg) == "gemini"
    assert "gemini-4-hydrogen" in get_configured_models(cfg)


def test_detect_model_downgrade_handles_aliases_and_strict_models():
    # Khớp chính xác
    assert _detect_model_downgrade("gemini-4-neon", "gemini-4-neon") == (False, "")
    # gemini-auto là bộ định tuyến tự động -> không báo tụt cấp
    assert _detect_model_downgrade("gemini-auto", "gemini-3.6-flash") == (False, "")
    # Alias gemini-pro phân giải sang bản Pro thật (vd Neon / 3.1-pro) -> hợp lệ
    assert _detect_model_downgrade("gemini-pro", "gemini-4-neon")[0] is False
    assert _detect_model_downgrade("gemini-advanced", "gemini-3.1-pro")[0] is False
    # Alias gemini-pro bị tụt xuống Flash / Lite / Mini / Nano -> phát hiện hạ cấp
    assert _detect_model_downgrade("gemini-pro", "gemini-3.6-flash")[0] is True
    assert _detect_model_downgrade("gemini-pro", "gemini-3.5-flash-lite")[0] is True
    assert _detect_model_downgrade("gemini-pro", "gemini-3-mini")[0] is True
    assert _detect_model_downgrade("gemini-pro", "gemini-2.0-nano")[0] is True
    # Model phiên bản cụ thể bị đổi sang model khác -> phát hiện hạ cấp
    assert _detect_model_downgrade("gemini-4-neon", "gemini-3.6-flash")[0] is True


def test_json_extraction_and_schema_normalization():
    raw = (
        "Dưới đây là kết quả phân tích [cite: 1]:\n"
        "```json\n"
        '{"abstract": "Dòng 1\nDòng 2.", "note": "Đã rút gọn."}\n'
        "```\n"
        "Hy vọng hữu ích!"
    )
    parsed = _try_parse_json_dict(raw)
    assert parsed is not None
    validated, err = _validate_and_normalize_schema(parsed, ABSTRACT_SCHEMA)
    assert err is None
    assert validated is not None
    assert validated["abstract"] == "Dòng 1\nDòng 2."

    # Kiểm tra chuẩn hóa chữ hoa/thường cho enum STYLES
    lbl_obj = {
        "label": "BÁO CHÍ - CÔNG LUẬN",
        "per_doc": [{"doc": 1, "label": "Báo chí - công luận", "reason": "Tin tức"}],
        "confidence": "CAO",
        "reason": "Tin bài thời sự.",
    }
    norm, err2 = _validate_and_normalize_schema(lbl_obj, LABEL_SCHEMA)
    assert err2 is None
    assert norm["label"] == "báo chí - công luận"
    assert norm["per_doc"][0]["label"] == "báo chí - công luận"
    assert norm["confidence"] == "cao"

    # Enum sai hẳn -> bị từ chối
    bad_obj = dict(lbl_obj, label="tiểu thuyết")
    _, err3 = _validate_and_normalize_schema(bad_obj, LABEL_SCHEMA)
    assert err3 is not None and "không thuộc danh sách" in err3


def test_openai_compat_client_success_payload_and_logging(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, api_key="secret-token-999")
    client = OpenAICompatClient(cfg)
    captured: list[dict] = []

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        captured.append({"url": url, "headers": headers, "payload": payload, "timeout_s": timeout_s})
        return _FakeResp(
            200,
            {
                "id": "chatcmpl-1",
                "model": "gemini-4-neon",
                "requested_model": "gemini-4-neon",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"abstract": "Tóm tắt chuẩn.", "note": "OK"}, ensure_ascii=False),
                            "reasoning_content": "Đang phân tích văn bản gốc...",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]
    log_dir = tmp_path / "logs"
    res = client.generate_json("abstract", "Sys rules", "User text", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=1)

    assert res.data["abstract"] == "Tóm tắt chuẩn."
    assert res.model == "gemini-4-neon"
    assert res.usage["total_input_tokens"] == 120
    assert res.usage["total_output_tokens"] == 40

    assert len(captured) == 1
    req_call = captured[0]
    assert req_call["url"] == "http://127.0.0.1:4981/openai/v1/chat/completions"
    assert req_call["headers"]["Authorization"] == "Bearer secret-token-999"
    assert req_call["payload"]["model"] == "gemini-4-neon"
    assert req_call["payload"]["reasoning_effort"] == "medium"
    assert req_call["payload"]["response_format"]["type"] == "json_schema"
    assert req_call["payload"]["stream"] is False
    assert "temperature" not in req_call["payload"]
    assert "max_tokens" not in req_call["payload"]

    # Kiểm tra file log tương thích modals.js, ẩn api_key, và không lọt vào RPD Google AI Studio
    log_files = list(log_dir.glob("*.json"))
    assert len(log_files) == 1
    raw_log = log_files[0].read_text(encoding="utf-8")
    assert "secret-token-999" not in raw_log
    rec = json.loads(raw_log)
    assert rec["provider"] == "openai_compat"
    assert rec["status"] == "completed"
    assert rec["in_progress"] is False
    assert rec["parsed_ok"] is True
    assert rec["reasoning_text"] == "Đang phân tích văn bản gốc..."
    assert _classify_log_rpd_entry(rec) is None

    # Kiểm tra FileService.get_file_logs trả đầy đủ reasoning_text cho hộp thoại Xem log AI
    ws_dir = tmp_path / "work" / "S_DEMO" / "logs"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / log_files[0].name).write_text(raw_log, encoding="utf-8")
    logs_resp = FileService(cfg).get_file_logs("S_DEMO")
    assert len(logs_resp["logs"]) == 1
    assert logs_resp["logs"][0]["reasoning_text"] == "Đang phân tích văn bản gốc..."
    assert logs_resp["logs"][0]["requested_model"] == "gemini-4-neon"


def test_openai_compat_client_repairs_invalid_json_on_retry(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, max_retries=2)
    client = OpenAICompatClient(cfg)
    calls: list[dict] = []
    replies = [
        _FakeResp(
            200,
            {
                "model": "gemini-4-neon",
                "requested_model": "gemini-4-neon",
                "choices": [{"message": {"content": "Xin lỗi, tôi không trả về JSON được."}}],
            },
        ),
        _FakeResp(
            200,
            {
                "model": "gemini-4-neon",
                "requested_model": "gemini-4-neon",
                "choices": [{"message": {"content": '{"abstract": "Đã sửa JSON.", "note": "OK"}'}}],
            },
        ),
    ]

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        calls.append(payload)
        return replies[len(calls) - 1]

    client._http_post = fake_post  # type: ignore[method-assign]
    res = client.generate_json("abstract", "Sys", "Prompt gốc", ABSTRACT_SCHEMA)
    assert res.data["abstract"] == "Đã sửa JSON."
    assert len(calls) == 2
    assert "LƯU Ý SỬA ĐỊNH DẠNG JSON" in calls[1]["messages"][-1]["content"]


def test_openai_compat_client_strict_model_blocks_silent_downgrade(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, model="gemini-4-neon", strict_model=True, max_retries=0)
    client = OpenAICompatClient(cfg)

    def downgraded_post(url, *, headers, payload, timeout_s, cancel_ev):
        return _FakeResp(
            200,
            {
                "model": "gemini-3.6-flash",
                "requested_model": "gemini-4-neon",
                "choices": [{"message": {"content": '{"abstract": "Nội dung.", "note": "OK"}'}}],
            },
        )

    client._http_post = downgraded_post  # type: ignore[method-assign]
    with pytest.raises(LLMError) as exc_info:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "hạ cấp âm thầm" in str(exc_info.value)

    # Tắt strict_model -> vẫn chấp nhận và trả model thực tế
    cfg["openai_compat"]["strict_model"] = False
    res = client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert res.model == "gemini-3.6-flash"
    assert res.data["abstract"] == "Nội dung."


def test_openai_compat_client_error_handling_and_cancellation(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, max_retries=1)
    client = OpenAICompatClient(cfg)

    # 1. Cookie hết hạn (HTTP 503 no Gemini models available) -> dừng ngay, không retry
    call_count = 0

    def expired_503(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal call_count
        call_count += 1
        return _FakeResp(
            503,
            {"error": {"message": "no Gemini models available; refresh the authenticated session"}},
        )

    client._http_post = expired_503  # type: ignore[method-assign]
    with pytest.raises(LLMError) as exc_503:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert call_count == 1
    assert "Cookie Gemini Web" in str(exc_503.value)
    assert batch_service._is_unrecoverable_batch_error(str(exc_503.value)) is True

    # 2. Proxy không kết nối được -> lỗi unrecoverable rõ ràng
    def conn_err(url, *, headers, payload, timeout_s, cancel_ev):
        raise requests.ConnectionError("Connection refused")

    client._http_post = conn_err  # type: ignore[method-assign]
    with pytest.raises(LLMError) as exc_conn:
        client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)
    assert "Không kết nối được tới máy chủ OpenAI-compatible" in str(exc_conn.value)
    assert batch_service._is_unrecoverable_batch_error(str(exc_conn.value)) is True

    # 3. Hủy giữa chừng bằng cancel_ev
    cancel_ev = threading.Event()
    cancel_ev.set()
    with bind_cancel_event(cancel_ev):
        with pytest.raises(LLMCancelledError):
            client.generate_json("abstract", "Sys", "Prompt", ABSTRACT_SCHEMA)


def test_openai_compat_pacing_and_model_override(tmp_path: Path):
    cfg = _make_proxy_cfg(tmp_path, min_interval_s=0.06, jitter_s=[0.0, 0.0])
    client = OpenAICompatClient(cfg)
    timestamps: list[float] = []
    seen_models: list[str] = []

    def ok_post(url, *, headers, payload, timeout_s, cancel_ev):
        timestamps.append(time.monotonic())
        seen_models.append(payload["model"])
        return _FakeResp(
            200,
            {
                "model": payload["model"],
                "requested_model": payload["model"],
                "choices": [{"message": {"content": '{"abstract": "OK.", "note": "OK"}'}}],
            },
        )

    client._http_post = ok_post  # type: ignore[method-assign]
    with bind_model_override("gemini-3.1-pro"):
        r1 = client.generate_json("abstract", "Sys", "P1", ABSTRACT_SCHEMA)
        r2 = client.generate_json("abstract", "Sys", "P2", ABSTRACT_SCHEMA)
    assert r1.model == "gemini-3.1-pro"
    assert r2.model == "gemini-3.1-pro"
    assert seen_models == ["gemini-3.1-pro", "gemini-3.1-pro"]
    assert timestamps[1] - timestamps[0] >= 0.045


def test_make_client_switches_hot_without_api_keys(tmp_path: Path, monkeypatch):
    batch_service.reset_cached_client()
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [])

    cfg = _make_proxy_cfg(tmp_path)
    c1 = batch_service.make_client(cfg, force_mock=False)
    assert isinstance(c1, OpenAICompatClient)

    # Đổi lại gemini khi không có key -> báo lỗi thiếu GEMINI_API_KEY
    cfg["llm"] = {"provider": "gemini"}
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        batch_service.make_client(cfg, force_mock=False)

    # Có key -> chuyển nóng sang GeminiClient
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: ["AIzaFakeKey1234567890"])
    c2 = batch_service.make_client(cfg, force_mock=False)
    assert type(c2).__name__ == "GeminiClient"
    batch_service.reset_cached_client()


def test_probe_openai_compat_online_and_offline(tmp_path: Path, monkeypatch):
    cfg = _make_proxy_cfg(tmp_path, model="gemini-4-neon")

    def fake_get(self, url, **kwargs):
        assert url == "http://127.0.0.1:4981/openai/v1/models"
        return _FakeResp(
            200,
            {
                "data": [
                    {"id": "gemini-4-neon"},
                    {"id": "gemini-3.6-flash"},
                    {"id": "gemini-code-complex-work"},
                ]
            },
        )

    monkeypatch.setattr(requests.Session, "get", fake_get)
    res = probe_openai_compat(cfg)
    assert res["ok"] is True
    assert res["reachable"] is True
    assert res["model_matched"] is True
    assert res["remote_models"] == ["gemini-4-neon", "gemini-3.6-flash"]
    assert res["hidden_models"] == ["gemini-code-complex-work"]

    def fake_get_down(self, url, **kwargs):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(requests.Session, "get", fake_get_down)
    res_down = probe_openai_compat(cfg)
    assert res_down["ok"] is False
    assert res_down["reachable"] is False
    assert "Không kết nối được" in res_down["error"]


def test_web_api_provider_switch_and_status(tmp_path: Path, monkeypatch):
    # Sao chép config.yaml vào tmp_path để thử lưu config.local.yaml sạch sẽ
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = load_config(root=tmp_path)
    cfg["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")

    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [])
    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _cfg, timeout_s=5.0: {
            "ok": True,
            "reachable": True,
            "base_url": get_openai_compat_config(_cfg)["base_url"],
            "configured_model": get_openai_compat_config(_cfg)["model"],
            "model_matched": True,
            "remote_models": ["gemini-4-neon", "gemini-3.6-flash"],
            "status_code": 200,
            "latency_ms": 18,
            "error": "",
        },
    )

    app = create_app(cfg, mock=False)
    tc = app.test_client()

    # Mặc định là gemini
    r0 = tc.get("/api/files")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["llm_provider"] == "gemini"
    assert d0["has_api_key"] is False

    # Chuyển nhanh sang openai_compat và đặt model cứng gemini-4-neon
    r1 = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "probe": True,
            "openai_compat": {
                "base_url": "http://127.0.0.1:4981/openai/v1",
                "model": "gemini-4-neon",
                "strict_model": True,
                "min_interval_s": 10,
                "max_workers": 1,
            },
        },
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["ok"] is True
    assert d1["llm_provider"] == "openai_compat"
    assert d1["provider_info"]["primary_model"] == "gemini-4-neon"
    assert d1["provider_info"]["strict_model"] is True
    assert d1["probe"]["ok"] is True
    assert (tmp_path / "config.local.yaml").exists()

    # /api/files phản ánh ngay provider mới mà không cần restart, has_api_key=True
    r2 = tc.get("/api/files")
    d2 = r2.get_json()
    assert d2["llm_provider"] == "openai_compat"
    assert d2["has_api_key"] is True
    assert d2["primary_model"] == "gemini-4-neon"
    assert d2["configured_models"] == ["gemini-4-neon"]
    assert d2["rpd_status"] == []
    assert d2["pool_scaling"]["max_workers"] == 1

    # /api/provider/status?check=1 trả về danh sách remote_models
    r3 = tc.get("/api/provider/status?check=1")
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["probe"]["remote_models"] == ["gemini-4-neon", "gemini-3.6-flash"]

    # Chặn đổi nguồn AI khi đang có batch chạy (HTTP 409)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr.is_active = True
    try:
        r_busy = tc.post("/api/provider/config", json={"provider": "gemini"})
        assert r_busy.status_code == 409
    finally:
        mgr.is_active = False

    # Đổi ngược về gemini
    r4 = tc.post("/api/provider/config", json={"provider": "gemini"})
    assert r4.status_code == 200
    assert r4.get_json()["llm_provider"] == "gemini"


def test_cli_accepts_provider_flag(tmp_path: Path):
    parser = build_parser()
    args_proc = parser.parse_args(["process", "--provider", "openai_compat", "--mock"])
    assert args_proc.provider == "openai_compat"
    args_rev = parser.parse_args(["review", "--provider", "openai_compat", "--no-browser"])
    assert args_rev.provider == "openai_compat"


def test_bug_078_pytest_isolated_from_repo_config_local_yaml(tmp_path: Path):
    """BUG-078: File cá nhân config.local.yaml ở gốc repo (vd provider: openai_compat)
    tuyệt đối không được rò vào load_config() khi chạy pytest, trong khi root=tmp_path vẫn nạp bình thường."""
    # 1. load_config() mặc định ở gốc repo phải luôn giữ nguyên mặc định của config.yaml ('gemini')
    repo_cfg = load_config()
    assert get_llm_provider(repo_cfg) == "gemini"
    assert "gemini-4-hydrogen" in get_configured_models(repo_cfg)

    # 2. load_config(root=tmp_path) vẫn nạp tmp_path/config.local.yaml bình thường
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    save_local_config_override(tmp_path, {"llm": {"provider": "openai_compat"}, "openai_compat": {"model": "gemini-deeper-analysis"}})
    local_cfg = load_config(root=tmp_path)
    assert get_llm_provider(local_cfg) == "openai_compat"
    assert get_configured_models(local_cfg) == ["gemini-deeper-analysis"]


def test_bug_079_proxy_context_deadline_steps_down_effort_and_disables_response_format(tmp_path: Path):
    """BUG-079 (cập nhật chủ đích bởi BUG-081): Khi proxy trả HTTP 500 `context deadline exceeded`
    (hoặc `gemini stream stalled`), OpenAICompatClient phải nhận diện đúng lỗi quá hạn, GIỮ NGUYÊN
    `reasoning_effort` để bảo toàn chất lượng (BUG-081, không hạ xuống `low`), tắt `response_format`
    phía proxy (chèn schema JSON gọn cuối prompt) và ghi log đầy đủ không kẹt `in_progress`."""
    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        use_response_format=True,
        max_retries=2,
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
    # Lượt 1: dùng nguyên cấu hình high + response_format
    assert captured[0]["reasoning_effort"] == "high"
    assert captured[0]["response_format"]["type"] == "json_schema"
    # Lượt 2: GIỮ NGUYÊN high (BUG-081), bỏ response_format phía proxy và chèn schema gọn cuối prompt
    assert captured[1]["reasoning_effort"] == "high"
    assert "response_format" not in captured[1]
    user_msg_2 = captured[1]["messages"][-1]["content"]
    assert user_msg_2.startswith("Văn bản gốc mẫu")
    assert "ĐỊNH DẠNG ĐẦU RA JSON" in user_msg_2
    assert '"abstract"' in user_msg_2
    # Lượt 3: vẫn GIỮ NGUYÊN high và thành công
    assert captured[2]["reasoning_effort"] == "high"
    assert "response_format" not in captured[2]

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
    assert "tắt response_format" in rec1["error"]
    assert "→" not in rec1["error"]
    assert rec2["in_progress"] is False
    assert rec2["action"] == "retry_deadline_exceeded"
    assert rec2["reasoning_effort"] == "high"
    assert "→" not in rec2["error"]
    assert rec3["status"] == "completed"
    assert rec3["reasoning_effort"] == "high"
    assert rec3["use_response_format"] is False


def test_bug_079_client_read_timeout_does_not_crash_with_nameerror_and_retries_cleanly(tmp_path: Path):
    """BUG-079 (cập nhật chủ đích bởi BUG-081): Khi client gặp `requests.ReadTimeout`, `requests.ConnectTimeout`
    hoặc ngoại lệ timeout tổng quát, tuyệt đối không được văng `NameError: name '_status_of' is not defined`
    hay để log kẹt `in_progress=True`; phải đóng log sạch, giữ nguyên `reasoning_effort`, tắt
    `response_format` phía proxy và thử lại thành công."""
    cfg = _make_proxy_cfg(
        tmp_path,
        model="gemini-deeper-analysis",
        use_response_format=True,
        max_retries=2,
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

    repo_root = Path(__file__).resolve().parents[1]
    repo_cfg = load_config()
    oc_default = get_openai_compat_config({})
    oc_repo = get_openai_compat_config(repo_cfg)
    assert oc_default["timeout_s"] == 630.0
    assert oc_repo["timeout_s"] == 630.0
    assert oc_repo["timeout_s"] > 300.0

    ex_path = repo_root / "config.local.gemini-web.example.yaml"
    ex_data = yaml.safe_load(ex_path.read_text(encoding="utf-8"))
    assert ex_data["openai_compat"]["use_response_format"] is False
    assert float(ex_data["openai_compat"]["timeout_s"]) >= 630.0

    cfg = _make_proxy_cfg(tmp_path, use_response_format=False, reasoning_effort={"abstract": "medium"})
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
        use_response_format=True,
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
    assert captured[0]["response_format"]["type"] == "json_schema"
    # Lượt 2: GIỮ NGUYÊN medium (BUG-081), tắt response_format và dùng khung biên tập trung lập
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
    modals_src = (Path(__file__).resolve().parents[1] / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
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
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = load_config(root=tmp_path)
    cfg["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")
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
    prov_js = (Path(__file__).resolve().parents[1] / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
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
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")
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

    repo_root = Path(__file__).resolve().parents[1]
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    modals_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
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


def test_multi_endpoint_config_scaling_and_probe(tmp_path: Path, monkeypatch):
    """Hỗ trợ nhiều endpoint Proxy (`base_urls`) độc lập cho nhiều tài khoản Google Web."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[f"{ep1}/", ep2, ep1],
        model="gemini-deeper-analysis",
        max_workers=2,
    )
    oc = get_openai_compat_config(cfg)
    assert oc["base_urls"] == [ep1, ep2]
    assert oc["base_url"] == ep1
    assert cfg.validate(raise_on_error=False) == []

    summary = get_provider_summary(cfg)
    assert summary["base_urls"] == [ep1, ep2]
    assert summary["endpoint_count"] == 2

    scaling = get_pool_scaling(cfg, api_keys=[])
    assert scaling["provider"] == "openai_compat"
    assert scaling["endpoint_count"] == 2
    assert scaling["max_workers"] == 2
    assert scaling["recommended_workers"] == 2
    assert scaling["concurrency_options"] == [1, 2]
    assert clamp_workers(3, cfg, api_keys=[]) == 2

    # Validate báo lỗi nếu có URL không hợp lệ trong base_urls
    bad_cfg = _make_proxy_cfg(tmp_path, base_urls=[ep1, "ftp://127.0.0.1:4982/openai/v1"])
    assert any("base_url" in e for e in bad_cfg.validate(raise_on_error=False))

    # 1. Cả 2 endpoint online
    def fake_get_both_ok(self, url, **kwargs):
        return _FakeResp(200, {"data": [{"id": "gemini-deeper-analysis"}, {"id": "gemini-everyday-help"}]})

    monkeypatch.setattr(requests.Session, "get", fake_get_both_ok)
    p_all = probe_openai_compat(cfg)
    assert p_all["ok"] is True
    assert p_all["all_ok"] is True
    assert p_all["healthy_endpoints"] == 2
    assert p_all["total_endpoints"] == 2
    assert p_all["model_matched"] is True
    assert len(p_all["endpoints"]) == 2
    assert p_all["partial_warning"] == ""

    # 2. 1 online, 1 offline -> vẫn ok=True (partial), all_ok=False, có partial_warning rõ ràng
    def fake_get_partial(self, url, **kwargs):
        if ":4982/" in url:
            raise requests.ConnectionError("refused 4982")
        return _FakeResp(200, {"data": [{"id": "gemini-deeper-analysis"}]})

    monkeypatch.setattr(requests.Session, "get", fake_get_partial)
    p_part = probe_openai_compat(cfg)
    assert p_part["ok"] is True
    assert p_part["all_ok"] is False
    assert p_part["healthy_endpoints"] == 1
    assert p_part["total_endpoints"] == 2
    assert "1/2 tài khoản Proxy lỗi" in p_part["partial_warning"]

    # 3. Cả 2 offline -> ok=False
    def fake_get_none(self, url, **kwargs):
        raise requests.ConnectionError("all refused")

    monkeypatch.setattr(requests.Session, "get", fake_get_none)
    p_none = probe_openai_compat(cfg)
    assert p_none["ok"] is False
    assert p_none["healthy_endpoints"] == 0
    assert "4981" in p_none["error"] and "4982" in p_none["error"]


def test_multi_endpoint_parallel_dispatch_and_per_account_isolation(tmp_path: Path):
    """2 luồng gọi đồng thời vào 2 tài khoản Proxy (:4981 & :4982) chạy song song thật sự (max_concurrent=2),
    nhưng mỗi tài khoản chỉ nhận tối đa 1 request cùng lúc (per_ep_max_concurrent=1) và ghi rõ key_label riêng."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        max_workers=2,
        min_interval_s=0.04,
        jitter_s=[0.0, 0.0],
    )
    client = OpenAICompatClient(cfg)

    state_lock = threading.Lock()
    active_total = 0
    max_active_total = 0
    active_by_ep: dict[str, int] = {}
    max_by_ep: dict[str, int] = {}
    both_entered = threading.Barrier(2, timeout=2.0)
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
            # Đợi cả 2 luồng cùng đang nằm trong HTTP POST song song (chứng minh chạy song song thật sự)
            both_entered.wait()
            time.sleep(0.03)
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({"abstract": f"OK from {ep_key}", "note": "OK"}),
                                "reasoning_content": "Thinking cleanly...",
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
    log_dir = tmp_path / "logs_parallel"

    def worker(idx: int):
        try:
            r = client.generate_json("abstract", "Sys", f"Prompt {idx}", ABSTRACT_SCHEMA, log_dir=log_dir, attempt=idx)
            results.append(r)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors
    assert len(results) == 2
    assert max_active_total == 2
    assert set(urls_called) == {ep1, ep2}
    assert max_by_ep[ep1] == 1
    assert max_by_ep[ep2] == 1

    log_labels = {json.loads(p.read_text(encoding="utf-8"))["key_label"] for p in log_dir.glob("*.json")}
    assert log_labels == {"Proxy (127.0.0.1:4981)", "Proxy (127.0.0.1:4982)"}


def test_multi_endpoint_quarantine_failover_and_stop_when_all_exhausted(tmp_path: Path):
    """Khi 1 trong 2 tài khoản Proxy hết Thinking (require_reasoning=true), bị hạ cấp (strict_model=true)
    hoặc hết cookie, hệ thống phải tự cách ly tài khoản lỗi và chuyển mượt sang tài khoản khỏe còn lại;
    chỉ dừng báo lỗi khóa chất lượng khi CẢ 2 tài khoản đều cạn."""
    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    cfg = _make_proxy_cfg(
        tmp_path,
        base_url=ep1,
        base_urls=[ep1, ep2],
        model="gemini-deeper-analysis",
        require_reasoning=True,
        strict_model=True,
        max_retries=1,
        max_workers=2,
    )
    client = OpenAICompatClient(cfg)

    ep1_calls = 0
    ep2_calls = 0
    ep2_healthy = True

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        nonlocal ep1_calls, ep2_calls
        if ":4981/" in url:
            ep1_calls += 1
            # Tài khoản 1 mất Thinking hoàn toàn
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [{"message": {"content": '{"abstract": "Mất thinking.", "note": "OK"}'}}],
                },
            )
        ep2_calls += 1
        if ep2_healthy:
            return _FakeResp(
                200,
                {
                    "model": "gemini-deeper-analysis",
                    "requested_model": "gemini-deeper-analysis",
                    "choices": [
                        {
                            "message": {
                                "content": '{"abstract": "Bản chuẩn từ tài khoản 2.", "note": "OK"}',
                                "reasoning_content": "Deep analysis on account 2...",
                            }
                        }
                    ],
                },
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-deeper-analysis",
                "requested_model": "gemini-deeper-analysis",
                "choices": [{"message": {"content": '{"abstract": "TK2 cũng mất thinking.", "note": "OK"}'}}],
            },
        )

    client._http_post = fake_post  # type: ignore[method-assign]

    # Lượt 1: thử EP1 (2 lần do max_retries=1) -> cách ly EP1 -> tự chuyển sang EP2 thành công!
    r1 = client.generate_json("abstract", "Sys", "P1", ABSTRACT_SCHEMA)
    assert r1.data["abstract"] == "Bản chuẩn từ tài khoản 2."
    assert ep1_calls == 2
    assert ep2_calls == 1
    st_after_1 = client.get_endpoints_status()
    assert st_after_1[0]["disabled"] is True and st_after_1[0]["disabled_kind"] == "missing_reasoning"
    assert st_after_1[1]["disabled"] is False

    # Lượt 2: EP1 đang bị cách ly -> gọi thẳng EP2 (không tốn thêm lượt vào EP1)
    r2 = client.generate_json("abstract", "Sys", "P2", ABSTRACT_SCHEMA)
    assert r2.data["abstract"] == "Bản chuẩn từ tài khoản 2."
    assert ep1_calls == 2
    assert ep2_calls == 2

    # Lượt 3: EP2 cũng mất Thinking -> cả 2 bị cách ly -> ném LLMError có require_reasoning=true để BatchManager dừng batch
    ep2_healthy = False
    with pytest.raises(LLMError) as exc_both:
        client.generate_json("abstract", "Sys", "P3", ABSTRACT_SCHEMA)
    assert "require_reasoning=true" in str(exc_both.value)
    assert batch_service._is_proxy_quality_stop_error(str(exc_both.value)) is True
    assert client.has_any_healthy_endpoint() is False

    # Khi reset_endpoint_health (vd bấm Kiểm tra Proxy hoặc bắt đầu batch mới) -> mở khóa lại
    client.reset_endpoint_health([ep2])
    ep2_healthy = True
    r4 = client.generate_json("abstract", "Sys", "P4", ABSTRACT_SCHEMA)
    assert r4.data["abstract"] == "Bản chuẩn từ tài khoản 2."


def test_multi_endpoint_web_api_and_ui_contract(tmp_path: Path, monkeypatch):
    """Web API `/api/provider/config` và `/api/provider/status` lưu & trả đầy đủ `base_urls`,
    đồng thời kiểm tra hợp đồng giao diện nhiều tài khoản trên `provider.js` và `sidebar.js`."""
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = load_config(root=tmp_path)
    cfg["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")

    ep1 = "http://127.0.0.1:4981/openai/v1"
    ep2 = "http://127.0.0.1:4982/openai/v1"
    monkeypatch.setattr(
        "tomtat.web.routes.system.probe_openai_compat",
        lambda _cfg, timeout_s=5.0: {
            "ok": True,
            "all_ok": True,
            "reachable": True,
            "base_url": ep1,
            "base_urls": [ep1, ep2],
            "configured_model": "gemini-deeper-analysis",
            "model_matched": True,
            "remote_models": ["gemini-deeper-analysis"],
            "latency_ms": 15,
            "error": "",
            "partial_warning": "",
            "healthy_endpoints": 2,
            "total_endpoints": 2,
            "endpoints": [
                {"base_url": ep1, "label": "Proxy (127.0.0.1:4981)", "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 12, "error": ""},
                {"base_url": ep2, "label": "Proxy (127.0.0.1:4982)", "ok": True, "remote_models": ["gemini-deeper-analysis"], "latency_ms": 15, "error": ""},
            ],
        },
    )

    app = create_app(cfg, mock=False)
    tc = app.test_client()

    r_save = tc.post(
        "/api/provider/config",
        json={
            "provider": "openai_compat",
            "probe": True,
            "openai_compat": {
                "base_urls": [ep1, ep2],
                "model": "gemini-deeper-analysis",
                "max_workers": 2,
                "min_interval_s": 15,
            },
        },
    )
    assert r_save.status_code == 200
    d_save = r_save.get_json()
    assert d_save["provider_info"]["base_urls"] == [ep1, ep2]
    assert d_save["provider_info"]["endpoint_count"] == 2
    assert d_save["pool_scaling"]["max_workers"] == 2
    assert d_save["pool_scaling"]["endpoint_count"] == 2
    assert d_save["probe"]["healthy_endpoints"] == 2

    r_stat = tc.get("/api/provider/status?check_proxy=1")
    assert r_stat.status_code == 200
    d_stat = r_stat.get_json()
    assert d_stat["openai_compat"]["base_urls"] == [ep1, ep2]
    assert d_stat["openai_compat"]["max_workers"] == 2

    repo_root = Path(__file__).resolve().parents[1]
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    sidebar_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "base_urls" in prov_js
    assert "<textarea id=\"inp-proxy-base-url\"" in prov_js
    assert "healthy_endpoints" in prov_js
    assert "endpoint_count" in sidebar_js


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
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")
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

    repo_root = Path(__file__).resolve().parents[1]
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
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    save_local_config_override(
        tmp_path,
        {
            "llm": {"provider": "openai_compat"},
            "openai_compat": {"base_url": ep1, "base_urls": [ep1, ep2], "model": "gemini-deeper-analysis"},
        },
    )
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")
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
    repo_root = Path(__file__).resolve().parents[1]
    modals_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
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
    repo_root = Path(__file__).resolve().parents[1]
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    modals_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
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
    go_srv = Path(__file__).resolve().parents[1] / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_service.go"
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
    repo_root = Path(__file__).resolve().parents[1]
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
    repo_root = Path(__file__).resolve().parents[1]
    go_stream = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_stream.go"
    if go_stream.exists():
        st_txt = go_stream.read_text(encoding="utf-8")
        assert "extractThoughtText" in st_txt
        assert "IsStreamStalledError" in st_txt
        assert "seenLabels" in st_txt
        assert "|| len(r.chunk) > 0" not in st_txt

    go_ctrl = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "openai" / "openai_controller.go"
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
    src_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    (tmp_path / "config.yaml").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    cfg_web = load_config(root=tmp_path)
    cfg_web["paths"]["prompts"] = str(Path(__file__).resolve().parents[1] / "prompts")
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
    repo_root = Path(__file__).resolve().parents[1]
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'min="0" max="1800"' in prov_js

    go_stream = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_stream.go"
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

    repo_root = Path(__file__).resolve().parents[1]
    ex_data = yaml.safe_load((repo_root / "config.local.gemini-web.example.yaml").read_text(encoding="utf-8"))
    assert ex_data["openai_compat"]["send_system_as_user"] is True

    go_utils = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "commons" / "utils" / "utils.go"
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
    repo_root = Path(__file__).resolve().parents[1]
    prov_js = (repo_root / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert 'id="inp-proxy-workers" type="number" min="1" max="8"' in prov_js

    start_bat = repo_root / "work" / "gemini-web-proxy" / "start_proxy.bat"
    if start_bat.exists():
        sb = start_bat.read_text(encoding="utf-8")
        assert "proxy4.env" in sb and "cookies4" in sb and '"4984"' in sb
    all_bat = repo_root / "work" / "gemini-web-proxy" / "khoi_dong_all.bat"
    if all_bat.exists():
        ab = all_bat.read_text(encoding="utf-8")
        assert "4983" in ab and "4984" in ab and "proxy4.env" in ab
    ext_dir = repo_root / "work" / "gemini-web-proxy" / "cookie-sync-extension"
    if ext_dir.exists():
        defs = json.loads((ext_dir / "defaults.json").read_text(encoding="utf-8"))
        assert any(e.get("id") == "acc4" and ":4984" in str(e.get("url")) for e in (defs.get("endpoints") or []))
        assert 'value="acc4"' in (ext_dir / "popup.html").read_text(encoding="utf-8")
        assert 'epId === "acc4"' in (ext_dir / "background.js").read_text(encoding="utf-8")


def test_bug_101_proxy_rate_limiter_exempts_admin_cookies_and_extension_avoids_probe_storm():
    """BUG-101:
    1. Middleware rate-limiter trong Go Proxy (`server.go`) phải miễn trừ `/admin/cookies`,
       `/health`, `/openai/v1/models` và preflight `OPTIONS` qua `Next: isRateLimitExempt`
       để 4 Chrome Profile chạy `cookie-sync-extension` không tự gây HTTP 429 trên `127.0.0.1`
       và không ăn vào hạn mức chat completions.
    2. `cookie-sync-extension/background.js` phải ưu tiên kiểm tra cổng `lastMatchedId` trước
       khi quét cả 4 cổng, bỏ qua sự kiện `cookie:*` trùng cặp `psid|psidts` trong 5 phút,
       và đọc fallback `rawText` thay vì báo `'lỗi không rõ'` khi proxy trả plain-text."""
    repo_root = Path(__file__).resolve().parents[1]
    srv_go = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "server" / "server.go"
    if srv_go.exists():
        txt = srv_go.read_text(encoding="utf-8")
        assert "isRateLimitExempt" in txt
        assert "Next:" in txt and '"/admin/cookies"' in txt and '"/openai/v1/models"' in txt
        assert "fiber.MethodOptions" in txt

    bg_js = repo_root / "work" / "gemini-web-proxy" / "cookie-sync-extension" / "background.js"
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
    repo_root = Path(__file__).resolve().parents[1]
    ext_dir = repo_root / "work" / "gemini-web-proxy" / "cookie-sync-extension"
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
    repo_root = Path(__file__).resolve().parents[1]
    abs_prompt = (repo_root / "prompts" / "abstract.md").read_text(encoding="utf-8")
    assert "KHÔNG sa đà đếm lặp đi lặp lại từng tiếng" in abs_prompt

    go_srv = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "providers" / "gemini_service.go"
    if go_srv.exists():
        gtxt = go_srv.read_text(encoding="utf-8")
        assert "errEmptyGenerateResponse" in gtxt
        assert "IsEmptyResponseError" in gtxt
        assert 'if ok && strings.TrimSpace(resText) != ""' in gtxt

    go_ctrl = repo_root / "work" / "gemini-web-proxy" / "src" / "internal" / "modules" / "openai" / "openai_controller.go"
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
    repo_root = Path(__file__).resolve().parents[1]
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

















