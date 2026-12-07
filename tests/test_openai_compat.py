"""Kiểm thử đơn vị và tính năng cốt lõi cho nhà cung cấp OpenAI-compatible (gemini-web-to-api)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from helpers import read_frontend_source
from tomtat.cli import build_parser
from tomtat.config import (
    Config,
    clamp_workers,
    get_llm_provider,
    get_openai_compat_config,
    get_pool_scaling,
    load_config,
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
    _detect_model_downgrade,
    _try_parse_json_dict,
    _validate_and_normalize_schema,
)
from tomtat.prompts import ABSTRACT_SCHEMA, EXTRACT_SCHEMA, LABEL_EXTRACT_SCHEMA, LABEL_SCHEMA
from tomtat.services import batch_service
from tomtat.services.batch_service import BatchManager, make_client, reset_cached_client
from tomtat.services.file_service import FileService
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
    assert "response_format" not in req_call["payload"]
    assert "ĐỊNH DẠNG ĐẦU RA JSON" in req_call["payload"]["messages"][-1]["content"]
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
