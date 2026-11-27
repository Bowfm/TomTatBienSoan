"""Kiểm thử hồi quy tầng Gemini API (quota RPD/RPM, QPS, 503 outage, streaming, sticky key, khóa key)."""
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

_REGIONAL_RPM_429_WITH_ZERO = (
    "RateLimitError: Error code: 429 - [{'error': {'code': 429, 'message': \"Quota exceeded for quota "
    "metric 'API requests' and limit 'Request limit per minute for a region' of service "
    "'generativelanguage.googleapis.com' for consumer 'project_number:880657865496'.\", "
    "'status': 'RESOURCE_EXHAUSTED', 'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo', "
    "'reason': 'RATE_LIMIT_EXCEEDED', 'domain': 'googleapis.com', 'metadata': {"
    "'quota_metric': 'generativelanguage.googleapis.com/api_requests', "
    "'quota_unit': '1/min/{project}/{region}', 'quota_limit_value': '0', "
    "'consumer': 'projects/880657865496', "
    "'quota_limit': 'ApiRequestsPerMinutePerProjectPerRegion', 'quota_location': 'asia-east1', "
    "'service': 'generativelanguage.googleapis.com'}}]}}"
)

_REGIONAL_RPM_429_NO_ZERO = (
    "RateLimitError: Error code: 429 - {'error': {'message': \"Quota exceeded for quota metric "
    "'API requests' and limit 'Request limit per minute for a region' of service "
    "'generativelanguage.googleapis.com'.\", 'status': 'RESOURCE_EXHAUSTED', 'details': [{'@type': "
    "'type.googleapis.com/google.rpc.ErrorInfo', 'metadata': {'quota_limit': "
    "'ApiRequestsPerMinutePerProjectPerRegion', 'quota_unit': '1/min/{project}/{region}'}}]}}"
)




def test_bug_002_api_keys_txt_overrides_env(tmp_path, monkeypatch):
    """BUG-002: api_keys.txt phải ưu tiên tuyệt đối so với key cũ còn sót trong .env / GEMINI_API_KEY."""
    import tomtat.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "legacy_env_key_should_be_ignored")
    monkeypatch.setenv("GEMINI_API_KEYS", "legacy_env_key_1,legacy_env_key_2")
    monkeypatch.setenv("GEMINI_API_KEY_1", "legacy_env_numbered_key")

    (tmp_path / "api_keys.txt").write_text(
        "# Danh sach key moi\nfile_key_1\n\nfile_key_2\n",
        encoding="utf-8",
    )

    keys = get_api_keys()
    assert keys == ["file_key_1", "file_key_2"]


def test_bug_002_401_403_invalid_key_exhausts_all_models(tmp_path, monkeypatch):
    """BUG-002: Gặp 401/403 phải khóa ngay key lỗi trên toàn bộ models_chain và chuyển sang key kế tiếp."""
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["bad_key", "good_key"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    client_map: dict[str, object] = {}

    class Err401(Exception):
        status_code = 401

    def fake_get(k: str):
        return client_map.setdefault(k, object())

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        if k == "bad_key":
            raise Err401("API key not valid")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    res = client.generate_json(step="label", system="", prompt="", schema={})
    assert res.data == {"ok": True}
    for m in client.models_chain:
        assert ("bad_key", m) in client._exhausted
        assert ("good_key", m) not in client._exhausted


def test_bug_014_parallel_acquire_never_exceeds_per_key_rpm(tmp_path, monkeypatch):
    """BUG-014: 2 luồng cùng đặt chỗ key cho 1 model không được làm (key, model) vượt min_interval_s / RPM."""
    import threading

    from tomtat.llm.base import get_model_min_interval_s, get_model_rpm_per_key

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["k1", "k2", "k3"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(client, "_save_quota_state_unlocked", lambda: None)

    for model in ("gemini-4-hydrogen", "gemini-3.5-flash-lite"):
        reserved: dict[str, list[float]] = {k: [] for k in keys}
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            for _ in range(60):
                k, _c, _w, ts = client._acquire_paced_key_client_with_ts(model)
                assert k is not None
                with lock:
                    reserved[k].append(ts)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        min_iv = get_model_min_interval_s(model, cfg)
        rpm = get_model_rpm_per_key(model, cfg)
        assert sum(len(v) for v in reserved.values()) == 120
        for k, ts_list in reserved.items():
            ts_list.sort()
            assert ts_list, f"{model}: key {k} không được dùng (cursor không xoay vòng)"
            for a, b in zip(ts_list, ts_list[1:]):
                assert b - a >= min_iv - 1e-6, f"{model}/{k}: 2 lượt cách nhau {b - a:.2f}s < {min_iv}s"
            for i, t0 in enumerate(ts_list):
                in_window = sum(1 for t in ts_list[i:] if t < t0 + 60.0)
                assert in_window <= rpm, f"{model}/{k}: {in_window} lượt trong 60s > RPM {rpm}"


def test_bug_014_out_of_order_timestamp_update_keeps_rpm_sorted(tmp_path, monkeypatch):
    """BUG-014: Cập nhật actual_ts trễ hơn slot sau không làm đảo thứ tự cửa sổ trượt RPM."""
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["k1"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_save_quota_state_unlocked", lambda: None)

    model = "gemini-4-hydrogen"  # min_interval_s = 13.0, rpm = 5
    pair = ("k1", model)
    now = 1000.0
    client._model_rpm_tracker[pair] = [now, now + 13.0]
    client._rpm_tracker["k1"] = [now, now + 13.0]
    client._next_allowed_ts[pair] = now + 26.0

    # Slot đầu (now) thực tế bị trễ tới now + 30.0 (> slot thứ hai now + 13.0)
    client._update_call_timestamp("k1", model, now, now + 30.0)
    assert client._model_rpm_tracker[pair] == [now + 13.0, now + 30.0]

    # Ở thời điểm now + 35.0, phải chờ ít nhất tới (now + 30.0) + 13.0 = now + 43.0
    ready = client._earliest_ready_ts_unlocked("k1", model, now + 35.0)
    assert ready >= now + 43.0 - 1e-6


def test_bug_016_payload_qps_429_does_not_exhaust_keys_and_falls_back_cleanly(tmp_path, monkeypatch):
    """BUG-016: Lỗi 429 'query-per-second (QPS) limit for identical or near-identical request payloads'
    tuyệt đối không được tính strike RPD hay khóa key, không spam hết toàn bộ key rồi mới chuyển model,
    và khi model chính hết RPD thật phải trượt xuống 3.8/3.6 bình thường."""
    import pytest
    from tomtat.llm import LLMError

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"key_test_{i:04d}" for i in range(1, 7)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test fallback QPS xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    client_map: dict[str, object] = {}
    calls: list[tuple[str, str]] = []
    outcomes: dict[tuple[str, str], list[str]] = {}

    class _Err429(Exception):
        status_code = 429

    def fake_get(k: str):
        return client_map.setdefault(k, object())

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        calls.append((model_name, k))
        q = outcomes.get((model_name, k))
        act = q.pop(0) if q else "ok"
        if act == "429_rpd":
            raise _Err429(
                f"Error code: 429 - {{'error': {{'message': 'Rate limit exceeded for model {model_name} "
                f"(limit: 20 requests per day on Free Tier). Please retry in 11h32m12s.', 'code': 'too_many_requests'}}}}"
            )
        if act == "429_qps":
            raise _Err429(
                "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or "
                "near-identical request payloads has been exceeded. See https://ai.dev/rate-limit.', 'code': 'too_many_requests'}}"
            )
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    H = "gemini-4-hydrogen"
    F38 = "gemini-3.8-flash"
    F36 = "gemini-3.6-flash"
    log_dir = tmp_path / "work" / "S95587" / "logs"

    # Trường hợp 1: Mọi key của gemini-4-hydrogen hết RPD thật; trên 3.8 gặp 2 lần 429 QPS rồi key kế tiếp thành công
    for k in keys:
        outcomes[(H, k)] = ["429_rpd", "429_rpd", "429_rpd"]
    outcomes[(F38, "key_test_0001")] = ["429_qps"]
    outcomes[(F38, "key_test_0002")] = ["429_qps"]
    outcomes[(F38, "key_test_0003")] = ["ok"]

    res = client.generate_json(step="extract", system="sys", prompt="same prompt", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == F38
    assert all((k, H) in client._exhausted for k in keys)
    # Key 1 và Key 2 của 3.8 KHÔNG bị strike và KHÔNG bị exhausted
    assert ("key_test_0001", F38) not in client._exhausted
    assert ("key_test_0002", F38) not in client._exhausted
    assert client._idle_429_strikes.get(("key_test_0001", F38), 0) == 0
    assert client._idle_429_strikes.get(("key_test_0002", F38), 0) == 0

    # Kiểm tra riêng với _COOLDOWN_S = 30.0: 429 QPS KHÔNG đặt cooldown 30s lên key
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    client._key_cooldown.clear()
    outcomes[(F38, "key_test_0004")] = ["429_qps"]
    outcomes[(F38, "key_test_0005")] = ["ok"]
    res2 = client.generate_json(step="extract", system="sys", prompt="another prompt", schema={}, log_dir=log_dir, attempt=1)
    assert res2.model == F38
    assert client._key_cooldown.get("key_test_0004", 0.0) == 0.0

    # Log cho thấy hành động backoff_payload_qps thay vì mark_exhausted_rpd (2 lần từ res + 1 lần từ res2)
    import json
    log_items = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    qps_logs = [d for d in log_items if d.get("model") == F38 and d.get("action") == "backoff_payload_qps"]
    assert len(qps_logs) == 3
    assert all("strikes_429" not in d for d in qps_logs)

    # Trường hợp 2: Nếu tất cả các model đều bị 429 QPS liên tục, chỉ thử tối đa 3 lần QPS/model rồi chuyển model,
    # tuyệt đối không khóa bất kỳ key nào của 3.8 / 3.6 / lite và thông báo lỗi phân biệt rõ QPS với RPD
    calls.clear()
    outcomes.clear()
    for m in (F38, F36, "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        for k in keys:
            outcomes[(m, k)] = ["429_qps"] * 10

    with pytest.raises(LLMError) as exc_info:
        client.generate_json(step="extract", system="sys", prompt="same prompt", schema={})
    assert "QPS" in str(exc_info.value)
    assert "hết RPD trên mọi model" not in str(exc_info.value)
    for m in (F38, F36, "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        m_calls = [k for mod, k in calls if mod == m]
        assert len(m_calls) == 3  # không spam cả pool x 3 vòng = 18 lần
        assert all((k, m) not in client._exhausted for k in keys)


def test_bug_016_qps_backoff_schedules_increasing_wait_and_payload_pacing(tmp_path, monkeypatch):
    """BUG-016: Khi backoff_base > 0, QPS backoff tăng dần và giữ khoảng cách tối thiểu giữa payload giống nhau."""
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["key_test_0001", "key_test_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 0.25

    client = GeminiClient(cfg, keys)
    b1 = client._schedule_payload_qps_backoff("sig_abc", 1)
    b2 = client._schedule_payload_qps_backoff("sig_abc", 2)
    b3 = client._schedule_payload_qps_backoff("sig_abc", 3)
    assert 0.04 <= b1 < b2 < b3 <= 0.25
    wait_same = client._reserve_payload_wait("sig_abc")
    wait_other = client._reserve_payload_wait("sig_other")
    assert wait_same > 0.10
    assert wait_other == 0.0


def test_bug_016_self_heals_legacy_qps_exhausted_quota_file(tmp_path, monkeypatch):
    """BUG-016: quota_exhausted.json cũ (không có schema_version=2) chứa key bị khóa oan do 429 QPS
    phải tự phục hồi mở khóa lại khi get_rpd_status() hoặc GeminiClient() nạp lại."""
    import json
    from tomtat.llm import get_rpd_status

    cycle_date = "2026-11-19"
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cycle_date)
    keys = [f"key_test_{i:04d}" for i in range(1, 6)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    work_dir = tmp_path / "work"
    cfg["paths"] = {"work": str(work_dir)}
    logs_dir = work_dir / "S95587" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    # Ghi log thật: key_1 ở 4-hydrogen và key_5 ở 3.8 hết RPD thật; key_1..4 ở 3.8 và 3.6 bị QPS
    def write_ev(fn, model, tail, err, action="mark_exhausted_rpd"):
        (logs_dir / fn).write_text(
            json.dumps({
                "model": model,
                "key_label": f"Key #1 (...{tail})",
                "action": action,
                "error": err,
                "in_progress": False,
                "phase": "done",
            }),
            encoding="utf-8",
        )

    write_ev("20261120-025400-000001_extract_1_t1.json", "gemini-4-hydrogen", "0001",
             "RateLimitError: Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier).")
    for idx, tail in enumerate(("0001", "0002", "0003", "0004"), start=1):
        write_ev(f"20261120-025500-00000{idx}_extract_1_t{idx}.json", "gemini-3.8-flash", tail,
                 "RateLimitError: The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded.")
        write_ev(f"20261120-025600-00000{idx}_extract_1_t{idx}.json", "gemini-3.6-flash", tail,
                 "RateLimitError: The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded.")
    write_ev("20261120-025700-000009_extract_1_t9.json", "gemini-3.8-flash", "0005",
             "RateLimitError: Rate limit exceeded for model gemini-3.8-flash (limit: 20 requests per day on Free Tier).")

    # Tạo quota_exhausted.json legacy chưa có schema_version
    quota_file = work_dir / "quota_exhausted.json"
    quota_file.write_text(
        json.dumps({
            "date": cycle_date,
            "exhausted": [
                {"key": "key_test_0001", "model": "gemini-4-hydrogen"},
                *[{"key": k, "model": "gemini-3.8-flash"} for k in keys],
                *[{"key": k, "model": "gemini-3.6-flash"} for k in keys[:4]],
            ],
            "rpd_counts": {"gemini-4-hydrogen": 20, "gemini-3.8-flash": 24, "gemini-3.6-flash": 5},
        }),
        encoding="utf-8",
    )

    rpd_map = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    assert rpd_map["gemini-4-hydrogen"]["exhausted_keys"] == 1
    assert rpd_map["gemini-3.8-flash"]["exhausted_keys"] == 1  # chỉ còn key_5 hết RPD thật
    assert rpd_map["gemini-3.6-flash"]["exhausted_keys"] == 0  # mở khóa toàn bộ 4 key bị QPS

    saved = json.loads(quota_file.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2

    # GeminiClient nạp vào cũng phải thấy đúng tập _exhausted đã phục hồi
    client = GeminiClient(cfg, keys)
    assert ("key_test_0001", "gemini-4-hydrogen") in client._exhausted
    assert ("key_test_0005", "gemini-3.8-flash") in client._exhausted
    assert ("key_test_0001", "gemini-3.8-flash") not in client._exhausted
    assert ("key_test_0001", "gemini-3.6-flash") not in client._exhausted


def test_bug_021_gemini_client_cancels_during_rpm_wait_and_inflight_call(tmp_path, monkeypatch):
    """BUG-021: GeminiClient phải hủy tức thì khi đang chờ giãn cách RPM (không trừ oan RPD & trả slot)
    và khi đang chờ phản hồi _call_once từ mạng (không rò rỉ semaphore và đóng log cancelled)."""
    import json
    import threading
    import time as _time
    import pytest
    from tomtat.llm import LLMCancelledError, bind_cancel_event, get_rpd_status

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["key_cancel_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = {"gemini-4-hydrogen": 30.0}
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    log_dir = tmp_path / "work" / "S95434" / "logs"

    # 1. Hủy trong lúc chờ RPM (eff_wait_s ~ 30s)
    monkeypatch.setattr(client, "_call_once", lambda *a, **kw: ('{"ok": true}', {}, "completed"))
    res1 = client.generate_json(step="label", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert res1.data == {"ok": True}

    cancel_wait = threading.Event()
    threading.Timer(0.08, cancel_wait.set).start()
    t0 = _time.time()
    with pytest.raises(LLMCancelledError):
        with bind_cancel_event(cancel_wait):
            client.generate_json(step="label", system="sys", prompt="p2", schema={}, log_dir=log_dir, attempt=1)
    assert (_time.time() - t0) < 1.0

    # Slot RPM phải được trả lại, và lượt bị hủy lúc chờ RPM tuyệt đối không tính RPD
    assert len(client._model_rpm_tracker[("key_cancel_0001", "gemini-4-hydrogen")]) == 1
    rpd_after_wait_cancel = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    assert rpd_after_wait_cancel["gemini-4-hydrogen"]["used"] == 1
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert logs[-1]["in_progress"] is False
    assert logs[-1]["status"] == "cancelled"
    assert logs[-1]["action"] == "cancelled_while_waiting"

    # 2. Hủy trong lúc đang gọi _call_once (chặn mạng dài)
    entered_api = threading.Event()
    release_api = threading.Event()

    def slow_call_once(*args, **kwargs):
        entered_api.set()
        release_api.wait(timeout=5.0)
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", slow_call_once)
    client._model_rpm_tracker.clear()
    client._rpm_tracker.clear()
    client._next_allowed_ts.clear()

    cancel_inflight = threading.Event()
    t_trig = threading.Thread(
        target=lambda: (entered_api.wait(timeout=2.0), cancel_inflight.set()),
        daemon=True,
    )
    t_trig.start()
    t1 = _time.time()
    with pytest.raises(LLMCancelledError):
        with bind_cancel_event(cancel_inflight):
            client.generate_json(step="label", system="sys", prompt="p3", schema={}, log_dir=log_dir, attempt=1)
    assert (_time.time() - t1) < 1.0
    release_api.set()
    t_trig.join(timeout=1.0)

    # Semaphore phải được giải phóng hoàn toàn sau khi hủy
    assert client._semaphore.acquire(timeout=0.1) is True
    client._semaphore.release()

    logs2 = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert logs2[-1]["in_progress"] is False
    assert logs2[-1]["status"] == "cancelled"
    assert logs2[-1]["action"] == "cancelled_in_flight"


def test_bug_022_config_and_default_timeouts_use_wide_safety_ceilings():
    """BUG-022: config.yaml mặc định đặt trần timeout an toàn rất rộng theo từng model (600/420/360/180s)
    thay cho ngưỡng 90s cũ để tránh cắt ngang mất RPD mà vẫn thoát luồng khi socket treo câm;
    đồng thời vẫn hỗ trợ đặt null/0/'none' nếu muốn bỏ hẳn client-side read timeout."""
    from types import SimpleNamespace
    from tomtat.llm import DEFAULT_TIMEOUT_S, get_model_timeout_s

    cfg = load_config()
    g = cfg["gemini"]
    assert g["timeout_s"] == 300
    assert int(g["max_timeouts_per_model"]) >= 1

    expected_by_model = {
        "gemini-4-hydrogen": 600.0,
        "gemini-3.8-flash": 420.0,
        "gemini-3.6-flash": 360.0,
        "gemini-3.5-flash-lite": 180.0,
        "gemini-3.1-flash-lite": 180.0,
    }
    chain = [g["model"]] + list(g.get("fallback_models") or [])
    for m in chain:
        assert get_model_timeout_s(m, cfg) == expected_by_model[m]
        assert DEFAULT_TIMEOUT_S[m] == expected_by_model[m]
        assert get_model_timeout_s(m, None) is None
    assert get_model_timeout_s("gemini-custom-future", cfg) == 300.0

    # Kiểm tra trực tiếp trên genai.Client thật: http_options giữ connect=30.0 & read=None làm fallback,
    # còn từng call truyền đúng trần rộng theo model vào interactions.create (và nới >600s được khi retry)
    client = GeminiClient(cfg, ["AIzaDummyTestKeyForHttpOptionsCheck1234"])
    sdk_client = client._get_or_create_client("AIzaDummyTestKeyForHttpOptionsCheck1234")
    hx_timeout = sdk_client.interactions.sdk_configuration.client.timeout
    assert hx_timeout.read is None
    assert hx_timeout.connect == 30.0
    assert sdk_client.interactions.sdk_configuration.timeout_ms is None
    assert client._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", timeout_retries=1) > 600.0

    seen = []

    class FakeInteractions:
        def create(self, **kwargs):
            seen.append((kwargs["model"], kwargs["timeout"]))
            return SimpleNamespace(output_text='{"ok": true}', usage=None, status="completed")

    fake_sdk = SimpleNamespace(interactions=FakeInteractions())
    for m in chain:
        client._call_once(m, "abstract", "sys", "prompt", {}, client=fake_sdk)
    assert seen == [(m, expected_by_model[m]) for m in chain]

    # Nếu người dùng đặt null / 0 / 'none' (toàn cục hoặc cho 1 model) thì vẫn bỏ hoàn toàn read timeout
    unlimited_cfg = {
        "paths": {"work": str(cfg.work_dir)},
        "gemini": {
            "model": "gemini-4-hydrogen",
            "timeout_s": 300,
            "timeout_s_by_model": {"gemini-3.8-flash": None, "gemini-3.6-flash": 0},
        },
    }
    assert get_model_timeout_s("gemini-4-hydrogen", unlimited_cfg) == 300.0
    assert get_model_timeout_s("gemini-3.8-flash", unlimited_cfg) is None
    assert get_model_timeout_s("gemini-3.6-flash", unlimited_cfg) is None

    null_client = GeminiClient(
        {"paths": {"work": str(cfg.work_dir)}, "gemini": {"model": "gemini-3.8-flash", "timeout_s": None}},
        ["AIzaDummyTestKeyForHttpOptionsCheck1234"],
    )
    seen.clear()
    null_client._call_once("gemini-3.8-flash", "abstract", "sys", "prompt", {}, client=fake_sdk)
    assert seen == [("gemini-3.8-flash", None)]


def test_bug_022_timeout_escalates_evicts_client_and_falls_back_across_models(tmp_path, monkeypatch):
    """BUG-022: Khi cấu hình timeout cứng và gặp APITimeoutError / ContinuationTimeoutError:
    1) Tự loại bỏ client HTTP cũ khỏi cache để lượt sau mở kết nối mới sạch.
    2) Thử lại lần sau phải tự nới timeout lớn hơn (và cộng đệm với prompt rất dài).
    3) Đạt max_timeouts_per_model (kể cả có 503 xen giữa) phải trượt ngay sang model kế tiếp
       thay vì kẹt 48 key x 3 vòng; nếu mọi model đều timeout thì báo lỗi tiếng Việt rõ ràng."""
    import json
    import threading
    from types import SimpleNamespace
    import pytest
    from google.genai import errors as genai_errors
    from google.genai._gaos.lib.compat_errors import APITimeoutError
    from google.genai._interactions_continuation import ContinuationTimeoutError
    from tomtat.llm import LLMError, bind_cancel_event
    from tomtat.services import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"key_to_{i:02d}" for i in range(1, 7)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["timeout_s"] = 180
    cfg["gemini"]["timeout_s_by_model"] = {
        "gemini-4-hydrogen": 420,
        "gemini-3.8-flash": 300,
        "gemini-3.6-flash": 300,
        "gemini-3.5-flash-lite": 180,
        "gemini-3.1-flash-lite": 180,
    }
    cfg["gemini"]["max_timeouts_per_model"] = 2
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test cơ chế fallback theo ngưỡng khi tắt ưu tiên cạn RPD model chính
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test fallback timeout xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    created_clients: list[tuple[str, object]] = []
    seen_calls: list[tuple[str, str, float]] = []

    class Err503(Exception):
        status_code = 503

    plan: dict[tuple[str, int], str] = {}
    call_counter: dict[str, int] = {}

    class FakeGenAIClient:
        def __init__(self, key: str):
            self.key = key
            self.interactions = SimpleNamespace(
                create=self._create,
                sdk_configuration=SimpleNamespace(retry_config=None),
            )

        def _create(self, **kwargs):
            m = kwargs["model"]
            t = float(kwargs["timeout"])
            seen_calls.append((m, self.key, t))
            idx = call_counter.get(m, 0) + 1
            call_counter[m] = idx
            outcome = plan.get((m, idx), "ok")
            if outcome == "api_timeout":
                raise APITimeoutError(request=None)
            if outcome == "cont_timeout":
                inner = ContinuationTimeoutError("timed out")
                raise genai_errors.ContinuationInterruptedError("interrupted", continuation_token="tok") from inner
            if outcome == "503":
                raise Err503("high demand")
            return SimpleNamespace(output_text='{"ok": true}', usage=None, status="completed")

    monkeypatch.setattr(
        client,
        "_genai",
        SimpleNamespace(Client=lambda api_key, **kw: created_clients.append((api_key, FakeGenAIClient(api_key))) or created_clients[-1][1]),
    )

    # Kịch bản A (chạy qua luồng có cancel_ev giống Web UI):
    # - 4-hydrogen: lượt 1 APITimeoutError (420s), lượt 2 503, lượt 3 ContinuationTimeoutError -> rơi sang 3.8-flash
    # - 3.8-flash: lượt 1 APITimeoutError (timeout=300s), lượt 2 nới timeout lên 405s và thành công!
    plan.update({
        ("gemini-4-hydrogen", 1): "api_timeout",
        ("gemini-4-hydrogen", 2): "503",
        ("gemini-4-hydrogen", 3): "cont_timeout",
        ("gemini-3.8-flash", 1): "api_timeout",
        ("gemini-3.8-flash", 2): "ok",
    })
    log_dir = tmp_path / "work" / "S95434" / "logs"
    with bind_cancel_event(threading.Event()):
        res = client.generate_json(step="abstract", system="sys", prompt="short", schema={}, log_dir=log_dir, attempt=1)

    assert res.model == "gemini-3.8-flash"
    h_calls = [c for c in seen_calls if c[0] == "gemini-4-hydrogen"]
    f_calls = [c for c in seen_calls if c[0] == "gemini-3.8-flash"]
    assert len(h_calls) == 3
    assert len(f_calls) == 2
    assert h_calls[0][2] == 420.0
    assert h_calls[2][2] > h_calls[0][2]
    assert f_calls[0][2] == 300.0
    assert f_calls[1][2] > f_calls[0][2]

    # Key bị timeout phải bị loại khỏi cache _clients
    first_h_key = h_calls[0][1]
    assert first_h_key not in client._clients

    # Log phải ghi nhận timeout_s và action fallback_timeout / next_key_timeout
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert any(lg.get("action") == "next_key_timeout" and lg.get("timeout_s") == 420.0 for lg in logs)
    assert any(lg.get("action") == "fallback_timeout" and lg.get("model") == "gemini-4-hydrogen" for lg in logs)

    # Prompt rất dài (>25.000 ký tự) phải tự cộng thêm đệm timeout (khi bật timeout cứng)
    long_timeout = client._compute_call_timeout_s("gemini-3.8-flash", "s", "x" * 45_000, timeout_retries=0)
    assert long_timeout > 300.0

    # FileService.get_file_logs tôn trọng timeout_s đã ghi trong log (ngay cả khi đã nới)
    svc = FileService(cfg)
    (log_dir / "inflight_boosted.json").write_text(
        json.dumps({
            "step": "abstract",
            "attempt": 1,
            "model": "gemini-3.8-flash",
            "timeout_s": 405.0,
            "in_progress": True,
            "phase": "calling_api",
            "started_epoch": __import__("time").time() - 360.0,
        }),
        encoding="utf-8",
    )
    inflight_entry = next(lg for lg in svc.get_file_logs("S95434")["logs"] if lg["filename"] == "inflight_boosted.json")
    assert inflight_entry["in_progress"] is True

    # Kịch bản B: Mọi model trong chain đều timeout liên tục -> dừng sạch sau 2 lần/model và báo hint tiếng Việt rõ
    seen_calls.clear()
    call_counter.clear()
    plan.clear()
    client._model_cursor.clear()
    for m in client.models_chain:
        for i in range(1, 5):
            plan[(m, i)] = "api_timeout"
    with pytest.raises(LLMError) as exc_info:
        client.generate_json(step="abstract", system="sys", prompt="short", schema={})
    assert "vượt quá thời gian chờ" in str(exc_info.value)
    for m in client.models_chain:
        assert sum(1 for c in seen_calls if c[0] == m) == 2


def test_bug_022_sync_config_updates_cached_client_on_reload(tmp_path, monkeypatch):
    """BUG-022: Khi config.yaml được reload() với timeout_s / max_timeouts_per_model / models_chain mới,
    make_client() và GeminiClient.sync_config() phải cập nhật nóng client đang cache."""
    import tomtat.services.batch_service as bs
    from tomtat.llm import get_model_timeout_s

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["key_sync_01"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    monkeypatch.setattr(bs, "_CACHED_CLIENT", None)
    monkeypatch.setattr(bs, "_CACHED_KEYS", [])

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    c1 = bs.make_client(cfg)
    assert c1.timeout == 300.0
    assert get_model_timeout_s("gemini-3.8-flash", c1.cfg) == 420.0
    assert c1.max_timeouts_per_model == 2

    cfg["gemini"]["timeout_s"] = 210
    cfg["gemini"]["max_timeouts_per_model"] = 3
    cfg["gemini"]["timeout_s_by_model"]["gemini-3.8-flash"] = 360
    c2 = bs.make_client(cfg)
    assert c2 is c1
    assert c2.timeout == 210.0
    assert c2.max_timeouts_per_model == 3
    assert get_model_timeout_s("gemini-3.8-flash", c2.cfg) == 360.0

    # Đổi lại về null -> tắt timeout nóng luôn
    cfg["gemini"]["timeout_s"] = None
    cfg["gemini"]["timeout_s_by_model"] = {}
    c3 = bs.make_client(cfg)
    assert c3.timeout is None
    assert get_model_timeout_s("gemini-3.8-flash", c3.cfg) is None


def test_bug_027_three_workers_safe_and_pacing_contract(tmp_path, monkeypatch):
    """BUG-027: Cấu hình mặc định 3 luồng phải đồng bộ giữa config.yaml, UI, pool scaling, BatchManager
    và bảo đảm 3 luồng chạy song song không bao giờ vượt RPM / min_interval_s trên mỗi key."""
    import threading
    from tomtat.config import clamp_workers, get_pool_scaling
    from tomtat.llm.base import get_model_min_interval_s, get_model_rpm_per_key

    # 1. Hợp đồng config.yaml & giao diện UI (BUG-067: mặc định 2 luồng + sticky key an toàn Free Tier, trần cứng max_workers=3)
    cfg = load_config()
    assert cfg.get("workers") == 2
    assert cfg.get("max_workers") == 3
    g = cfg.get("gemini") or {}
    assert int(g.get("max_transient_per_model", 0)) >= 6
    assert int(g.get("max_503_retries_per_model", 0)) == 1
    assert int(g.get("model_outage_threshold", 0)) >= 1
    assert float(g.get("model_outage_cooldown_s", 0)) >= 10.0
    assert float(g.get("global_min_dispatch_interval_s", 0)) >= 1.0
    assert float(g.get("qps_global_cooldown_s", 0)) >= 5.0

    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    sel = re.search(r'<select id="sel-concurrency".*?</select>', html, re.S)
    assert sel is not None
    vals = [int(v) for v in re.findall(r'<option value="(\d+)"', sel.group(0))]
    assert vals == [1, 2, 3]

    # 2. Pool scaling với 58 keys -> tôn trọng workers=2 mặc định (BUG-067) và kẹp trần max_workers=3
    keys_58 = [f"k58_{i:02d}" for i in range(1, 59)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_58)
    sc = get_pool_scaling(cfg, api_keys=keys_58)
    assert sc["recommended_workers"] == 2
    assert sc["max_workers"] == 3
    assert sc["concurrency_options"] == [1, 2]
    assert sc["max_concurrent_calls"] >= 5
    assert clamp_workers(16, cfg, api_keys=keys_58) == 3

    # 3. BatchManager chạy đúng 3 file song song
    cfg_batch = _make_batch_cfg(tmp_path, monkeypatch, max_workers=3)
    cfg_batch["workers"] = 3
    workers, peak = _run_batch_and_measure(cfg_batch, monkeypatch, [f"F{i}" for i in range(7)], "auto")
    assert workers == 3
    assert peak == 3

    # 4. 3 luồng cùng đặt chỗ key đồng thời không bao giờ vượt RPM / min_interval_s
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys_3 = ["ka", "kb", "kc"]
    cfg_rpm = load_config()
    cfg_rpm["paths"] = {"work": str(tmp_path / "work_rpm")}
    cfg_rpm["gemini"]["key_selection_strategy"] = "round_robin"
    client = GeminiClient(cfg_rpm, keys_3)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(client, "_save_quota_state_unlocked", lambda: None)

    for model in ("gemini-4-hydrogen", "gemini-3.5-flash-lite"):
        reserved: dict[str, list[float]] = {k: [] for k in keys_3}
        lock = threading.Lock()
        barrier = threading.Barrier(3)

        def _acq():
            barrier.wait()
            for _ in range(30):
                k, _c, _w, ts = client._acquire_paced_key_client_with_ts(model)
                assert k is not None
                with lock:
                    reserved[k].append(ts)

        threads = [threading.Thread(target=_acq) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        min_iv = get_model_min_interval_s(model, cfg_rpm)
        rpm = get_model_rpm_per_key(model, cfg_rpm)
        assert sum(len(v) for v in reserved.values()) == 90
        for k, ts_list in reserved.items():
            ts_list.sort()
            for a, b in zip(ts_list, ts_list[1:]):
                assert b - a >= min_iv - 1e-6
            for i, t0 in enumerate(ts_list):
                assert sum(1 for t in ts_list[i:] if t < t0 + 60.0) <= rpm


def test_bug_027_503_circuit_breaker_and_outage_cooldown_saves_rpd(tmp_path, monkeypatch):
    """BUG-027: Khi gặp bão 503 trên model chính với pool lớn (58 keys) và 3 luồng song song,
    mạch bảo vệ + cooldown hạ nhiệt model phải chặn lãng phí RPD, trượt êm sang model dự phòng
    và tự khôi phục lại model chính sau khi hết cooldown."""
    import threading
    import time as _time
    from tomtat.llm import get_rpd_status

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"key_rpd_{i:02d}" for i in range(1, 59)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 0.6
    cfg["gemini"]["max_transient_per_model"] = 8
    cfg["gemini"]["model_outage_threshold"] = 5
    cfg["gemini"]["model_outage_cooldown_s"] = 1.2
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test mạch ngắt bão 503 khi không ép quét cạn toàn bộ 58 key model chính
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0

    client = GeminiClient(cfg, keys)
    hydrogen_state = {"mode": "503"}
    calls: list[str] = []
    calls_lock = threading.Lock()

    class Err503(Exception):
        status_code = 503

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        with calls_lock:
            calls.append(model_name)
        if model_name == "gemini-4-hydrogen" and hydrogen_state["mode"] == "503":
            raise Err503("high demand")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 1. 3 luồng chạy đồng thời trong cơn bão 503 trên gemini-4-hydrogen
    barrier = threading.Barrier(3)
    results = []

    def _run(idx: int):
        barrier.wait()
        res = client.generate_json(
            step="abstract",
            system="sys",
            prompt=f"prompt_{idx}",
            schema={},
            log_dir=tmp_path / "work" / f"F{idx}" / "logs",
            attempt=1,
        )
        results.append(res.model)

    threads = [threading.Thread(target=_run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(results) == 3
    assert all(m == "gemini-3.8-flash" for m in results)
    h_wasted = calls.count("gemini-4-hydrogen")
    # Không bao giờ đốt tới 3 x 174 = 522 hay 3 x 8 = 24 RPD; cả 3 luồng cộng lại chỉ tốn ~5-8 RPD
    assert 5 <= h_wasted <= 12

    # 2. Lượt gọi ngay sau trong lúc 4-hydrogen đang hạ nhiệt (1.2s) phải bỏ qua 4-hydrogen (0 RPD lãng phí thêm)
    calls.clear()
    res_during = client.generate_json(step="abstract", system="sys", prompt="during_cd", schema={})
    assert res_during.model == "gemini-3.8-flash"
    assert calls.count("gemini-4-hydrogen") == 0

    # 3. Sau khi hết cooldown 1.2s và 4-hydrogen ổn định lại -> tự quay lại ưu tiên 4-hydrogen
    _time.sleep(1.25)
    hydrogen_state["mode"] = "ok"
    calls.clear()
    res_rec = client.generate_json(step="abstract", system="sys", prompt="recovered", schema={})
    assert res_rec.model == "gemini-4-hydrogen"
    assert calls == ["gemini-4-hydrogen"]

    rpd_map = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    assert rpd_map["gemini-4-hydrogen"]["used"] == h_wasted + 1


def test_bug_027_anti_qps_stagger_shared_cooldown_and_retry_differentiation(tmp_path, monkeypatch):
    """BUG-027: Giãn nhịp toàn cục chống 3 luồng bắn burst đồng thời; khi 1 luồng chạm 429 QPS,
    luồng khác tự tôn trọng cooldown chung, đồng thời lượt thử lại tự biến đổi nhẹ payload để thoát dedup."""
    import json
    import threading
    import time as _time

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"key_qps_{i:02d}" for i in range(1, 7)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.12
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.08
    cfg["gemini"]["qps_global_cooldown_s"] = 0.20

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 1. Đặt chỗ giãn nhịp toàn cục: thread có RPM wait dài (13s) không được chặn thread khác chạy ngay
    w_long = client._reserve_gateway_wait(min_wait_s=13.0)
    w_now = client._reserve_gateway_wait(min_wait_s=0.0)
    assert w_long >= 12.9
    assert w_now == 0.0
    client._dispatch_slots.clear()

    # 2. 3 luồng chạy đồng thời được giãn nhịp >= global_min_dispatch_interval_s
    dispatch_times: list[float] = []
    dt_lock = threading.Lock()

    def ok_call(model_name, step, system, prompt, schema, client=None):
        with dt_lock:
            dispatch_times.append(_time.monotonic())
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", ok_call)
    barrier = threading.Barrier(3)
    threads = [
        threading.Thread(
            target=lambda idx=i: (
                barrier.wait(),
                client.generate_json(step="label", system="sys", prompt=f"doc_{idx}", schema={}),
            )
        )
        for i in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    dispatch_times.sort()
    assert len(dispatch_times) == 3
    assert dispatch_times[1] - dispatch_times[0] >= 0.06
    assert dispatch_times[2] - dispatch_times[1] >= 0.06

    # 3. Khi 1 luồng gặp 429 QPS:
    #    - Đẩy _global_qps_next_ts để luồng khác không nối đuôi bắn vào cổng đang nghẽn
    #    - Lượt retry thêm dấu hiệu phân biệt ở prompt gửi đi nhưng giữ nguyên prompt trong log
    seen_prompts: list[tuple[str, float]] = []
    qps_triggered = threading.Event()

    class ErrQPS(Exception):
        status_code = 429

    doc_a_calls = {"n": 0}

    def qps_then_ok(model_name, step, system, prompt, schema, client=None):
        seen_prompts.append((prompt, _time.monotonic()))
        if prompt == "doc_A":
            doc_a_calls["n"] += 1
            if doc_a_calls["n"] == 1:
                qps_triggered.set()
                raise ErrQPS(
                    "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or "
                    "near-identical request payloads has been exceeded.', 'code': 'too_many_requests'}}"
                )
        return '{"ok": true}', {}, "completed"

    client._dispatch_slots.clear()
    client._global_qps_next_ts = 0.0
    monkeypatch.setattr(client, "_call_once", qps_then_ok)
    log_dir_a = tmp_path / "work" / "A" / "logs"

    t_b_box: list[float] = []
    t_a = threading.Thread(
        target=lambda: client.generate_json(step="label", system="sys", prompt="doc_A", schema={}, log_dir=log_dir_a),
    )

    def _run_b():
        assert qps_triggered.wait(timeout=2.0)
        _time.sleep(0.02)
        t_start_b = _time.monotonic()
        client.generate_json(step="label", system="sys", prompt="doc_B", schema={})
        t_b_box.append(_time.monotonic() - t_start_b)

    t_b = threading.Thread(target=_run_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=10.0)
    t_b.join(timeout=10.0)

    # BUG-049: doc_A giữ nguyên 100% prompt sạch ở cả lượt đầu lẫn lượt thử lại (không chèn thẻ giả)
    a_prompts = [p for p, _ in seen_prompts if p == "doc_A"]
    assert len(a_prompts) == 2
    assert a_prompts[0] == "doc_A"
    assert a_prompts[1] == "doc_A"
    # doc_B phải chờ cooldown cổng chung chứ không bắn tức thì
    assert t_b_box and t_b_box[0] >= 0.12
    # Log giữ nguyên prompt sạch, không khóa key hay trừ RPD
    logs_a = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_a.glob("*.json"))]
    assert logs_a[0]["prompt"] == "doc_A"
    assert logs_a[0]["action"] == "backoff_payload_qps"
    assert len(client._exhausted) == 0


def test_bug_031_reserve_gateway_wait_jitter_never_collides_with_existing_slots(tmp_path, monkeypatch):
    """BUG-031: Jitter trong _reserve_gateway_wait không bao giờ được đẩy mốc đặt chỗ mới
    đè vào khoảng < global_min_dispatch_interval_s của một slot đã đặt trước đó."""
    import random as _random

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = [f"key_gw_{i:02d}" for i in range(1, 5)]
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["backoff_base_s"] = 0.12
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.08
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0

    client = GeminiClient(cfg, keys)
    base_now = 1_000_000.0
    monkeypatch.setattr("tomtat.llm.gemini.time.time", lambda: base_now)

    # Tái hiện đúng kịch bản gây lỗi ở BUG-027:
    # - Slot 0 ở base_now
    # - Slot 1 va chạm Slot 0 -> nhảy sang base_now + 0.08 + jitter (ví dụ +0.20 = base_now + 0.28)
    # - Thread 2 gọi tại base_now với jitter 0.20 (nếu cộng jitter sau vòng lặp sẽ thành
    #   base_now + 0.08 + 0.20 = base_now + 0.28, trùng hệt Slot 1!)
    monkeypatch.setattr(_random, "uniform", lambda a, b: 0.20 if b >= 0.20 else b)
    client._dispatch_slots = [base_now, base_now + 0.28]

    wait_s = client._reserve_gateway_wait(min_wait_s=0.0)
    assert len(client._dispatch_slots) == 3
    slots_sorted = sorted(client._dispatch_slots)
    for prev_s, next_s in zip(slots_sorted, slots_sorted[1:]):
        assert next_s - prev_s >= 0.08 - 1e-9, (
            f"Slot mới va chạm slot cũ: {slots_sorted} (wait_s={wait_s})"
        )

    # Kiểm tra cả cấu hình thực tế global_min_dispatch_interval_s = 1.5s khi có slot chờ phía trước
    cfg["gemini"]["global_min_dispatch_interval_s"] = 1.5
    cfg["gemini"]["backoff_max_s"] = 10.0
    client_prod = GeminiClient(cfg, keys)
    monkeypatch.setattr(_random, "uniform", lambda a, b: 0.20)
    client_prod._dispatch_slots = [base_now, base_now + 3.10]
    client_prod._reserve_gateway_wait(min_wait_s=0.0)
    prod_sorted = sorted(client_prod._dispatch_slots)
    for prev_s, next_s in zip(prod_sorted, prod_sorted[1:]):
        assert next_s - prev_s >= 1.5 - 1e-9, f"Slot production va chạm: {prod_sorted}"

    # Kiểm tra dãy jitter biến thiên ngẫu nhiên qua nhiều cụm burst liên tiếp
    rng = _random.Random(42)
    monkeypatch.setattr(_random, "uniform", rng.uniform)
    for _ in range(25):
        client._dispatch_slots.clear()
        for _slot_idx in range(6):
            client._reserve_gateway_wait(min_wait_s=0.0)
        ordered = sorted(client._dispatch_slots)
        for prev_s, next_s in zip(ordered, ordered[1:]):
            assert next_s - prev_s >= 0.08 - 1e-9


def test_bug_035_local_rpd_counter_never_exhausts_key_before_google_429_and_persists_per_key_counts(tmp_path, monkeypatch):
    """BUG-035: Bộ đếm cục bộ (kể cả khi gặp nhiều 503) tuyệt đối không tự khóa (key, model) vào _exhausted
    trước khi Google thực sự trả 429; lỗi ConnectError/400/402 không tính RPD; và số liệu từng key bền vững qua restart."""
    from tomtat.llm.base import _error_consumes_rpd, get_key_rpd_details

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    assert _error_consumes_rpd("APIConnectionError: Connection error.") is False
    assert _error_consumes_rpd("BadRequestError: invalid argument", 400) is False
    assert _error_consumes_rpd("PaymentRequiredError", 402) is False
    assert _error_consumes_rpd("InternalServerError: 503 high demand", 503) is True

    keys = ["AIzaTestKey_Alpha_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["rpd_limits"] = {m: 3 for m in [cfg["gemini"]["model"]] + list(cfg["gemini"].get("fallback_models") or [])}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["max_rounds_per_model"] = 10
    cfg["gemini"]["max_transient_per_model"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    outcomes = ["503", "503", "503", "conn", "ok"]

    class FakeErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        act = outcomes.pop(0) if outcomes else "ok"
        if act == "503":
            raise FakeErr(503, "high demand service_unavailable")
        if act == "conn":
            raise ConnectionError("broken pipe")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    log_dir = tmp_path / "work" / "S01" / "logs"
    res = client.generate_json(step="label", system="sys", prompt="p", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-4-hydrogen"
    # Đã vượt mốc cấu hình 3 requests (3 lỗi 503 + 1 OK = 4 RPD ước tính), nhưng Google chưa hề trả 429 -> không bị khóa!
    assert (keys[0], "gemini-4-hydrogen") not in client._exhausted
    assert client._key_rpd_counts[(keys[0], "gemini-4-hydrogen")] == 4
    assert client._key_ok_counts[(keys[0], "gemini-4-hydrogen")] == 1
    assert client._key_transient_counts[(keys[0], "gemini-4-hydrogen")] == 3

    # Khởi tạo client mới (giả lập khởi động lại server): giữ nguyên số liệu từng key và vẫn gọi tiếp được key này
    client2 = GeminiClient(cfg, keys)
    assert (keys[0], "gemini-4-hydrogen") not in client2._exhausted
    assert client2._key_rpd_counts[(keys[0], "gemini-4-hydrogen")] == 4
    assert client2._key_ok_counts[(keys[0], "gemini-4-hydrogen")] == 1

    details = get_key_rpd_details(cfg, api_keys=keys, live_client=client2)
    cell = details["keys"][0]["models"]["gemini-4-hydrogen"]
    assert cell["exhausted"] is False
    assert cell["ok_used"] == 1
    assert cell["err_503_used"] == 3
    assert cell["used"] == 4


def test_bug_035_explicit_rpm_429_uses_full_window_cooldown_and_records_exhaust_reason(tmp_path, monkeypatch):
    """BUG-035: Lỗi 429 RPM/TPM phải hạ nhiệt >= 65s (qua trọn cửa sổ 60s) và ghi rõ lý do khóa trong exhausted_meta."""
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaTestKey_RPM_0001", "AIzaTestKey_RPM_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    client_map = {}

    class Err429(Exception):
        status_code = 429

    def fake_get(k):
        return client_map.setdefault(k, object())

    mode = {"k1": "rpm"}

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        if k == keys[0] and mode["k1"] == "rpm":
            raise Err429("Quota exceeded for quota metric 'GenerateContentInputTokensPerModelPerMinute' (TPM)")
        if k == keys[0] and mode["k1"] == "daily":
            raise Err429("Rate limit exceeded for model (limit: 20 requests per day on Free Tier).")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    import time as _t
    t_before = _t.time()
    client.generate_json(step="label", system="sys", prompt="p1", schema={})
    cd_until = client._key_cooldown.get(keys[0], 0.0)
    assert cd_until - t_before >= 60.0  # đủ qua cửa sổ 60s của Google RPM/TPM

    # Khi 1 cặp (key, model) gặp 429 daily đủ 3 lần -> ghi rõ lý do trong _exhausted_meta và giữ qua restart
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    client._key_cooldown.clear()
    mode["k1"] = "daily"
    for _ in range(2):
        client._model_cursor["gemini-4-hydrogen"] = 0
        client.generate_json(step="label", system="sys", prompt="p2", schema={})
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    meta = client._exhausted_meta.get((keys[0], "gemini-4-hydrogen"))
    assert meta and meta["reason"] == "429_daily"
    assert "requests per day" in meta["error"].lower()

    client_reloaded = GeminiClient(cfg, keys)
    assert client_reloaded._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "429_daily"


def test_bug_035_per_key_rpd_details_api_unlock_and_probe(tmp_path, monkeypatch):
    """BUG-035: API /api/rpd/keys, /api/rpd/probe và /api/rpd/unlock hiển thị chi tiết từng key/model (không lộ key thật),
    đồng bộ cả RAM (_CACHED_CLIENT) lẫn quota_exhausted.json và tự mở khóa khi probe xác nhận Google còn RPD."""
    from types import SimpleNamespace
    import tomtat.services.batch_service as bs
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["AIzaSySecretKeyOne_AAAA", "AIzaSySecretKeyTwo_BBBB"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    old_cached = bs._CACHED_CLIENT
    old_keys = list(bs._CACHED_KEYS)
    try:
        bs._CACHED_CLIENT = None
        bs._CACHED_KEYS = []

        live = bs.make_client(cfg, force_mock=False)
        live._mark_exhausted(keys[0], "gemini-4-hydrogen", reason="429_daily", error="429 per day")
        live._record_request(keys[1], "gemini-4-hydrogen")

        app = create_app(cfg, mock=False)
        tc = app.test_client()

        r_keys = tc.get("/api/rpd/keys")
        assert r_keys.status_code == 200
        raw_json = r_keys.get_data(as_text=True)
        # Tuyệt đối không lộ API key thô ra API web
        for secret in keys:
            assert secret not in raw_json

        d = r_keys.get_json()
        assert d["key_count"] == 2
        row0, row1 = d["keys"]
        assert row0["key_label"] == "Key #1 (...AAAA)"
        assert row0["models"]["gemini-4-hydrogen"]["exhausted"] is True
        assert row0["models"]["gemini-4-hydrogen"]["reason_code"] == "429_daily"
        assert row1["models"]["gemini-4-hydrogen"]["exhausted"] is False
        assert row1["models"]["gemini-4-hydrogen"]["ok_used"] == 1

        # 1. Probe gặp 429 thật -> giữ nguyên trạng thái khóa và trả lỗi nguyên văn
        class Err429(Exception):
            status_code = 429

        probe_mode = {"mode": "429"}

        class FakeInteractions:
            def create(self, **kwargs):
                if probe_mode["mode"] == "429":
                    raise Err429("Rate limit exceeded (limit: 20 requests per day)")
                return SimpleNamespace(output_text="OK", status="completed")

        monkeypatch.setattr(live, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeInteractions()))
        r_p1 = tc.post("/api/rpd/probe", json={"key_id": row0["key_id"], "model": "gemini-4-hydrogen"})
        assert r_p1.status_code == 200
        p1 = r_p1.get_json()
        assert p1["outcome"] == "exhausted_rpd"
        assert p1["unlocked"] is False
        assert (keys[0], "gemini-4-hydrogen") in live._exhausted

        # 2. Probe trả 200 OK -> xác nhận thực tế vẫn còn RPD, tự mở khóa cả RAM và đĩa
        probe_mode["mode"] = "ok"
        r_p2 = tc.post("/api/rpd/probe", json={"key_id": row0["key_id"], "model": "gemini-4-hydrogen"})
        assert r_p2.status_code == 200
        p2 = r_p2.get_json()
        assert p2["outcome"] == "available"
        assert p2["unlocked"] is True
        assert (keys[0], "gemini-4-hydrogen") not in live._exhausted
        assert p2["details"]["keys"][0]["models"]["gemini-4-hydrogen"]["ok_used"] == 1

        # 3. Đánh dấu khóa lại rồi mở khóa qua /api/rpd/unlock
        live._mark_exhausted(keys[0], "gemini-3.8-flash", reason="429_rpm_3x", error="429 rpm")
        assert (keys[0], "gemini-3.8-flash") in live._exhausted
        r_unl = tc.post("/api/rpd/unlock", json={"key_id": row0["key_id"], "model": "gemini-3.8-flash"})
        assert r_unl.status_code == 200
        assert (keys[0], "gemini-3.8-flash") not in live._exhausted

        # 4. Trong chế độ --mock: /api/rpd/probe từ chối rõ ràng
        app_mock = create_app(cfg, mock=True)
        r_mock_p = app_mock.test_client().post("/api/rpd/probe", json={"key_id": row0["key_id"], "model": "gemini-4-hydrogen"})
        assert r_mock_p.status_code == 400
    finally:
        bs._CACHED_CLIENT = old_cached
        bs._CACHED_KEYS = old_keys


def test_bug_035_frontend_rpd_modal_and_cli_contract(tmp_path, monkeypatch, capsys):
    """BUG-035: Hợp đồng UI modal chi tiết RPD theo từng key/model và lệnh CLI `tomtat rpd`."""
    from tomtat import cli

    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-rpd-details"' in html
    assert 'id="rpd-models-list"' in html

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    modals_js = read_frontend_source("modals")
    assert "export async function openRpdModal" in modals_js
    assert "/api/rpd/keys" in modals_js
    assert "/api/rpd/unlock" in modals_js
    assert "/api/rpd/probe" in modals_js

    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert "openRpdModal" in app_js
    assert "btn-rpd-details" in app_js

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["AIzaCliTestKey_1111"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    monkeypatch.setattr("tomtat.config.load_config", lambda *a, **kw: cfg)

    rc = cli.main(["rpd"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Key #1 (...1111)" in out
    assert "gemini-4-hydrogen" in out


def test_bug_036_config_thinking_level_and_deadline_helpers(monkeypatch, tmp_path):
    import yaml
    from pathlib import Path
    from tomtat.llm.base import _is_server_deadline_exceeded, _is_timeout_error
    from tomtat.llm.gemini import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    cfg_path = PROJECT_ROOT / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["paths"] = {"work": str(tmp_path / "work")}
    g = cfg["gemini"]

    assert g["background_execution"] == "never"
    assert g["background_models"] == []
    assert int(g["background_min_timeout_s"]) == 540
    assert int(g["background_min_wait_s"]) == 900
    assert int(g["background_queue_timeout_s"]) == 300
    assert float(g["background_poll_interval_s"]) > 0
    assert int(g["model_timeout_outage_threshold"]) == 2
    assert float(g["model_timeout_outage_cooldown_s"]) >= 60
    assert g["thinking_level"] == {
        "label": "low",
        "extract": "medium",
        "label_extract": "medium",
        "abstract": "medium",
        "judge": "low",
    }
    assert g["thinking_level_by_model"] == {
        "gemini-3.5-flash-lite": {"abstract": "low"},
        "gemini-3.1-flash-lite": {"abstract": "low"},
    }

    exc_504 = RuntimeError(
        "InternalServerError: Error code: 504 - {'error': {'message': "
        "'Deadline expired before operation could complete.', 'code': 'deadline_exceeded'}}"
    )
    assert _is_timeout_error(exc_504) is True
    assert _is_server_deadline_exceeded(exc_504) is True
    assert _is_server_deadline_exceeded(RuntimeError("x"), status_code=504) is True
    exc_read = TimeoutError("read timed out")
    assert _is_timeout_error(exc_read) is True
    assert _is_server_deadline_exceeded(exc_read) is False

    client = GeminiClient(cfg, ["AIzaFakeKeyForTest036"])
    # Free Tier sạch: label/judge=low (giảm latency đồng bộ), extract/abstract=medium giữ chất lượng trích chọn & biên soạn
    for model_name in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        assert client._gen_config("label", model_name)["thinking_level"] == "low"
        assert client._gen_config("extract", model_name)["thinking_level"] == "medium"
        assert client._gen_config("abstract", model_name)["thinking_level"] == "medium"
        assert client._gen_config("judge", model_name)["thinking_level"] == "low"
    # Flash-Lite nâng riêng abstract lên low khi fallback sâu, còn judge/label/extract vẫn giữ minimal gốc nếu không override
    assert client._gen_config("abstract", "gemini-3.5-flash-lite")["thinking_level"] == "low"
    assert client._gen_config("abstract", "gemini-3.1-flash-lite")["thinking_level"] == "low"
    assert "thinking_level" not in client._gen_config("judge", "gemini-3.5-flash-lite")
    assert "thinking_level" not in client._gen_config("extract", "gemini-3.1-flash-lite")
    cfg["gemini"]["thinking_level_by_model"]["gemini-3.5-flash-lite"]["judge"] = "low"
    assert client._gen_config("judge", "gemini-3.5-flash-lite")["thinking_level"] == "low"


def test_bug_036_background_execution_polling_cancel_and_sync_fallback(monkeypatch, tmp_path):
    import threading
    import yaml
    from pathlib import Path
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm.base import LLMCancelledError, bind_cancel_event
    from tomtat.llm.gemini import GeminiClient
    from tomtat.services.file_service import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    cfg_app = load_config()
    cfg_app["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg_app.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["paths"] = dict(cfg_app["paths"])
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["models_chain"] = ["gemini-4-hydrogen"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_min_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["retry_delay_base_s"] = 0.0
    cfg["gemini"]["background_poll_interval_s"] = 0.01

    client = GeminiClient(cfg, ["AIzaFakeKeyForTest036B"])

    # Mock tối giản chỉ có create() -> không bật background để giữ tương thích test cũ
    mock_sync_only = SimpleNamespace(interactions=SimpleNamespace(create=lambda **kw: None))
    assert client._should_use_background(600.0, mock_sync_only) is False
    assert client._should_use_background(None, mock_sync_only) is False

    # Scenario 1: background=True + store=True + poll + transient GET retry + delete cleanup + FileService/UI log
    calls = []
    deleted = []
    get_attempt = {"n": 0}

    class FakeInteractionsPolling:
        def create(self, **kw):
            calls.append(dict(kw))
            return SimpleNamespace(id="inter-036-1", status="in_progress", output_text="")

        def get(self, *, id, timeout=None):
            get_attempt["n"] += 1
            if get_attempt["n"] == 1:
                return SimpleNamespace(id=id, status="in_progress", output_text="")
            if get_attempt["n"] == 2:
                raise ConnectionResetError("Connection reset by peer")
            return SimpleNamespace(
                id=id,
                status="completed",
                output_text='{"ok": true, "mode": "bg"}',
                usage=SimpleNamespace(total_input_tokens=10, total_output_tokens=5, total_thought_tokens=2),
            )

        def delete(self, *, id, timeout=None):
            deleted.append(id)

        def cancel(self, *, id, timeout=None):
            pass

    fake_sdk = SimpleNamespace(interactions=FakeInteractionsPolling())
    monkeypatch.setattr(client, "_get_or_create_client", lambda key: fake_sdk)
    fs = FileService(cfg_app)
    ws = fs.get_workspace("doc1")
    res = client.generate_json(
        step="abstract",
        system="sys",
        prompt="prompt",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "mode": {"type": "string"}}},
        log_dir=ws.logs_dir,
    )
    assert res.data == {"ok": True, "mode": "bg"}
    assert calls[0].get("background") is True
    assert calls[0].get("store") is True
    assert "inter-036-1" in deleted

    ui_logs = fs.get_file_logs("doc1")["logs"]
    assert ui_logs and any(lg.get("background") is True and lg.get("status") == "completed" for lg in ui_logs)
    modals_js = read_frontend_source("modals")
    assert "lg.background" in modals_js

    # Scenario 2: 400 unsupported background -> tự động fallback về sync store=False
    sync_fallback_calls = []

    class BadReq400(Exception):
        status_code = 400

    class FakeInteractionsUnsupported:
        def create(self, **kw):
            sync_fallback_calls.append(dict(kw))
            if kw.get("background"):
                raise BadReq400("400 INVALID_ARGUMENT: background parameter is not supported for this request")
            return SimpleNamespace(
                output_text='{"ok": true, "mode": "sync_fallback"}',
                usage=SimpleNamespace(total_input_tokens=5, total_output_tokens=3),
            )

        def get(self, *, id, timeout=None):
            raise AssertionError("should not poll")

        def delete(self, *, id, timeout=None):
            pass

        def cancel(self, *, id, timeout=None):
            pass

    monkeypatch.setattr(client, "_get_or_create_client", lambda key: SimpleNamespace(interactions=FakeInteractionsUnsupported()))
    res2 = client.generate_json(step="abstract", system="sys", prompt="prompt", schema={"type": "object"})
    assert res2.data == {"ok": True, "mode": "sync_fallback"}
    assert sync_fallback_calls[0].get("background") is True
    assert sync_fallback_calls[1].get("background") in (None, False)
    assert sync_fallback_calls[1].get("store") is False

    # Scenario 3: Hủy giữa lúc đang poll -> gọi interactions.cancel và ném LLMCancelledError
    cancelled_ids = []
    cancel_done = threading.Event()
    ev = threading.Event()

    class FakeInteractionsCancel:
        def create(self, **kw):
            return SimpleNamespace(id="inter-036-cancel", status="in_progress", output_text="")

        def get(self, *, id, timeout=None):
            ev.set()
            return SimpleNamespace(id=id, status="in_progress", output_text="")

        def cancel(self, *, id, timeout=None):
            cancelled_ids.append(id)
            cancel_done.set()

        def delete(self, *, id, timeout=None):
            pass

    monkeypatch.setattr(client, "_get_or_create_client", lambda key: SimpleNamespace(interactions=FakeInteractionsCancel()))
    try:
        with bind_cancel_event(ev):
            client.generate_json(
                step="abstract",
                system="sys",
                prompt="prompt",
                schema={"type": "object"},
            )
        assert False, "Expected LLMCancelledError"
    except LLMCancelledError:
        pass
    assert cancel_done.wait(timeout=2.0)
    assert "inter-036-cancel" in cancelled_ids


def test_bug_036_504_deadline_exceeded_fast_fallback_and_shared_outage_cooldown(monkeypatch, tmp_path):
    import yaml
    from pathlib import Path
    from types import SimpleNamespace
    from tomtat.llm.gemini import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["models_chain"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["timeout_s_by_model"] = {"gemini-4-hydrogen": 600, "gemini-3.8-flash": 420}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_min_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 1.0  # > 0.5 để bật outage tracking dùng chung
    cfg["gemini"]["retry_delay_base_s"] = 0.0
    cfg["gemini"]["background_poll_interval_s"] = 0.01
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test cơ chế 504 fast-fallback/outage khi tắt ưu tiên cạn RPD model chính

    client = GeminiClient(cfg, ["AIzaFakeKeyA", "AIzaFakeKeyB"])

    model_calls = []

    class FakeInteractions504ThenOk:
        def create(self, **kw):
            model = kw["model"]
            model_calls.append(model)
            if model == "gemini-4-hydrogen":
                return SimpleNamespace(id="inter-504", status="in_progress", output_text="")
            return SimpleNamespace(
                id="inter-ok",
                status="completed",
                output_text='{"summary": "ok"}',
                usage=SimpleNamespace(total_input_tokens=10, total_output_tokens=5),
            )

        def get(self, *, id, timeout=None):
            return SimpleNamespace(
                id=id,
                status="failed",
                errors=[{"code": "deadline_exceeded", "message": "Deadline expired before operation could complete."}],
            )

        def delete(self, *, id, timeout=None):
            pass

        def cancel(self, *, id, timeout=None):
            pass

    monkeypatch.setattr(client, "_get_or_create_client", lambda key: SimpleNamespace(interactions=FakeInteractions504ThenOk()))

    # Lần gọi #1: background 504 trên gemini-4-hydrogen -> fallback NGAY sang gemini-3.8-flash (không retry 600-810s nữa)
    out1 = client.generate_json(step="abstract", system="sys", prompt="p1", schema={"type": "object"})
    assert out1.data == {"summary": "ok"}
    assert out1.model == "gemini-3.8-flash"
    assert model_calls.count("gemini-4-hydrogen") == 1
    assert "gemini-3.8-flash" in model_calls

    # Lần gọi #2: tiếp tục 504 trên gemini-4-hydrogen -> đủ threshold=2 -> kích hoạt outage cooldown dùng chung
    model_calls.clear()
    out2 = client.generate_json(step="abstract", system="sys", prompt="p2", schema={"type": "object"})
    assert out2.data == {"summary": "ok"}
    assert model_calls.count("gemini-4-hydrogen") == 1
    assert client._model_outage_until.get("gemini-4-hydrogen", 0.0) > 0.0

    # Lần gọi #3 (ví dụ lần tạo nháp 2 hoặc luồng khác): bỏ qua luôn gemini-4-hydrogen trong thời gian cooldown
    model_calls.clear()
    out3 = client.generate_json(step="abstract", system="sys", prompt="p3", schema={"type": "object"})
    assert out3.data == {"summary": "ok"}
    assert "gemini-4-hydrogen" not in model_calls
    assert model_calls == ["gemini-3.8-flash"]

    # Scenario phụ: chế độ sync-only (không bật background) gặp 504 trực tiếp ở model 600s cũng fallback ngay
    client._model_outage_until.clear()
    client._model_timeout_streak.clear()
    model_calls.clear()

    class Err504(Exception):
        status_code = 504

    class FakeSync504ThenOk:
        def create(self, **kw):
            model = kw["model"]
            model_calls.append(model)
            if model == "gemini-4-hydrogen":
                raise Err504(
                    "InternalServerError: Error code: 504 - {'error': {'message': "
                    "'Deadline expired before operation could complete.', 'code': 'deadline_exceeded'}}"
                )
            return SimpleNamespace(
                output_text='{"summary": "sync_ok"}',
                usage=SimpleNamespace(total_input_tokens=8, total_output_tokens=4),
            )

    monkeypatch.setattr(client, "_get_or_create_client", lambda key: SimpleNamespace(interactions=FakeSync504ThenOk()))
    out4 = client.generate_json(step="abstract", system="sys", prompt="p4", schema={"type": "object"})
    assert out4.data == {"summary": "sync_ok"}
    assert out4.model == "gemini-3.8-flash"
    assert model_calls.count("gemini-4-hydrogen") == 1
    assert "gemini-3.8-flash" in model_calls


def test_bug_037_rpm_sliding_window_persists_across_restart_and_log_reconciliation(tmp_path, monkeypatch):
    """BUG-037: Cửa sổ trượt RPM (~62.5s) phải bền vững qua khởi động lại (recent_rpm_ts) và
    tự khôi phục từ log khi server sập giữa chừng; log skipped không chiếm RPM."""
    import json
    import time as _t
    from tomtat.llm.gemini import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["AIzaTestKey_RpmWin_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0  # cô lập để kiểm tra riêng cửa sổ trượt 60s+ RPM
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}

    # 1. Đặt đủ 5 lượt trong 60s ở client1 -> lưu recent_rpm_ts -> client2 (sau restart) phải chặn >= 60s
    client1 = GeminiClient(cfg, keys)
    for idx in range(5):
        k, _, w, _ = client1._acquire_paced_key_client_with_ts("gemini-4-hydrogen")
        assert k == keys[0]
        assert w == 0.0, f"Lượt {idx + 1}/5 đáng lẽ chạy ngay"

    saved = json.loads(client1._exhausted_file.read_text(encoding="utf-8"))
    assert saved.get("recent_rpm_ts"), "quota_exhausted.json phải lưu recent_rpm_ts"

    client2 = GeminiClient(cfg, keys)
    _, _, w6, _ = client2._acquire_paced_key_client_with_ts("gemini-4-hydrogen")
    assert w6 >= 60.0, f"Sau restart client2 phải giữ trọn cửa sổ RPM > 60s, nhưng wait={w6:.2f}s"

    # 2. Mô phỏng sập server trước khi lưu quota_exhausted.json -> khôi phục từ started_epoch trong log
    client2._exhausted_file.unlink(missing_ok=True)
    log_dir = tmp_path / "work" / "D01" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    now = _t.time()
    for i in range(5):
        lp = log_dir / f"20260101-16000{i}_000{i}_label.json"
        lp.write_text(
            json.dumps({
                "model": "gemini-4-hydrogen",
                "key_label": "Key #1 (...0001)",
                "started_at": "2026-01-01T16:00:00",
                "started_epoch": now - 6.0 + i * 0.4,
                "in_progress": False,
                "status": "completed",
            }),
            encoding="utf-8",
        )
    # Bản ghi bị skipped khi chờ không được tính chiếm slot RPM
    (log_dir / "20260101-160009_0009_label.json").write_text(
        json.dumps({
            "model": "gemini-4-hydrogen",
            "key_label": "Key #1 (...0001)",
            "started_at": "2026-01-01T16:00:09",
            "started_epoch": now - 1.0,
            "in_progress": False,
            "status": "skipped",
            "action": "requeue_after_wait",
        }),
        encoding="utf-8",
    )

    client3 = GeminiClient(cfg, keys)
    assert len(client3._model_rpm_tracker.get((keys[0], "gemini-4-hydrogen"), [])) == 5
    _, _, w_crash, _ = client3._acquire_paced_key_client_with_ts("gemini-4-hydrogen")
    assert w_crash >= 53.0, f"Khôi phục từ log phải đợi hết cửa sổ RPM còn lại (~56s), nhận {w_crash:.2f}s"


def test_bug_037_paced_continuation_hops_and_probe_rpm_protection(tmp_path, monkeypatch):
    """BUG-037: Khi SDK hỗ trợ automatic_continuation, client phải tắt tự động bắn hop liên thanh,
    tự chờ min_interval_s giữa các continuation hop, đếm đủ số hop vào RPM/RPD (kể cả khi hop 2 lỗi),
    và probe_key_model phải tuân thủ RPM pacing + không ghi trùng timestamp."""
    import json
    import time as _t
    from types import SimpleNamespace
    from tomtat.llm.base import get_key_rpd_details
    from tomtat.llm.gemini import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["AIzaTestKey_Cont_1111"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = []
    cfg["gemini"]["models_chain"] = ["gemini-4-hydrogen"]
    cfg["gemini"]["max_rounds_per_model"] = 1
    cfg["gemini"]["min_interval_s"] = {"gemini-4-hydrogen": 0.18}
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["background_execution"] = "never"
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    hop_calls: list[dict] = []

    class FakeSdkContInteractions:
        def __init__(self):
            self.fail_second_hop = False

        def create(self, *, automatic_continuation=None, **body):
            hop_calls.append({"t": _t.monotonic(), "auto": automatic_continuation, "body": dict(body)})
            if body.get("continuation_token") == "tok-hop-2":
                if self.fail_second_hop:
                    class Err503(Exception):
                        status_code = 503
                    raise Err503("503 high demand on hop 2")
                return SimpleNamespace(
                    id="inter-hop-2",
                    status="completed",
                    output_text="true}",
                    usage=SimpleNamespace(total_input_tokens=5, total_output_tokens=3),
                    continuation_ids=["inter-hop-1", "inter-hop-2"],
                )
            return SimpleNamespace(
                id="inter-hop-1",
                status="requires_continuation",
                continuation_token="tok-hop-2",
                output_text='{"ok": ',
                usage=SimpleNamespace(total_input_tokens=5, total_output_tokens=2),
                continuation_ids=["inter-hop-1"],
            )

    fake_inter = FakeSdkContInteractions()
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=fake_inter))

    # 1. Thành công qua 2 continuation hop -> giãn nhịp >= 0.16s giữa 2 hop và cộng đủ 2 OK RPD
    log_dir = tmp_path / "work" / "C01" / "logs"
    res = client.generate_json(step="label", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert res.data == {"ok": True}
    assert len(hop_calls) == 2
    assert hop_calls[0]["auto"] is False and hop_calls[1]["auto"] is False
    assert hop_calls[1]["body"].get("continuation_token") == "tok-hop-2"
    assert hop_calls[1]["t"] - hop_calls[0]["t"] >= 0.15
    assert client._key_ok_counts[(keys[0], "gemini-4-hydrogen")] == 2
    assert client._key_rpd_counts[(keys[0], "gemini-4-hydrogen")] == 2
    assert len(client._model_rpm_tracker[(keys[0], "gemini-4-hydrogen")]) == 2

    # 2. Hop 2 gặp 503 -> hop 1 hoàn tất vẫn được tính OK (1) + hop 2 lỗi tính transient (1), tổng thêm 2
    hop_calls.clear()
    fake_inter.fail_second_hop = True
    try:
        client.generate_json(step="label", system="sys", prompt="p2", schema={}, log_dir=log_dir, attempt=2)
    except Exception:
        pass
    assert client._key_ok_counts[(keys[0], "gemini-4-hydrogen")] == 3
    assert client._key_transient_counts[(keys[0], "gemini-4-hydrogen")] == 1
    assert client._key_rpd_counts[(keys[0], "gemini-4-hydrogen")] == 4

    details = get_key_rpd_details(cfg, api_keys=keys)
    cell = details["keys"][0]["models"]["gemini-4-hydrogen"]
    assert cell["ok_used"] == 3
    assert cell["transient_used"] == 1
    assert cell["used"] == 4

    # 3. probe_key_model tuân thủ RPM pacing (min_interval_s) và không đếm trùng timestamp vào tracker
    probe_times: list[float] = []

    class FakeProbeInteractions:
        def __init__(self):
            self.n = 0

        def create(self, *, automatic_continuation=None, **body):
            self.n += 1
            probe_times.append(_t.monotonic())
            if self.n == 2:
                class Err429Qps(Exception):
                    status_code = 429
                raise Err429Qps("429 query-per-second limit on near-identical request payloads")
            return SimpleNamespace(output_text="OK", status="completed")

    fake_probe = FakeProbeInteractions()
    cfg_probe = dict(cfg)
    cfg_probe["paths"] = {"work": str(tmp_path / "work_probe")}
    client_probe = GeminiClient(cfg_probe, keys)
    client_probe._key_qps_counts.clear()
    monkeypatch.setattr(client_probe, "_get_or_create_client", lambda k: SimpleNamespace(interactions=fake_probe))

    r1 = client_probe.probe_key_model(keys[0], "gemini-4-hydrogen")
    r2 = client_probe.probe_key_model(keys[0], "gemini-4-hydrogen")
    assert r1["outcome"] == "available"
    assert r2["outcome"] == "rate_limited_qps"
    assert len(probe_times) == 2
    assert probe_times[1] - probe_times[0] >= 0.15
    assert len(client_probe._model_rpm_tracker[(keys[0], "gemini-4-hydrogen")]) == 2
    assert client_probe._key_qps_counts[(keys[0], "gemini-4-hydrogen")] == 1


def test_bug_037_qps_429_surfaced_in_rpd_details_ui_and_cli(tmp_path, monkeypatch):
    """BUG-037: Web/API/CLI giữ nguyên `used` tương thích cũ nhưng phải công khai `qps_429_count` và
    `total_sent_with_qps` ở cả ma trận lẫn banner giải thích chênh lệch 24h / QPS / Project."""
    import json
    from tomtat.llm.base import get_key_rpd_details
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["AIzaTestKey_Qps_AAAA", "AIzaTestKey_Qps_BBBB"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    log_dir = tmp_path / "work" / "Q01" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # Key #1 trên 3.6-flash gặp 1 lần 429 QPS; trên 3.8-flash gặp 1 lần 503 + 1 lần QPS
    (log_dir / "20260101-160001_0001_extract.json").write_text(
        json.dumps({
            "model": "gemini-3.6-flash",
            "key_label": "Key #1 (...AAAA)",
            "started_at": "2026-01-01T16:00:01",
            "in_progress": False,
            "status": "error",
            "action": "backoff_payload_qps",
            "error": "429 query-per-second limit",
        }),
        encoding="utf-8",
    )
    (log_dir / "20260101-160002_0002_extract.json").write_text(
        json.dumps({
            "model": "gemini-3.8-flash",
            "key_label": "Key #1 (...AAAA)",
            "started_at": "2026-01-01T16:00:02",
            "in_progress": False,
            "status": "error",
            "action": "next_key",
            "error": "503 high demand",
        }),
        encoding="utf-8",
    )
    (log_dir / "20260101-160003_0003_extract.json").write_text(
        json.dumps({
            "model": "gemini-3.8-flash",
            "key_label": "Key #1 (...AAAA)",
            "started_at": "2026-01-01T16:00:03",
            "in_progress": False,
            "status": "error",
            "action": "backoff_payload_qps",
            "error": "429 near-identical request payloads",
        }),
        encoding="utf-8",
    )

    details = get_key_rpd_details(cfg, api_keys=keys)
    c36 = details["keys"][0]["models"]["gemini-3.6-flash"]
    assert c36["used"] == 0
    assert c36["qps_429_count"] == 1
    assert c36["total_sent_with_qps"] == 1

    c38 = details["keys"][0]["models"]["gemini-3.8-flash"]
    assert c38["used"] == 1
    assert c38["qps_429_count"] == 1
    assert c38["total_sent_with_qps"] == 2
    assert details["keys"][0]["total_qps_429"] == 2
    assert details["keys"][0]["total_sent_with_qps"] == 3

    models_by_name = {m["model"]: m for m in details["models"]}
    assert models_by_name["gemini-3.6-flash"]["qps_429_used"] == 1
    assert models_by_name["gemini-3.6-flash"]["total_sent_with_qps"] == 1

    app = create_app(cfg, mock=True)
    d_api = app.test_client().get("/api/rpd/keys").get_json()
    assert d_api["keys"][0]["models"]["gemini-3.6-flash"]["total_sent_with_qps"] == 1

    modals_js = read_frontend_source("modals")
    assert "total_sent_with_qps" in modals_js
    assert "qps_429_count" in modals_js
    assert "24 giờ trượt" in modals_js
    assert "Project" in modals_js


def test_bug_039_waking_threads_recheck_global_qps_cooldown_and_restagger_dispatch(tmp_path, monkeypatch):
    """BUG-039: Khi luồng 1 thức dậy gọi API và gặp 429 QPS (đẩy _global_qps_next_ts ra xa),
    các luồng 2, 3 đang ngủ trong eff_wait_s khi thức dậy bắt buộc phải kiểm tra lại _global_qps_next_ts,
    đặt lại slot giãn nhịp qua _reserve_gateway_wait và chờ hết thời gian hạ nhiệt thay vì bắn bồi
    vào cổng Google đang phạt QPS; đồng thời _touch_payload_gap_after_failure giữ khoảng cách sau lượt lỗi chậm."""
    import threading
    import time as _time

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"key_b39_{i:02d}" for i in range(1, 7)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.08
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.07
    cfg["gemini"]["qps_global_cooldown_s"] = 0.32

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 1. _touch_payload_gap_after_failure đẩy _payload_next_ts tính từ thời điểm kết thúc lượt lỗi
    cfg_prod = load_config()
    cfg_prod["paths"] = {"work": str(tmp_path / "work_prod")}
    client_prod = GeminiClient(cfg_prod, keys)
    sig_demo = "demo_payload_sig"
    client_prod._payload_next_ts[sig_demo] = _time.time() - 5.0  # mô phỏng lượt gọi background chạy lâu đã trôi qua mốc cũ
    t_before_touch = _time.time()
    client_prod._touch_payload_gap_after_failure(sig_demo)
    assert client_prod._payload_next_ts[sig_demo] >= t_before_touch + 3.5

    # 2. Mô phỏng 3 luồng cùng đặt chỗ và đi ngủ; luồng đầu tiên thức dậy gặp 429 QPS ->
    #    2 luồng đang ngủ dở khi tỉnh dậy phải nhận biết _global_qps_next_ts mới và tự giãn nhịp chờ tiếp
    call_events: list[tuple[str, float, int]] = []
    ev_lock = threading.Lock()
    qps_hit_at: list[float] = []

    class ErrQPS(Exception):
        status_code = 429

    def simulated_call(model_name, step, system, prompt, schema, client=None):
        now_m = _time.monotonic()
        with ev_lock:
            idx = len(call_events) + 1
            tag = "W0" if "DOC_0" in prompt else ("W1" if "DOC_1" in prompt else "W2")
            call_events.append((tag, now_m, idx))
            if idx == 1:
                qps_hit_at.append(now_m)
                raise ErrQPS(
                    "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or "
                    "near-identical request payloads has been exceeded.', 'code': 'too_many_requests'}}"
                )
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", simulated_call)

    barrier = threading.Barrier(3)
    results: list[str] = []

    def _worker(w_idx: int):
        barrier.wait()
        if w_idx > 0:
            # Đảm bảo W1, W2 đặt chỗ ngay sau W0 và đang nằm ngủ trong while rem_wait_s > 0 khi W0 chạm 429 QPS
            _time.sleep(0.01 * w_idx)
        res = client.generate_json(
            step="label",
            system="sys",
            prompt=f"DOC_{w_idx}",
            schema={},
            log_dir=tmp_path / "work" / f"S8721{w_idx}" / "logs",
        )
        results.append(res.model)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(results) == 3
    assert len(qps_hit_at) == 1
    t_qps = qps_hit_at[0]
    after_qps_times = sorted(t for _tag, t, idx in call_events if idx > 1)
    assert len(after_qps_times) == 3
    # Không luồng nào đang ngủ được phép bắn bồi ngay 0.07s sau khi W0 bị 429 QPS; tất cả phải đợi qua qps_global_cooldown_s
    assert after_qps_times[0] - t_qps >= 0.25
    # Và khi hết hạn QPS cooldown, các luồng thức dậy cũng phải được tái giãn nhịp cách nhau >= global_min_dispatch_interval_s
    assert after_qps_times[1] - after_qps_times[0] >= 0.05
    assert after_qps_times[2] - after_qps_times[1] >= 0.05


def test_bug_039_multi_point_payload_differentiation_and_clean_logs(tmp_path, monkeypatch):
    """BUG-039 -> cập nhật BUG-049: Payload gửi lên Gemini (system_instruction & prompt) phải giữ nguyên sạch 100%,
    không chèn tiền tố/hậu tố giả hay đảo thứ tự section/ví dụ bộ nhớ, đồng thời bản log JSON trên đĩa giữ nguyên sạch."""
    import json

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["key_diff_01", "key_diff_02"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    client = GeminiClient(cfg, keys)

    raw_system = "Bạn là chuyên gia biên tập tiếng Việt.\n" + ("Quy tắc hệ thống chuẩn. " * 20)
    raw_prompt_base = (
        "# NHIỆM VỤ: PHÂN LOẠI PHONG CÁCH VĂN BẢN\n"
        "Hướng dẫn phân loại chi tiết cho toàn bộ các hồ sơ.\n\n"
        "## KINH NGHIỆM RÚT RA TỪ CÁC BÀI NGƯỜI DUYỆT ĐÃ CHỐT TRƯỚC ĐÂY\n"
        "- Bài M10001: Ví dụ mẫu số 1 về phong cách hành chính.\n"
        "- Bài M10002: Ví dụ mẫu số 2 về phong cách báo chí - công luận.\n"
        "- Bài M10003: Ví dụ mẫu số 3 về phong cách chính luận.\n"
        "- Bài M10004: Ví dụ mẫu số 4 về phong cách khoa học.\n\n"
        "## DỮ LIỆU ĐẦU VÀO\n"
    )
    prompt_f1 = raw_prompt_base + ("Nội dung văn bản hồ sơ S87212 cần phân loại. " * 15)
    prompt_f2 = raw_prompt_base + ("Nội dung văn bản hồ sơ S87217 cần phân loại. " * 15)
    assert len(prompt_f1) >= 600

    # 1. Các lần gọi không bị chèn thẻ giả hay biến đổi nội dung giữa các hồ sơ
    sys1, prm1 = client._differentiate_request_payload(
        "label",
        raw_system,
        prompt_f1,
        cur_model="gemini-4-hydrogen",
        key_lbl="Key #1 (...f_01)",
        net_try=1,
        attempt=1,
        global_qps_hits=0,
        qps_pass=0,
        log_dir=tmp_path / "work" / "S87212" / "logs",
    )
    sys2, prm2 = client._differentiate_request_payload(
        "label",
        raw_system,
        prompt_f2,
        cur_model="gemini-4-hydrogen",
        key_lbl="Key #2 (...f_02)",
        net_try=1,
        attempt=1,
        global_qps_hits=0,
        qps_pass=0,
        log_dir=tmp_path / "work" / "S87217" / "logs",
    )
    assert sys1 == raw_system and sys2 == raw_system
    assert prm1 == prompt_f1 and prm2 == prompt_f2

    # 2. Khi retry cũng giữ nguyên prompt sạch, không xoay ví dụ hay chèn thẻ phiên thử lại
    _sys1_retry, prm1_retry = client._differentiate_request_payload(
        "label",
        raw_system,
        prompt_f1,
        cur_model="gemini-4-hydrogen",
        key_lbl="Key #2 (...f_02)",
        net_try=2,
        attempt=1,
        global_qps_hits=0,
        qps_pass=0,
        log_dir=tmp_path / "work" / "S87212" / "logs",
    )
    assert _sys1_retry == raw_system
    assert prm1_retry == prompt_f1

    # 3. Khi gọi qua generate_json, cả _call_once lẫn log JSON đều giữ nguyên prompt/system gốc sạch
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    client_run = GeminiClient(cfg, keys)
    monkeypatch.setattr(client_run, "_get_or_create_client", lambda k: object())
    sent_calls: list[tuple[str, str]] = []

    class Err503(Exception):
        status_code = 503

    def fail_503_then_ok(model_name, step, system, prompt, schema, client=None):
        sent_calls.append((system, prompt))
        if len(sent_calls) == 1:
            raise Err503("503 Service Unavailable")
        return '{"label": "hành chính"}', {}, "completed"

    monkeypatch.setattr(client_run, "_call_once", fail_503_then_ok)
    monkeypatch.setattr(client_run, "_touch_payload_gap_after_failure", lambda sig: None)
    client_run.backoff_base = 0.01
    client_run.backoff_max = 0.6

    log_dir = tmp_path / "work" / "S87212" / "logs"
    res = client_run.generate_json(
        step="label",
        system=raw_system,
        prompt=prompt_f1,
        schema={},
        log_dir=log_dir,
        attempt=1,
    )
    assert res.data == {"label": "hành chính"}
    assert len(sent_calls) == 2
    assert sent_calls[0] == (raw_system, prompt_f1)
    assert sent_calls[1] == (raw_system, prompt_f1)

    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert len(logs) == 2
    assert logs[0]["system"] == raw_system
    assert logs[0]["prompt"] == prompt_f1
    assert logs[1]["system"] == raw_system
    assert logs[1]["prompt"] == prompt_f1


def test_bug_039_zero_quota_limit_immediate_exhaustion_and_qps_recovery_rounds(tmp_path, monkeypatch):
    """BUG-039:
    1. Khi Google trả 429 không phải RPM vùng kèm `'quota_limit_value': '0'` (project/model bị khóa
       hạn mức = 0), phải đánh dấu hết RPD ngay ở lượt đầu tiên (strikes=3, reason='429_daily')
       thay vì bắn lặp lại qua hàng chục key chết. (Lưu ý: trường hợp 'Request limit per minute
       for a region' / ApiRequestsPerMinutePerProjectPerRegion được xử lý riêng theo BUG-040 là
       cooldown RPM theo vùng, không khóa RPD ngày.)
    2. Khi cả chuỗi model đều bị 429 QPS ở vòng đầu nhưng các key vẫn còn RPD, generate_json phải thực hiện
       vòng phục hồi QPS (max_qps_recovery_rounds) và hoàn tất bước xử lý thay vì làm gãy file."""
    import json

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["key_zero_17", "key_good_30"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["models_chain"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.02
    cfg["gemini"]["backoff_max_s"] = 0.8
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.05
    cfg["gemini"]["max_qps_recovery_rounds"] = 2
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    zero_quota_msg = (
        "RateLimitError: Error code: 429 - {'error': {'message': \"Quota exceeded for quota metric "
        "'Generate content requests per project' of service 'generativelanguage.googleapis.com' for "
        "consumer 'project_number:1089143949236'.\", 'code': 'rate_limit_exceeded', 'details': [{'@type': "
        "'type.googleapis.com/google.rpc.ErrorInfo', 'metadata': {'quota_limit_value': '0', 'quota_limit': "
        "'GenerateRequestsPerProjectPerModel'}}]}}"
    )

    # Phần 1: Key #1 trả về quota_limit_value='0' -> khóa ngay ở lần thử đầu tiên (không chờ 3 strikes)
    tried_keys: list[str] = []

    def zero_then_good(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        tried_keys.append(cur_k)
        if cur_k == "key_zero_17":
            raise Err429(zero_quota_msg)
        return '{"ok": "from_good_key"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", zero_then_good)
    log_dir_z = tmp_path / "work" / "Z01" / "logs"
    res_z = client.generate_json(step="label", system="sys", prompt="test_zero", schema={}, log_dir=log_dir_z)
    assert res_z.data == {"ok": "from_good_key"}
    assert tried_keys == ["key_zero_17", "key_good_30"]
    assert ("key_zero_17", "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[("key_zero_17", "gemini-4-hydrogen")]["reason"] == "429_daily"
    z_logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_z.glob("*.json"))]
    assert z_logs[0]["action"] == "mark_exhausted_rpd"
    assert z_logs[0]["strikes_429"] == 3

    # Phần 2: Khi toàn bộ chuỗi model đều bị 429 QPS ở vòng đầu (2 model x 3 = 6 lần khi tắt prioritize_primary_model_rpd),
    #         vòng phục hồi QPS (qps_pass=1) tự đợi hạ nhiệt cổng và thử lại thành công mà không làm gãy file
    client.unlock_quota()
    client.prioritize_primary_model_rpd = False
    qps_calls: list[str] = []
    qps_msg = (
        "RateLimitError: Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical "
        "or near-identical request payloads has been exceeded. See https://ai.dev/rate-limit to manage your rate "
        "limits.', 'code': 'too_many_requests'}}"
    )

    def storm_qps_then_recover(model_name, step, system, prompt, schema, client=None):
        qps_calls.append(model_name)
        # Cả 2 model trong chuỗi đều dính 3 lần 429 QPS ở qps_pass=0 (tổng 6 lần)
        if len(qps_calls) <= 6:
            raise Err429(qps_msg)
        return '{"recovered": true}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", storm_qps_then_recover)
    log_dir_rec = tmp_path / "work" / "REC01" / "logs"
    res_rec = client.generate_json(
        step="label",
        system="sys",
        prompt="doc_recover",
        schema={},
        log_dir=log_dir_rec,
    )
    assert res_rec.data == {"recovered": True}
    assert res_rec.model == "gemini-4-hydrogen"
    assert len(qps_calls) == 7
    assert len(client._exhausted) == 0
    rec_logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_rec.glob("*.json"))]
    assert len(rec_logs) == 7
    assert all(lg["action"] == "backoff_payload_qps" for lg in rec_logs[:6])
    assert rec_logs[6]["status"] == "completed"


def test_bug_040_regional_per_minute_429_does_not_exhaust_keys_across_models(tmp_path, monkeypatch):
    """BUG-040 (R1): Lỗi 429 'Request limit per minute for a region' (cả khi có lẫn không có
    `'quota_limit_value': '0'`) trên `gemini-4-hydrogen` và toàn bộ model fallback KHÔNG bao giờ được
    tính strike hay khóa RPD ngày; phải đặt cooldown, đếm riêng và xoay vòng sang key/model khỏe."""
    from types import SimpleNamespace
    from tomtat.llm.base import _is_regional_rpm_429

    # Kiểm tra bộ phân loại _is_regional_rpm_429
    assert _is_regional_rpm_429(_REGIONAL_RPM_429_WITH_ZERO.lower()) is True
    assert _is_regional_rpm_429(_REGIONAL_RPM_429_NO_ZERO.lower()) is True
    assert _is_regional_rpm_429("quota exceeded for quota metric 'generaterequestsperminuteperprojectpermodel'") is False
    assert _is_regional_rpm_429("429 rpm") is False
    assert _is_regional_rpm_429("request limit per minute for a region (requests per day)") is False

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaRegTestKey_0001", "AIzaRegTestKey_0002", "AIzaRegTestKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    cfg["gemini"]["model"] = all_models[0]
    cfg["gemini"]["fallback_models"] = all_models[1:]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test 429 regional RPM xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    # 1. Key #1 (0 RPD used) gặp regional RPM 429 (không phải quota_limit_value='0') >= 4 lần trên mỗi model -> vẫn KHÔNG bị khóa RPD
    outcomes: dict[tuple[str, str], str] = {}

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        act = outcomes.get((model_name, cur_k), "ok")
        if act in ("reg_zero", "reg_no_zero"):
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": true}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    for m_idx, target_m in enumerate(all_models):
        outcomes.clear()
        for prev_m in all_models[:m_idx]:
            for k in keys:
                outcomes[(prev_m, k)] = "reg_no_zero"
        outcomes[(target_m, keys[0])] = "reg_no_zero"
        for _ in range(4):
            client._model_cursor[target_m] = 0
            res = client.generate_json(step="label", system="sys", prompt=f"p_{m_idx}", schema={})
            assert res.model == target_m
            assert res.data == {"ok": True}

    for m in all_models:
        assert (keys[0], m) not in client._exhausted
        assert (keys[0], m) not in client._exhausted_meta
        assert client._idle_429_strikes.get((keys[0], m), 0) == 0
        assert client._key_regional_rpm_counts.get((keys[0], m), 0) >= 4

    # 2. Khi toàn bộ key trên gemini-4-hydrogen gặp regional RPM 429 trong 1 vòng -> xoay ngay sang fallback model
    calls_rot: list[tuple[str, str]] = []

    def rot_call_once(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        calls_rot.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "fallback"}', {}, "completed"

    client.unlock_quota()
    monkeypatch.setattr(client, "_call_once", rot_call_once)
    res_rot = client.generate_json(step="label", system="sys", prompt="rot", schema={})
    assert res_rot.model == "gemini-3.8-flash"
    assert res_rot.data == {"ok": "fallback"}
    # Chỉ thử đúng 1 vòng (3 key) trên gemini-4-hydrogen rồi chuyển sang 3.8-flash (không lặp 3 vòng vô ích)
    h_calls = [c for c in calls_rot if c[0] == "gemini-4-hydrogen"]
    assert len(h_calls) == len(keys)
    assert len(client._exhausted) == 0

    # 3. Khi mọi model tạm thời dính regional RPM 429 ở vòng 0 rồi hết ở vòng phục hồi -> vẫn thành công
    pass_calls = {"n": 0}

    def transient_all_models_regional(model_name, step, system, prompt, schema, client=None):
        pass_calls["n"] += 1
        # Pass 0: toàn bộ 5 model x 3 key = 15 lần đầu đều trả regional RPM 429
        if pass_calls["n"] <= len(all_models) * len(keys):
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "recovered_after_round"}', {}, "completed"

    client.unlock_quota()
    monkeypatch.setattr(client, "_call_once", transient_all_models_regional)
    res_rec = client.generate_json(step="label", system="sys", prompt="rec", schema={})
    assert res_rec.data == {"ok": "recovered_after_round"}
    assert len(client._exhausted) == 0

    # 4. Kiểm tra cooldown >= 65s và probe_key_model khi _COOLDOWN_S = 30.0 (lỗi RPM vùng không chứa quota=0)
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    client.unlock_quota()

    class ProbeInteractions:
        def create(self, **kwargs):
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=ProbeInteractions()))
    t_before = __import__("time").time()
    probe_res = client.probe_key_model(keys[0], "gemini-4-hydrogen")
    assert probe_res["outcome"] == "rate_limited_regional_rpm"
    assert probe_res["unlocked"] is False
    assert (keys[0], "gemini-4-hydrogen") not in client._exhausted
    assert client._key_cooldown.get(keys[0], 0.0) - t_before >= 60.0


def test_bug_040_preserves_401_403_and_genuine_daily_rpd_exhaustion(tmp_path, monkeypatch):
    """BUG-040 (R1 AC2): Không phá vỡ xử lý 401/403 (khóa toàn bộ model) và 429 RPD ngày thật."""
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [
        "AIzaMixedKey_Reg_0001",
        "AIzaMixedKey_Auth0002",
        "AIzaMixedKey_Day_0003",
        "AIzaMixedKey_Good0004",
    ]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class FakeHttpErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    def mixed_call(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client, "_tls_call_key", None)
        k_val = getattr(client_ref, "_tls_call_key").value
        if k_val == keys[0]:
            raise FakeHttpErr(429, _REGIONAL_RPM_429_NO_ZERO)
        if k_val == keys[1]:
            raise FakeHttpErr(403, "PERMISSION_DENIED: API key not valid")
        if k_val == keys[2]:
            raise FakeHttpErr(
                429,
                "Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier).",
            )
        return '{"ok": "good"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", mixed_call)

    for _ in range(3):
        client._model_cursor["gemini-4-hydrogen"] = 0
        res = client.generate_json(step="label", system="sys", prompt="p_mix", schema={})
        assert res.data == {"ok": "good"}

    # Key 0 (regional RPM): không bị khóa
    assert (keys[0], "gemini-4-hydrogen") not in client._exhausted
    # Key 1 (401/403): khóa toàn bộ mọi model
    for m in client._all_configured_models():
        assert (keys[1], m) in client._exhausted
        assert client._exhausted_meta[(keys[1], m)]["reason"] == "invalid_key"
    # Key 2 (daily RPD thật): khóa riêng trên gemini-4-hydrogen với reason='429_daily'
    assert (keys[2], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[2], "gemini-4-hydrogen")]["reason"] == "429_daily"
    assert (keys[2], "gemini-3.8-flash") not in client._exhausted


def test_bug_040_persisted_quota_state_recovers_false_regional_429_locks_only(tmp_path, monkeypatch):
    """BUG-040 (R2): Khi nạp lại `quota_exhausted.json` (cả schema_version=2 lẫn schema_version=1),
    tự động mở khóa các cặp bị khóa oan (và strikes_429) do 'Request limit per minute for a region',
    đồng thời giữ nguyên khóa đối với 401/403, RPD ngày thật và 429 RPM không phải theo vùng."""
    import json
    from tomtat.llm import get_key_rpd_details, get_rpd_status

    cycle_date = "2026-11-21"
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cycle_date)
    keys = [
        "AIzaRecKey_RegRpm_0001",
        "AIzaRecKey_RegZer_0002",
        "AIzaRecKey_Daily__0003",
        "AIzaRecKey_Rpm3x__0004",
        "AIzaRecKey_Auth___0005",
    ]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    work_dir = tmp_path / "work"
    cfg["paths"] = {"work": str(work_dir)}
    logs_dir = work_dir / "S87168" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    def write_log_file(fn, model, key_idx, tail, action, err):
        (logs_dir / fn).write_text(
            json.dumps({
                "model": model,
                "key_label": f"Key #{key_idx} (...{tail})",
                "action": action,
                "error": err,
                "in_progress": False,
                "phase": "done",
                "started_at": f"{cycle_date}T16:23:00",
            }),
            encoding="utf-8",
        )

    # Log thực tế: Key #1 & #2 gặp Request limit per minute for a region (có quota_limit_value='0')
    write_log_file(
        "20261121-162301-000001_label_1_t1.json",
        "gemini-4-hydrogen", 1, "0001", "mark_exhausted_rpd", _REGIONAL_RPM_429_WITH_ZERO,
    )
    write_log_file(
        "20261121-162302-000002_label_1_t2.json",
        "gemini-4-hydrogen", 2, "0002", "mark_exhausted_rpd", _REGIONAL_RPM_429_WITH_ZERO,
    )
    write_log_file(
        "20261121-162303-000003_label_1_t3.json",
        "gemini-3.8-flash", 1, "0001", "cooldown_rpm", _REGIONAL_RPM_429_WITH_ZERO,
    )
    # Key #3 có log hết RPD thật + strike không phải theo vùng trên 3.8-flash
    write_log_file(
        "20261121-162304-000004_label_1_t4.json",
        "gemini-4-hydrogen", 3, "0003", "mark_exhausted_rpd",
        "RateLimitError: Rate limit exceeded (limit: 20 requests per day on Free Tier).",
    )
    write_log_file(
        "20261121-162305-000005_label_1_t5.json",
        "gemini-3.8-flash", 3, "0003", "cooldown_rpm",
        "Quota exceeded for quota metric 'GenerateRequestsPerMinutePerProjectPerModel'",
    )

    # Giả lập lỗi bị cắt ở ký tự 280 giống hệt work/quota_exhausted.json thực tế
    truncated_reg_err = _REGIONAL_RPM_429_WITH_ZERO[:280]
    quota_file = work_dir / "quota_exhausted.json"
    quota_file.write_text(
        json.dumps({
            "date": cycle_date,
            "schema_version": 2,
            "exhausted": [
                {"key": keys[0], "model": "gemini-4-hydrogen"},
                {"key": keys[1], "model": "gemini-4-hydrogen"},
                {"key": keys[2], "model": "gemini-4-hydrogen"},
                {"key": keys[3], "model": "gemini-4-hydrogen"},
                {"key": keys[4], "model": "gemini-4-hydrogen"},
            ],
            "exhausted_meta": [
                {"key": keys[0], "model": "gemini-4-hydrogen", "reason": "429_rpm_3x", "error": truncated_reg_err, "at": f"{cycle_date}T16:23:01"},
                {"key": keys[1], "model": "gemini-4-hydrogen", "reason": "429_daily", "error": truncated_reg_err, "at": f"{cycle_date}T16:23:02"},
                {"key": keys[2], "model": "gemini-4-hydrogen", "reason": "429_daily", "error": "limit: 20 requests per day", "at": f"{cycle_date}T16:23:04"},
                {"key": keys[3], "model": "gemini-4-hydrogen", "reason": "429_rpm_3x", "error": "429 rpm", "at": f"{cycle_date}T16:23:05"},
                {"key": keys[4], "model": "gemini-4-hydrogen", "reason": "invalid_key", "error": "401 unauthenticated", "at": f"{cycle_date}T16:23:06"},
            ],
            "strikes_429": [
                {"key": keys[0], "model": "gemini-3.8-flash", "count": 2},
                {"key": keys[2], "model": "gemini-3.8-flash", "count": 2},
            ],
            "rpd_counts": {"gemini-4-hydrogen": 0},
        }),
        encoding="utf-8",
    )

    rpd_map = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    # Key #1 và #2 phải được mở khóa tự động; chỉ còn Key #3 (daily), #4 (non-regional rpm), #5 (invalid_key)
    assert rpd_map["gemini-4-hydrogen"]["exhausted_keys"] == 3
    assert rpd_map["gemini-4-hydrogen"]["available_keys"] == 2

    saved = json.loads(quota_file.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2
    saved_pairs = {(it["key"], it["model"]) for it in saved["exhausted"]}
    assert (keys[0], "gemini-4-hydrogen") not in saved_pairs
    assert (keys[1], "gemini-4-hydrogen") not in saved_pairs
    assert (keys[2], "gemini-4-hydrogen") in saved_pairs
    assert (keys[3], "gemini-4-hydrogen") in saved_pairs
    assert (keys[4], "gemini-4-hydrogen") in saved_pairs
    saved_strikes = {(it["key"], it["model"]): it["count"] for it in saved.get("strikes_429") or []}
    assert (keys[0], "gemini-3.8-flash") not in saved_strikes
    assert saved_strikes.get((keys[2], "gemini-3.8-flash")) == 2

    # Nạp lại bằng GeminiClient cũng phải thấy trạng thái đã phục hồi tương tự
    quota_file.write_text(
        json.dumps({
            "date": cycle_date,
            "schema_version": 1,
            "exhausted": [
                {"key": keys[0], "model": "gemini-4-hydrogen"},
                {"key": keys[2], "model": "gemini-4-hydrogen"},
            ],
            "rpd_counts": {},
        }),
        encoding="utf-8",
    )
    client = GeminiClient(cfg, keys)
    assert (keys[0], "gemini-4-hydrogen") not in client._exhausted
    assert (keys[2], "gemini-4-hydrogen") in client._exhausted
    details = get_key_rpd_details(cfg, api_keys=keys, live_client=client)
    assert details["keys"][0]["models"]["gemini-4-hydrogen"]["exhausted"] is False
    assert details["keys"][2]["models"]["gemini-4-hydrogen"]["exhausted"] is True


def test_bug_040_logs_rpd_status_api_cli_and_ui_distinguish_regional_per_minute_429(tmp_path, monkeypatch, capsys):
    """BUG-040 (R3): Log gọi API, FileService.get_file_logs, get_rpd_status, get_key_rpd_details,
    /api/rpd, /api/rpd/keys, CLI `tomtat rpd`, thông báo LLMError và Web UI phải phân biệt rõ
    429 RPM theo vùng với hết RPD ngày."""
    import json
    import pytest
    from tomtat import cli
    from tomtat.llm import LLMError, get_key_rpd_details, get_rpd_status
    from tomtat.services import FileService
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaUiRegKey_AAAA", "AIzaUiRegKey_BBBB"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    def call_reg_then_ok(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        if cur_k == keys[0]:
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": true}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", call_reg_then_ok)

    log_dir = tmp_path / "work" / "R40" / "logs"
    res = client.generate_json(step="label", system="sys", prompt="p_r3", schema={}, log_dir=log_dir, attempt=1)
    assert res.data == {"ok": True}

    # 1. File log JSON & FileService.get_file_logs
    raw_logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert raw_logs[0]["action"] == "cooldown_regional_rpm"
    assert raw_logs[0]["rate_limit_kind"] == "regional_rpm"
    assert "strikes_429" not in raw_logs[0]

    svc = FileService(cfg)
    svc_logs = svc.get_file_logs("R40")["logs"]
    reg_log = next(lg for lg in svc_logs if lg["action"] == "cooldown_regional_rpm")
    assert reg_log["rate_limit_kind"] == "regional_rpm"

    # 2. get_rpd_status & get_key_rpd_details
    rpd_list = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    h_stat = rpd_list["gemini-4-hydrogen"]
    assert h_stat["regional_rpm_429_used"] == 1
    assert h_stat["exhausted_keys"] == 0
    assert h_stat["available_keys"] == 2

    details = get_key_rpd_details(cfg, api_keys=keys, live_client=client)
    m_h = next(m for m in details["models"] if m["model"] == "gemini-4-hydrogen")
    assert m_h["regional_rpm_429_used"] == 1
    assert m_h["exhausted_keys"] == 0
    assert m_h["available_keys"] == 2
    cell0 = details["keys"][0]["models"]["gemini-4-hydrogen"]
    assert cell0["status"] == "cooldown_regional_rpm"
    assert cell0["exhausted"] is False
    assert cell0["regional_rpm_429_count"] == 1
    assert "RPM vùng" in cell0["status_vi"]

    # 3. Web API (/api/rpd & /api/rpd/keys)
    app = create_app(cfg, mock=True)
    tc = app.test_client()
    api_rpd = tc.get("/api/rpd").get_json()
    api_h = next(x for x in api_rpd["rpd_status"] if x["model"] == "gemini-4-hydrogen")
    assert api_h["regional_rpm_429_used"] == 1
    assert api_h["exhausted_keys"] == 0

    api_keys_res = tc.get("/api/rpd/keys").get_json()
    assert api_keys_res["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "cooldown_regional_rpm"
    assert api_keys_res["keys"][0]["models"]["gemini-4-hydrogen"]["regional_rpm_429_count"] == 1

    # 4. CLI `tomtat rpd`
    monkeypatch.setattr("tomtat.config.load_config", lambda *a, **kw: cfg)
    rc = cli.main(["rpd"])
    assert rc == 0
    cli_out = capsys.readouterr().out
    assert "RPM_vùng=1" in cli_out
    assert "RPM vùng" in cli_out

    # 5. LLMError hint khi mọi key đều gặp regional RPM 429
    # (Lưu ý: route /api/rpd phía trên gọi cfg.reload() nạp lại config.yaml thật vào cfg,
    # nên cần đặt lại thông số mock pacing 0s trên client trước bước này.)
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    client.sync_config(cfg)
    client.unlock_quota()
    monkeypatch.setattr(
        client, "_call_once", lambda *a, **kw: (_ for _ in ()).throw(Err429(_REGIONAL_RPM_429_NO_ZERO))
    )
    with pytest.raises(LLMError) as exc_info:
        client.generate_json(step="label", system="sys", prompt="all_reg", schema={})
    assert "Request limit per minute for a region" in str(exc_info.value)
    assert "KHÔNG phải hết RPD" in str(exc_info.value)
    assert "mọi key đều đã hết RPD" not in str(exc_info.value)

    # 6. Hợp đồng UI tĩnh (modals.js, sidebar.js, app.css)
    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    modals_js = read_frontend_source("modals")
    sidebar_js = (static_dir / "modules" / "sidebar.js").read_text(encoding="utf-8")
    app_css = read_frontend_source("css")
    assert "cooldown_regional_rpm" in modals_js
    assert "regional_rpm_429_count" in modals_js
    assert "GIỚI HẠN RPM VÙNG" in modals_js
    assert "429 (Strike / QPS / RPM vùng)" in modals_js
    assert "regional_rpm_429_used" in sidebar_js
    assert ".rpd-st-cooldown_regional_rpm" in app_css


def test_bug_040_per_pair_cooldown_fast_fallback_skip_and_recovery_under_prod_cooldown(tmp_path, monkeypatch):
    """BUG-040 (Iter 2): Với `_COOLDOWN_S = 30.0` như môi trường thật:
    1. Lỗi 429 RPM theo vùng trên `gemini-4-hydrogen` chỉ đặt cooldown theo từng `(key, model)`, xoay ngay (`0s` sleep) sang `gemini-3.8-flash`.
    2. Lượt gọi kế tiếp khi các key còn lại của `gemini-4-hydrogen` vẫn đang trong 65s cooldown nhưng `gemini-3.8-flash` sẵn sàng phải bỏ qua `gemini-4-hydrogen` ngay (`0s` sleep).
    3. Nếu cả chuỗi 5 model cùng chạm RPM vùng, mỗi vòng phục hồi chỉ chờ đúng 1 lần theo mốc sẵn sàng sớm nhất toàn chuỗi (không lặp 5 × 65s).
    4. `get_key_rpd_details` báo `cooldown_regional_rpm` đúng từng `(key, model)` (không lan sang `3.8-flash`), lý do cooldown tường minh (`"rpm"`) không bị log cũ đè (`Edge 2B`), `unlock_quota_on_disk` dọn sạch `pair_cooldown`, và `_is_regional_rpm_429` dùng ranh giới từ `\\brpd\\b`.
    """
    import json
    from types import SimpleNamespace
    import pytest
    from tomtat.llm import LLMError, get_key_rpd_details, unlock_quota_on_disk
    from tomtat.llm.base import _is_regional_rpm_429

    # Ranh giới từ \brpd\b: token chứa chữ 'rpd' bên trong không chặn nhận diện regional RPM, nhưng từ 'rpd' độc lập vẫn chặn
    assert _is_regional_rpm_429("request limit per minute for a region (trace: corpdemo)") is True
    assert _is_regional_rpm_429("request limit per minute for a region (429 rpd)") is False

    vclock = {"t": 1_700_000_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaProdCdKey_0001", "AIzaProdCdKey_0002", "AIzaProdCdKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    cfg["gemini"]["model"] = all_models[0]
    cfg["gemini"]["fallback_models"] = all_models[1:]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 1.0
    cfg["gemini"]["backoff_max_s"] = 3.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test cooldown & recovery xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    calls: list[tuple[str, str]] = []

    def call_h_reg_38_ok(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "fast_fallback"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", call_h_reg_38_ok)

    # 1. Lần gọi 1: toàn bộ 3 key trên gemini-4-hydrogen dính regional RPM 429 dưới _COOLDOWN_S=30.0
    # -> phải xoay ngay sang gemini-3.8-flash (không bị kẹt cooldown 65s; chỉ có độ trễ anti-QPS ~3s nếu có)
    log_dir = tmp_path / "work" / "P40" / "logs"
    t_start = vclock["t"]
    res1 = client.generate_json(step="label", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert res1.model == "gemini-3.8-flash"
    assert res1.data == {"ok": "fast_fallback"}
    assert all(s < 5.0 for s in sleep_log)
    assert (vclock["t"] - t_start) < 15.0
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * 3 + ["gemini-3.8-flash"]

    # Kiểm tra cooldown chỉ gắn trên (key, gemini-4-hydrogen), KHÔNG lan sang gemini-3.8-flash
    details_live = get_key_rpd_details(cfg, api_keys=keys, live_client=client)
    assert details_live["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "cooldown_regional_rpm"
    assert details_live["keys"][0]["models"]["gemini-4-hydrogen"]["cooldown_remaining_s"] >= 50
    assert details_live["keys"][0]["models"]["gemini-3.8-flash"]["status"] == "available"
    assert details_live["keys"][0]["models"]["gemini-3.8-flash"]["cooldown_remaining_s"] == 0

    details_disk = get_key_rpd_details(cfg, api_keys=keys, live_client=None)
    assert details_disk["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "cooldown_regional_rpm"
    assert details_disk["keys"][0]["models"]["gemini-3.8-flash"]["status"] == "available"
    assert details_disk["keys"][0]["models"]["gemini-3.8-flash"]["cooldown_remaining_s"] == 0

    # 2. Lần gọi 2 (t = +2s, khi gemini-4-hydrogen vẫn còn cooldown và 1 key đã hết RPD thật):
    # phải bỏ qua gemini-4-hydrogen NGAY LẬP TỨC (0 lần gọi hydrogen, 0s sleep) sang gemini-3.8-flash
    vclock["t"] += 2.0
    client._mark_exhausted(keys[0], "gemini-4-hydrogen", reason="429_daily", error="limit: 20 requests per day")
    calls.clear()
    sleep_log.clear()
    res2 = client.generate_json(step="label", system="sys", prompt="p2", schema={})
    assert res2.model == "gemini-3.8-flash"
    assert sleep_log == []
    assert all(m == "gemini-3.8-flash" for m, _ in calls)

    # Kiểm tra unlock_quota_on_disk dọn đúng pair_cooldown cho cặp chỉ định mà giữ cặp khác
    removed = unlock_quota_on_disk(cfg, api_keys=keys, key=keys[1], model="gemini-4-hydrogen")
    assert removed >= 1
    saved_after_unlock = json.loads((tmp_path / "work" / "quota_exhausted.json").read_text(encoding="utf-8"))
    remaining_cd_pairs = {(it["key"], it["model"]) for it in saved_after_unlock.get("pair_cooldown") or []}
    assert (keys[1], "gemini-4-hydrogen") not in remaining_cd_pairs
    assert (keys[2], "gemini-4-hydrogen") in remaining_cd_pairs

    # 3. Khi mọi model trong chuỗi đều chạm regional RPM 429 ở vòng 0 rồi phục hồi ở vòng 1:
    # chỉ chờ 1 chu kỳ phục hồi thay vì kẹt 65s × 5 model
    client.unlock_quota()
    calls.clear()
    sleep_log.clear()
    pass_counter = {"n": 0}

    def all_models_reg_then_recover(model_name, step, system, prompt, schema, client=None):
        pass_counter["n"] += 1
        if pass_counter["n"] <= len(all_models) * len(keys):
            raise Err429(_REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "recovered_cleanly"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", all_models_reg_then_recover)
    t_rec_start = vclock["t"]
    res3 = client.generate_json(step="label", system="sys", prompt="p3", schema={})
    assert res3.data == {"ok": "recovered_cleanly"}
    assert (vclock["t"] - t_rec_start) < 80.0

    # Nếu tất cả 5 model vĩnh viễn trả regional RPM 429 suốt 3 vòng -> chỉ chờ 2 chu kỳ phục hồi và dừng sạch sau 45 lượt gọi
    client.unlock_quota()
    sleep_log.clear()
    perm_calls = {"n": 0}

    def perm_regional(model_name, step, system, prompt, schema, client=None):
        perm_calls["n"] += 1
        raise Err429(_REGIONAL_RPM_429_NO_ZERO)

    monkeypatch.setattr(client, "_call_once", perm_regional)
    t_perm_start = vclock["t"]
    with pytest.raises(LLMError):
        client.generate_json(step="label", system="sys", prompt="p_perm", schema={})
    assert perm_calls["n"] == len(all_models) * len(keys) * 3
    assert (vclock["t"] - t_perm_start) < 210.0

    # Cô lập thuần cooldown (backoff_max_s=0.0, vẫn giữ _COOLDOWN_S=30.0):
    # - xoay fallback 0s sleep
    # - phục hồi toàn chuỗi đúng 1 lần sleep ~65s; thất bại cả 3 vòng đúng 2 lần sleep ~65s
    cfg_pure = load_config()
    cfg_pure["paths"] = {"work": str(tmp_path / "work_pure")}
    cfg_pure["gemini"]["model"] = all_models[0]
    cfg_pure["gemini"]["fallback_models"] = all_models[1:]
    cfg_pure["gemini"]["min_interval_s"] = 0.0
    cfg_pure["gemini"]["rpm_limits"] = {}
    cfg_pure["gemini"]["backoff_base_s"] = 0.0
    cfg_pure["gemini"]["backoff_max_s"] = 0.0
    cfg_pure["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_pure["gemini"]["max_rounds_per_model"] = 3
    cfg_pure["gemini"]["max_errors_per_call"] = 0
    cfg_pure["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test cooldown thuần xuyên suốt cả 5 model gồm *-lite
    client_pure = GeminiClient(cfg_pure, keys)
    monkeypatch.setattr(client_pure, "_get_or_create_client", lambda k: object())
    client_ref = client_pure

    sleep_log.clear()
    monkeypatch.setattr(client_pure, "_call_once", call_h_reg_38_ok)
    assert client_pure.generate_json(step="label", system="sys", prompt="pure1", schema={}).model == "gemini-3.8-flash"
    assert sleep_log == []
    assert client_pure.generate_json(step="label", system="sys", prompt="pure2", schema={}).model == "gemini-3.8-flash"
    assert sleep_log == []

    client_pure.unlock_quota()
    sleep_log.clear()
    pass_counter["n"] = 0
    monkeypatch.setattr(client_pure, "_call_once", all_models_reg_then_recover)
    assert client_pure.generate_json(step="label", system="sys", prompt="pure3", schema={}).data == {"ok": "recovered_cleanly"}
    assert len([s for s in sleep_log if s >= 60.0]) == 1

    client_pure.unlock_quota()
    sleep_log.clear()
    monkeypatch.setattr(client_pure, "_call_once", perm_regional)
    with pytest.raises(LLMError):
        client_pure.generate_json(step="label", system="sys", prompt="pure_perm", schema={})
    assert len([s for s in sleep_log if s >= 60.0]) == 2

    # 4. Edge 2B: Log cũ ghi cooldown_regional_rpm trên gemini-4-hydrogen nhưng cooldown hiện tại có reason="rpm"
    # -> get_key_rpd_details phải hiển thị status="cooldown" (không bị log cũ đè thành cooldown_regional_rpm)
    client.unlock_quota()
    with client._key_lock:
        client._set_cooldown(keys[0], 65.0, model="gemini-4-hydrogen", reason="rpm")
        client._save_quota_state_unlocked()
    edge_details = get_key_rpd_details(cfg, api_keys=keys, live_client=client)
    assert edge_details["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "cooldown"
    assert edge_details["keys"][0]["models"]["gemini-3.8-flash"]["status"] == "available"
    edge_details_disk = get_key_rpd_details(cfg, api_keys=keys, live_client=None)
    assert edge_details_disk["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "cooldown"


def test_bug_040_toctou_cooldown_bypass_never_calls_during_active_cooldown(tmp_path, monkeypatch):
    """BUG-040 (Iter 3 - TOCTOU): Nếu luồng khác đặt cooldown trên (cur_key, cur_model)
    giữa `_acquire_paced_key_client_with_ts` và lúc kiểm tra trước/sau khi ngủ chờ (kể cả khi `eff_wait_s == 0`
    hoặc `eff_wait_s == 13.0`), `generate_json` TUYỆT ĐỐI KHÔNG được ngủ dư rồi gọi `_call_once` khi cooldown vẫn còn."""
    from types import SimpleNamespace

    vclock = {"t": 1_700_000_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 5)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 5)

    keys = ["AIzaToctou_0001", "AIzaToctou_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg["gemini"]["min_interval_s"] = 13.0
    cfg["gemini"]["min_interval_s_by_model"] = {"gemini-4-hydrogen": 13.0, "gemini-3.8-flash": 13.0}
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5, "gemini-3.8-flash": 5}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    # Kịch bản A: TOCTOU ngay trước vòng ngủ `eff_wait_s == 13.0` (đã có slot RPM 13s trên keys[0], luồng khác đặt cooldown 65s)
    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    client._record_request(keys[0], "gemini-4-hydrogen", count_rpd=False)
    client._model_cursor["gemini-4-hydrogen"] = 0
    # Đánh dấu keys[1] hết trên hydrogen để _acquire chọn keys[0] với wait_s=13.0
    client._mark_exhausted(keys[1], "gemini-4-hydrogen", reason="429_daily", error="daily")

    orig_reserve_payload = client._reserve_payload_wait
    injected = {"done": False}

    def inject_cooldown_before_sleep(payload_sig, min_wait_s=0.0):
        res = orig_reserve_payload(payload_sig, min_wait_s=min_wait_s)
        if not injected["done"]:
            injected["done"] = True
            with client._key_lock:
                client._set_cooldown(keys[0], 65.0, model="gemini-4-hydrogen", reason="regional_rpm")
        return res

    monkeypatch.setattr(client, "_reserve_payload_wait", inject_cooldown_before_sleep)

    called_with_cd: list[tuple[str, str, float]] = []

    def spy_call_once(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        with client_ref._key_lock:
            cd_rem = client_ref._get_cooldown_ts_unlocked(cur_k, model_name) - vclock["t"]
        called_with_cd.append((model_name, cur_k, cd_rem))
        return '{"ok": "fallback_38"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", spy_call_once)
    res_a = client.generate_json(step="label", system="sys", prompt="p_toctou_a", schema={})
    assert res_a.model == "gemini-3.8-flash"
    # Không ngủ 13s vô ích trên hydrogen và tuyệt đối không gọi hydrogen trong cooldown
    assert sleep_log == []
    assert all(m == "gemini-3.8-flash" and cd <= 0.0 for m, _, cd in called_with_cd)

    # Kịch bản B: TOCTOU xảy ra trong lúc đang ngủ chờ 13s (giả lập qua fake_time.sleep)
    client_b = GeminiClient(cfg, keys)
    monkeypatch.setattr(client_b, "_get_or_create_client", lambda k: object())
    client_b._record_request(keys[0], "gemini-4-hydrogen", count_rpd=False)
    client_b._mark_exhausted(keys[1], "gemini-4-hydrogen", reason="429_daily", error="daily")
    client_b._model_cursor["gemini-4-hydrogen"] = 0

    sleep_inject = {"done": False}
    called_b: list[tuple[str, str, float]] = []

    def sleep_and_cool(s):
        sleep_log.append(float(s))
        if not sleep_inject["done"]:
            sleep_inject["done"] = True
            with client_b._key_lock:
                client_b._set_cooldown(keys[0], 65.0, model="gemini-4-hydrogen", reason="regional_rpm")
        vclock["t"] += max(0.0, float(s))

    monkeypatch.setattr(fake_time, "sleep", sleep_and_cool)

    def spy_call_once_b(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_b, "_tls_call_key").value
        with client_b._key_lock:
            cd_rem = client_b._get_cooldown_ts_unlocked(cur_k, model_name) - vclock["t"]
        called_b.append((model_name, cur_k, cd_rem))
        return '{"ok": "fallback_b"}', {}, "completed"

    monkeypatch.setattr(client_b, "_call_once", spy_call_once_b)
    sleep_log.clear()
    res_b = client_b.generate_json(step="label", system="sys", prompt="p_toctou_b", schema={})
    assert res_b.model == "gemini-3.8-flash"
    assert all(m == "gemini-3.8-flash" and cd <= 0.0 for m, _, cd in called_b)

    # Kịch bản C: TOCTOU khi eff_wait_s == 0 (luồng khác đặt cooldown đúng lúc write_log trước khi vào _call_once)
    client_c = GeminiClient(cfg, keys)
    monkeypatch.setattr(client_c, "_get_or_create_client", lambda k: object())
    client_c._mark_exhausted(keys[1], "gemini-4-hydrogen", reason="429_daily", error="daily")
    client_c._model_cursor["gemini-4-hydrogen"] = 0

    import tomtat.llm.gemini as _gem_mod
    orig_write_log = _gem_mod.write_log
    log_inject = {"done": False}

    def write_log_and_cool(*args, **kwargs):
        res_p = orig_write_log(*args, **kwargs)
        if not log_inject["done"]:
            log_inject["done"] = True
            with client_c._key_lock:
                client_c._set_cooldown(keys[0], 65.0, model="gemini-4-hydrogen", reason="regional_rpm")
        return res_p

    monkeypatch.setattr(_gem_mod, "write_log", write_log_and_cool)
    called_c: list[tuple[str, str, float]] = []

    def spy_call_once_c(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_c, "_tls_call_key").value
        with client_c._key_lock:
            cd_rem = client_c._get_cooldown_ts_unlocked(cur_k, model_name) - vclock["t"]
        called_c.append((model_name, cur_k, cd_rem))
        return '{"ok": "fallback_c"}', {}, "completed"

    monkeypatch.setattr(client_c, "_call_once", spy_call_once_c)
    res_c = client_c.generate_json(step="label", system="sys", prompt="p_toctou_c", schema={})
    assert res_c.model == "gemini-3.8-flash"
    assert all(m == "gemini-3.8-flash" and cd <= 0.0 for m, _, cd in called_c)


def test_bug_040_concurrent_workers_permanent_regional_429_bounded_recovery(tmp_path, monkeypatch):
    """BUG-040 (Iter 3 - Concurrency): Với workers=3, _COOLDOWN_S=30.0, min_interval_s=13.0
    và lỗi 429 RPM vùng vĩnh viễn trên cả 5 model:
    1) Tổng thời gian ảo qua 3 vòng phục hồi của cả 3 luồng phải bị chặn cận (< 210s, không phình lên ~533s).
    2) Tuyệt đối không có bất kỳ lượt gọi `_call_once` nào diễn ra khi `(key, model)` đang còn cooldown > 0."""
    import heapq
    import threading
    from types import SimpleNamespace
    from tomtat.llm import LLMError

    class ConcurrentVirtualClock:
        def __init__(self, start_t: float = 1_700_000_000.0):
            self._t = start_t
            self._cond = threading.Condition()
            self._waiters: list[tuple[float, int, threading.Event]] = []
            self._seq = 0
            self._active = 0

        def enter_worker(self):
            with self._cond:
                self._active += 1

        def exit_worker(self):
            with self._cond:
                self._active = max(0, self._active - 1)
                self._advance_if_ready_unlocked()
                self._cond.notify_all()

        def time(self) -> float:
            with self._cond:
                return self._t

        def monotonic(self) -> float:
            return self.time()

        def _advance_if_ready_unlocked(self):
            if self._waiters and len(self._waiters) >= max(1, self._active):
                next_t, _, _ = self._waiters[0]
                if next_t > self._t:
                    self._t = next_t
                while self._waiters and self._waiters[0][0] <= self._t + 1e-9:
                    _, _, ev = heapq.heappop(self._waiters)
                    ev.set()

        def sleep(self, s: float):
            dur = max(0.0, float(s))
            if dur <= 0.0:
                return
            ev = threading.Event()
            with self._cond:
                wake_at = self._t + dur
                self._seq += 1
                heapq.heappush(self._waiters, (wake_at, self._seq, ev))
                self._advance_if_ready_unlocked()
                self._cond.notify_all()
            while not ev.is_set():
                with self._cond:
                    self._advance_if_ready_unlocked()
                    if not ev.is_set() and self._waiters:
                        # Đợi tất cả worker đang hoạt động chạm sleep (hoặc thoát) rồi mới tiến đồng hồ ảo
                        self._cond.wait(timeout=0.05)
                        if not ev.is_set() and self._waiters and len(self._waiters) >= max(1, self._active):
                            self._advance_if_ready_unlocked()

    clock = ConcurrentVirtualClock()
    fake_time = SimpleNamespace(time=clock.time, monotonic=clock.monotonic, sleep=clock.sleep)
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)

    keys = ["AIzaConcKey_0001", "AIzaConcKey_0002", "AIzaConcKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    cfg["gemini"]["model"] = all_models[0]
    cfg["gemini"]["fallback_models"] = all_models[1:]
    cfg["gemini"]["min_interval_s"] = 13.0
    cfg["gemini"]["min_interval_s_by_model"] = {m: 13.0 for m in all_models}
    cfg["gemini"]["rpm_limits"] = {m: (5 if "lite" not in m else 15) for m in all_models}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test 3 luồng đồng thời xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    violations: list[tuple[str, str, float]] = []
    v_lock = threading.Lock()

    def perm_regional_checked(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        with client_ref._key_lock:
            now_t = clock.time()
            cd_ts = client_ref._get_cooldown_ts_unlocked(cur_k, model_name)
        if cd_ts > now_t + 1e-6:
            with v_lock:
                violations.append((model_name, cur_k, cd_ts - now_t))
        raise Err429(_REGIONAL_RPM_429_NO_ZERO)

    client_ref = client
    monkeypatch.setattr(client, "_call_once", perm_regional_checked)

    errors: list[BaseException] = []
    t_start = clock.time()
    barrier = threading.Barrier(3)

    def _run_worker(idx: int):
        clock.enter_worker()
        try:
            barrier.wait(timeout=5.0)
            try:
                client.generate_json(step="label", system="sys", prompt=f"p_4f_{idx}", schema={})
            except Exception as exc:
                with v_lock:
                    errors.append(exc)
        finally:
            clock.exit_worker()

    threads = [threading.Thread(target=_run_worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive()

    elapsed_s = clock.time() - t_start
    assert len(errors) == 3
    assert all(isinstance(e, LLMError) for e in errors)
    assert all("Request limit per minute for a region" in str(e) for e in errors)
    assert violations == []
    assert elapsed_s < 210.0


def test_bug_040_last_model_mixed_exhaustion_and_regional_rpm_no_extra_sleep(tmp_path, monkeypatch):
    """BUG-040 (Iter 3 - Edge): Khi 1 key bị khóa (401 hoặc 429_daily) trên model cuối cùng trong cùng vòng
    với các key còn lại gặp regional_rpm 429, `all_regional_in_round` vẫn phải nhận diện đúng các key chưa cạn RPD
    để không ngủ thêm 1 chu kỳ 65s dư thừa (chỉ đúng 2 lần ngủ cho 3 vòng)."""
    from types import SimpleNamespace
    import pytest
    from tomtat.llm import LLMError

    vclock = {"t": 1_700_000_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaProbeB_0001", "AIzaProbeB_0002", "AIzaProbeB_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = all_models[0]
    cfg["gemini"]["fallback_models"] = all_models[1:]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class FakeHttpErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    def mixed_last_model_call(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        if model_name == "gemini-3.1-flash-lite" and cur_k == keys[0]:
            raise FakeHttpErr(401, "UNAUTHENTICATED: API key not valid")
        raise FakeHttpErr(429, _REGIONAL_RPM_429_NO_ZERO)

    client_ref = client
    monkeypatch.setattr(client, "_call_once", mixed_last_model_call)

    t0 = vclock["t"]
    with pytest.raises(LLMError):
        client.generate_json(step="label", system="sys", prompt="p_probe_b", schema={})
    dt = vclock["t"] - t0
    long_sleeps = [s for s in sleep_log if s >= 60.0]
    assert len(long_sleeps) == 2
    assert dt < 140.0


def test_bug_040_mixed_daily_exhaustion_and_regional_rpm_recovery_and_hint(tmp_path, monkeypatch):
    """BUG-040 (Iter 5 - Probe B2 / B2b): Khi 1 key gặp 429_daily (cooldown 30s) cùng lúc các key khác
    đang cooldown regional_rpm (65s):
    1) Nhánh chờ strike non-regional (0s/30s) KHÔNG được tiêu tốn `regional_passes_used` trước khi key
       regional_rpm kịp hết 65s cooldown và được thử lại (`Probe B2`: phục hồi ở t >= 65s).
    2) Với `max_rounds_per_model=3`, các key regional_rpm vẫn phải được đủ 3 vòng thử (`t=0, ~65s, ~130s`)
       ngay cả khi key khác gặp 429_daily trên model cuối (`Probe B2b`: phục hồi ở t >= 130s).
    3) Nếu dừng lỗi khi vẫn còn key khả dụng đang cooldown regional_rpm (dù `last_exc` tình cờ là 429_daily),
       `LLMError` tuyệt đối không được báo nhầm `'mọi key đều đã hết RPD'`."""
    from types import SimpleNamespace
    import pytest
    from tomtat.llm import LLMError

    vclock = {"t": 1_700_000_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)

    keys = ["AIzaProbeB2_0001", "AIzaProbeB2_0002", "AIzaProbeB2_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    def _make_cfg(work_name: str, rounds: int = 3):
        c = load_config()
        c["paths"] = {"work": str(tmp_path / work_name)}
        c["gemini"]["model"] = all_models[0]
        c["gemini"]["fallback_models"] = all_models[1:]
        c["gemini"]["min_interval_s"] = 13.0
        c["gemini"]["min_interval_s_by_model"] = {m: 13.0 for m in all_models}
        c["gemini"]["rpm_limits"] = {m: (5 if "lite" not in m else 15) for m in all_models}
        c["gemini"]["backoff_base_s"] = 0.0
        c["gemini"]["backoff_max_s"] = 0.0
        c["gemini"]["global_min_dispatch_interval_s"] = 0.0
        c["gemini"]["max_rounds_per_model"] = rounds
        c["gemini"]["max_errors_per_call"] = 0
        return c

    class FakeHttpErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    daily_msg = "Rate limit exceeded (limit: 20 requests per day on Free Tier)."

    # 1. Probe B2: K1 = 429_daily trên cả 5 model, K2/K3 = regional_rpm đến t0 + 65.0s rồi thành công
    client_b2 = GeminiClient(_make_cfg("work_b2"), keys)
    monkeypatch.setattr(client_b2, "_get_or_create_client", lambda k: object())
    t0 = vclock["t"]

    def call_b2(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_b2, "_tls_call_key").value
        if cur_k == keys[0]:
            raise FakeHttpErr(429, daily_msg)
        if vclock["t"] < t0 + 65.0:
            raise FakeHttpErr(429, _REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "b2_recovered"}', {}, "completed"

    monkeypatch.setattr(client_b2, "_call_once", call_b2)
    res_b2 = client_b2.generate_json(step="label", system="sys", prompt="p_b2", schema={})
    assert res_b2.data == {"ok": "b2_recovered"}
    assert (vclock["t"] - t0) >= 65.0
    assert (keys[1], "gemini-4-hydrogen") not in client_b2._exhausted
    assert (keys[2], "gemini-4-hydrogen") not in client_b2._exhausted

    # 2. Probe B2b: K1 = 429_daily chỉ trên model cuối (3.1-flash-lite); các cặp còn lại regional_rpm đến t0 + 120.0s
    sleep_log.clear()
    client_b2b = GeminiClient(_make_cfg("work_b2b"), keys)
    monkeypatch.setattr(client_b2b, "_get_or_create_client", lambda k: object())
    t1 = vclock["t"]

    def call_b2b(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_b2b, "_tls_call_key").value
        if cur_k == keys[0] and model_name == "gemini-3.1-flash-lite":
            raise FakeHttpErr(429, daily_msg)
        if vclock["t"] < t1 + 120.0:
            raise FakeHttpErr(429, _REGIONAL_RPM_429_NO_ZERO)
        return '{"ok": "b2b_recovered"}', {}, "completed"

    monkeypatch.setattr(client_b2b, "_call_once", call_b2b)
    res_b2b = client_b2b.generate_json(step="label", system="sys", prompt="p_b2b", schema={})
    assert res_b2b.data == {"ok": "b2b_recovered"}
    assert (vclock["t"] - t1) >= 130.0

    # 3. Nếu last_exc là 429_daily ở key cuối nhưng các key khác vẫn còn khả dụng trong cooldown regional_rpm -> không báo hết RPD
    client_hint = GeminiClient(_make_cfg("work_hint", rounds=1), keys)
    monkeypatch.setattr(client_hint, "_get_or_create_client", lambda k: object())

    def call_last_daily_with_reg(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_hint, "_tls_call_key").value
        if cur_k == keys[2] and model_name == "gemini-3.1-flash-lite":
            raise FakeHttpErr(429, daily_msg)
        raise FakeHttpErr(429, _REGIONAL_RPM_429_NO_ZERO)

    monkeypatch.setattr(client_hint, "_call_once", call_last_daily_with_reg)
    with pytest.raises(LLMError) as exc_info:
        client_hint.generate_json(step="label", system="sys", prompt="p_hint", schema={})
    assert "mọi key đều đã hết RPD" not in str(exc_info.value)
    assert "Request limit per minute for a region" in str(exc_info.value)


def test_bug_040_concurrent_workers_identical_payload_backoff_no_wait_amplification(tmp_path, monkeypatch):
    """BUG-040 (Iter 5 - 4f_backoff3_same): Với workers=3 dùng chung payload giống hệt nhau
    (backoff_max_s=3.0, min_interval_s=13.0, _COOLDOWN_S=30.0) và lỗi regional_rpm vĩnh viễn trên 5 model:
    - Tổng thời gian ảo phải bị chặn gọn (< 220s, không khuếch đại lên ~437s / >180 sleeps do need_qps_gate_wait).
    - Không có bất kỳ lượt gọi `_call_once` nào diễn ra trong lúc `(key, model)` đang cooldown."""
    import heapq
    import threading
    from types import SimpleNamespace
    from tomtat.llm import LLMError

    class ConcurrentVirtualClock:
        def __init__(self, start_t: float = 1_700_000_000.0):
            self._t = start_t
            self._cond = threading.Condition()
            self._waiters: list[tuple[float, int, threading.Event]] = []
            self._seq = 0
            self._active = 0
            self.sleep_count = 0

        def enter_worker(self):
            with self._cond:
                self._active += 1

        def exit_worker(self):
            with self._cond:
                self._active = max(0, self._active - 1)
                self._advance_if_ready_unlocked()
                self._cond.notify_all()

        def time(self) -> float:
            with self._cond:
                return self._t

        def monotonic(self) -> float:
            return self.time()

        def _advance_if_ready_unlocked(self):
            if self._waiters and len(self._waiters) >= max(1, self._active):
                next_t, _, _ = self._waiters[0]
                if next_t > self._t:
                    self._t = next_t
                while self._waiters and self._waiters[0][0] <= self._t + 1e-9:
                    _, _, ev = heapq.heappop(self._waiters)
                    ev.set()

        def sleep(self, s: float):
            dur = max(0.0, float(s))
            with self._cond:
                self.sleep_count += 1
            if dur <= 0.0:
                return
            ev = threading.Event()
            with self._cond:
                wake_at = self._t + dur
                self._seq += 1
                heapq.heappush(self._waiters, (wake_at, self._seq, ev))
                self._advance_if_ready_unlocked()
                self._cond.notify_all()
            while not ev.is_set():
                with self._cond:
                    self._advance_if_ready_unlocked()
                    if not ev.is_set() and self._waiters:
                        self._cond.wait(timeout=0.05)
                        if not ev.is_set() and self._waiters and len(self._waiters) >= max(1, self._active):
                            self._advance_if_ready_unlocked()

    clock = ConcurrentVirtualClock()
    fake_time = SimpleNamespace(time=clock.time, monotonic=clock.monotonic, sleep=clock.sleep)
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 5 if "lite" not in m else 15)

    keys = ["AIzaSameKey_0001", "AIzaSameKey_0002", "AIzaSameKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    all_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = all_models[0]
    cfg["gemini"]["fallback_models"] = all_models[1:]
    cfg["gemini"]["min_interval_s"] = 13.0
    cfg["gemini"]["min_interval_s_by_model"] = {m: 13.0 for m in all_models}
    cfg["gemini"]["rpm_limits"] = {m: (5 if "lite" not in m else 15) for m in all_models}
    cfg["gemini"]["backoff_base_s"] = 1.0
    cfg["gemini"]["backoff_max_s"] = 3.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = False  # test 3 luồng đồng thời xuyên suốt cả 5 model gồm *-lite

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429(Exception):
        status_code = 429

    violations: list[tuple[str, str, float]] = []
    calls_made: list[tuple[str, str]] = []
    v_lock = threading.Lock()

    def perm_regional_checked(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        with client_ref._key_lock:
            now_t = clock.time()
            cd_ts = client_ref._get_cooldown_ts_unlocked(cur_k, model_name)
        with v_lock:
            calls_made.append((model_name, cur_k))
            if cd_ts > now_t + 1e-6:
                violations.append((model_name, cur_k, cd_ts - now_t))
        raise Err429(_REGIONAL_RPM_429_NO_ZERO)

    client_ref = client
    monkeypatch.setattr(client, "_call_once", perm_regional_checked)

    errors: list[BaseException] = []
    t_start = clock.time()
    barrier = threading.Barrier(3)

    def _run_worker():
        clock.enter_worker()
        try:
            barrier.wait(timeout=5.0)
            try:
                client.generate_json(step="label", system="sys", prompt="same_prompt", schema={})
            except Exception as exc:
                with v_lock:
                    errors.append(exc)
        finally:
            clock.exit_worker()

    threads = [threading.Thread(target=_run_worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive()

    elapsed_s = clock.time() - t_start
    assert len(errors) == 3
    assert all(isinstance(e, LLMError) for e in errors)
    assert all("Request limit per minute for a region" in str(e) for e in errors)
    assert violations == []
    assert len(client._exhausted) == 0
    assert len(calls_made) == len(all_models) * len(keys) * 3
    assert clock.sleep_count < 100
    assert elapsed_s < 220.0


def test_bug_014_040_concurrent_workers_qps_backoff_preserves_min_interval_and_rpm(tmp_path, monkeypatch):
    """BUG-014 / BUG-040: Khi 3 luồng song song gặp 429 payload_qps (khiến need_qps_gate_wait đẩy
    scheduled_ts của luồng A về sau khi luồng B đã tiền đặt chỗ trên cùng (key, model)):
    1) Cả cấu hình production (distinct prompts) lẫn identical prompts đều có 0 cặp gọi
       trên cùng (key, model) cách nhau < min_interval_s - 0.05 và <= rpm_limit trong 60s
       (cả nhánh đồng bộ lẫn _call_once_cancellable).
    2) Ngay cả khi eff_wait_s == 0 dưới tranh chấp semaphore, pre_call_unusable phải chặn gọi vi phạm.
    3) _release_reserved_slot khi hist rỗng không được bỏ sót timestamp tương lai trong _next_allowed_ts."""
    import heapq
    import random
    import threading
    from types import SimpleNamespace
    from tomtat.llm import bind_cancel_event

    class ConcurrentVirtualClock:
        def __init__(self, start_t: float = 1_700_000_000.0):
            self._t = start_t
            self._cond = threading.Condition()
            self._waiters: list[tuple[float, int, threading.Event]] = []
            self._seq = 0
            self._active = 0

        def enter_worker(self):
            with self._cond:
                self._active += 1

        def exit_worker(self):
            with self._cond:
                self._active = max(0, self._active - 1)
                self._advance_if_ready_unlocked()
                self._cond.notify_all()

        def time(self) -> float:
            with self._cond:
                return self._t

        def monotonic(self) -> float:
            return self.time()

        def _advance_if_ready_unlocked(self):
            if self._waiters and len(self._waiters) >= max(1, self._active):
                next_t, _, _ = self._waiters[0]
                if next_t > self._t:
                    self._t = next_t
                while self._waiters and self._waiters[0][0] <= self._t + 1e-9:
                    _, _, ev = heapq.heappop(self._waiters)
                    ev.set()

        def sleep(self, s: float):
            dur = max(0.0, float(s))
            if dur <= 0.0:
                return
            ev = threading.Event()
            with self._cond:
                wake_at = self._t + dur
                self._seq += 1
                heapq.heappush(self._waiters, (wake_at, self._seq, ev))
                self._advance_if_ready_unlocked()
                self._cond.notify_all()
            while not ev.is_set():
                with self._cond:
                    self._advance_if_ready_unlocked()
                    if not ev.is_set() and self._waiters:
                        self._cond.wait(timeout=0.05)
                        if not ev.is_set() and self._waiters and len(self._waiters) >= max(1, self._active):
                            self._advance_if_ready_unlocked()

    class VirtualCancelEvent:
        def __init__(self, clk: ConcurrentVirtualClock):
            self._clk = clk
            self._set = False

        def is_set(self) -> bool:
            return self._set

        def wait(self, timeout: float | None = None) -> bool:
            if self._set:
                return True
            if timeout is not None and timeout > 0:
                self._clk.sleep(timeout)
            return self._set

    class FakeHttpErr(Exception):
        def __init__(self, status_code: int, msg: str):
            super().__init__(msg)
            self.status_code = status_code

    keys = ["AIzaPacingKey_0001", "AIzaPacingKey_0002", "AIzaPacingKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 5)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 5)

    def _run_concurrent_trial(trial_id: str, seed: int, distinct_prompts: bool, prod_cfg: bool, use_cancel: bool):
        random.seed(seed)
        clock = ConcurrentVirtualClock()
        fake_time = SimpleNamespace(time=clock.time, monotonic=clock.monotonic, sleep=clock.sleep)
        monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
        monkeypatch.setattr("tomtat.llm.base.time", fake_time)

        cfg = load_config()
        cfg["paths"] = {"work": str(tmp_path / f"work_{trial_id}_{seed}")}
        cfg["gemini"]["model"] = "gemini-4-hydrogen"
        cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
        cfg["gemini"]["min_interval_s"] = 13.0
        cfg["gemini"]["min_interval_s_by_model"] = {"gemini-4-hydrogen": 13.0, "gemini-3.8-flash": 13.0}
        cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5, "gemini-3.8-flash": 5}
        cfg["gemini"]["prioritize_primary_model_rpd"] = True
        if prod_cfg:
            cfg["gemini"]["qps_global_cooldown_s"] = 20.0
            cfg["gemini"]["global_min_dispatch_interval_s"] = 2.5
            cfg["gemini"]["backoff_base_s"] = 2.0
            cfg["gemini"]["backoff_max_s"] = 10.0
        else:
            cfg["gemini"]["qps_global_cooldown_s"] = 10.0
            cfg["gemini"]["global_min_dispatch_interval_s"] = 1.5
            cfg["gemini"]["backoff_base_s"] = 1.5
            cfg["gemini"]["backoff_max_s"] = 6.0

        client = GeminiClient(cfg, keys)
        monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

        call_lock = threading.Lock()
        calls: list[tuple[str, str, float]] = []
        counter = [0]

        def fake_call_once(model_name, step, system, prompt, schema, client=None):
            cur_k = getattr(client_ref, "_tls_call_key").value
            t_rel = clock.time() - 1_700_000_000.0
            with call_lock:
                counter[0] += 1
                n = counter[0]
                calls.append((cur_k, model_name, t_rel))
            if n <= 2 and model_name == "gemini-4-hydrogen":
                raise FakeHttpErr(
                    429,
                    "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded.'}}",
                )
            return '{"ok": true}', {}, "completed"

        client_ref = client
        monkeypatch.setattr(client, "_call_once", fake_call_once)

        barrier = threading.Barrier(3)
        errs: list[BaseException] = []
        cancel_ev = VirtualCancelEvent(clock) if use_cancel else None

        def _worker(idx: int):
            clock.enter_worker()
            try:
                barrier.wait(timeout=5.0)
                prm = f"distinct_doc_{idx}" if distinct_prompts else "same_doc_prompt"
                if cancel_ev is not None:
                    with bind_cancel_event(cancel_ev):
                        client.generate_json(step="label", system="sys", prompt=prm, schema={})
                else:
                    client.generate_json(step="label", system="sys", prompt=prm, schema={})
            except BaseException as exc:  # noqa: BLE001
                errs.append(exc)
            finally:
                clock.exit_worker()

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            assert not t.is_alive()

        assert errs == [], f"{trial_id} seed={seed} failed: {errs}"
        by_pair: dict[tuple[str, str], list[float]] = {}
        for k, m, t_rel in calls:
            by_pair.setdefault((k, m), []).append(t_rel)
        for pair, tlist in by_pair.items():
            tlist.sort()
            for a, b in zip(tlist, tlist[1:]):
                assert (b - a) >= 13.0 - 0.05, (
                    f"{trial_id} seed={seed} {pair} violated min_interval_s: {a:.3f} -> {b:.3f} ({b - a:.3f}s)"
                )
            for idx, t_s in enumerate(tlist):
                in_60 = [x for x in tlist[idx:] if x - t_s < 60.0]
                assert len(in_60) <= 5, f"{trial_id} seed={seed} {pair} exceeded rpm_limit: {in_60}"

    for s in range(6):
        _run_concurrent_trial("prod_distinct", s, distinct_prompts=True, prod_cfg=True, use_cancel=False)
        _run_concurrent_trial("same_prompt", s, distinct_prompts=False, prod_cfg=False, use_cancel=False)
    for s in range(2):
        _run_concurrent_trial("cancellable_distinct", s, distinct_prompts=True, prod_cfg=True, use_cancel=True)

    # Kiểm tra pre_call_unusable (khi có xung đột sibling trên (key, model) lúc vào semaphore)
    # và _release_reserved_slot khi hist rỗng không bỏ sót timestamp tương lai trong _next_allowed_ts.
    now_t = 1_700_005_000.0
    fake_static = SimpleNamespace(time=lambda: now_t, monotonic=lambda: now_t, sleep=lambda s: None)
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_static)
    monkeypatch.setattr("tomtat.llm.base.time", fake_static)

    cfg_edge = load_config()
    cfg_edge["paths"] = {"work": str(tmp_path / "work_edge")}
    cfg_edge["gemini"]["min_interval_s"] = 13.0
    cfg_edge["gemini"]["min_interval_s_by_model"] = {"gemini-4-hydrogen": 13.0}
    cfg_edge["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}
    client_edge = GeminiClient(cfg_edge, keys[:1])
    monkeypatch.setattr(client_edge, "_get_or_create_client", lambda k: object())

    k0 = keys[0]
    m0 = "gemini-4-hydrogen"
    # Giả lập luồng A vừa cập nhật timestamp tại now_t - 2.0 (trong vùng vi phạm 13.0s)
    client_edge._model_rpm_tracker[(k0, m0)] = [now_t - 2.0, now_t]
    with client_edge._key_lock:
        assert client_edge._has_sibling_pacing_conflict_unlocked(k0, m0, now_t, now_t) is True

    # Giả lập đặt chỗ trên cặp chưa từng gọi (hist rỗng sau khi hủy), scheduled_ts bị đẩy +20s -> release phải xóa _next_allowed_ts
    client_edge._model_rpm_tracker[(k0, m0)] = [now_t + 20.0]
    client_edge._rpm_tracker[k0] = [now_t + 20.0]
    client_edge._next_allowed_ts[(k0, m0)] = now_t + 33.0
    client_edge._release_reserved_slot(k0, m0, now_t + 20.0)
    assert (k0, m0) not in client_edge._next_allowed_ts


def test_bug_041_hydrogen_timeout_rotates_all_keys_before_fallback_and_never_bans_primary(tmp_path, monkeypatch):
    """BUG-041: Với cấu hình mặc định (prioritize_primary_model_rpd=True):
    1) Timeout 600s (>480s) trên 1-2 key gemini-4-hydrogen KHÔNG được fallback ngay sang gemini-3.8-flash
       và KHÔNG được đưa gemini-4-hydrogen vào _model_outage_until, mà phải xoay qua key Hydrogen khác.
    2) Adaptive thinking_level tự hạ medium -> low khi thử lại sau timeout cùng model.
    3) Chỉ khi TẤT CẢ key Hydrogen khả dụng trong vòng đều timeout mới tạm fallback cho lượt gọi đó.
    """
    import json
    from types import SimpleNamespace
    from tomtat.llm.gemini import GeminiClient

    vclock = {"t": 1_700_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaHydKey_{i:04d}" for i in range(1, 5)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["rpd_soft_cap_margin"] = {}
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0
    cfg["gemini"]["persistent_zero_quota_cycles"] = 0  # > 0.5 để kích hoạt kiểm tra outage/adaptive nếu có
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0

    assert cfg["gemini"]["prioritize_primary_model_rpd"] is True
    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    seen_h_keys: list[tuple[str, str, str | None]] = []

    def rotate_timeout_then_ok(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        tlvl = client_ref._gen_config(step, model_name).get("thinking_level")
        seen_h_keys.append((model_name, cur_k, tlvl))
        # Key #1 & Key #2 trên gemini-4-hydrogen timeout ở 605s (>480s); Key #3 thành công!
        if model_name == "gemini-4-hydrogen" and cur_k in (keys[0], keys[1]):
            vclock["t"] += 605.0
            raise TimeoutError("Request timed out after 600.0s waiting for background interaction.")
        return '{"ok": "hydrogen_survived"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", rotate_timeout_then_ok)

    log_dir = tmp_path / "work" / "H41" / "logs"
    res = client.generate_json(step="abstract", system="sys", prompt="p_h1", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-4-hydrogen"
    assert res.data == {"ok": "hydrogen_survived"}
    assert [m for m, _, _ in seen_h_keys] == ["gemini-4-hydrogen"] * 3
    assert [k for _, k, _ in seen_h_keys] == keys[:3]
    # Lượt 1 ở bước abstract giữ thinking_level=medium; các lượt retry sau timeout hạ xuống low
    assert [tl for _, _, tl in seen_h_keys] == ["medium", "low", "low"]
    # Tuyệt đối không đưa gemini-4-hydrogen vào outage cooldown sau timeout
    assert client._model_outage_until.get("gemini-4-hydrogen", 0.0) == 0.0

    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert [lg.get("action") for lg in logs[:2]] == ["next_key_timeout", "next_key_timeout"]
    assert logs[0]["generation_config"].get("thinking_level") == "medium"
    assert logs[2]["generation_config"].get("thinking_level") == "low"

    # Kể cả server trả 504 trên 1 key Hydrogen, vẫn xoay sang key Hydrogen khác trước
    seen_504: list[tuple[str, str]] = []

    class Err504(Exception):
        status_code = 504

    def one_504_then_ok(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        seen_504.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen" and len(seen_504) == 1:
            vclock["t"] += 590.0
            raise Err504("504 Deadline expired before operation could complete.")
        return '{"ok": "hydrogen_after_504"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", one_504_then_ok)
    res_504 = client.generate_json(step="label", system="sys", prompt="p_h2", schema={})
    assert res_504.model == "gemini-4-hydrogen"
    assert len(seen_504) == 2

    # Khi TẤT CẢ 4 key khả dụng của gemini-4-hydrogen cùng timeout ở vòng 1 -> mới trượt sang gemini-3.8-flash cho lượt đó
    seen_all_fail: list[str] = []

    def all_h_timeout_38_ok(model_name, step, system, prompt, schema, client=None):
        seen_all_fail.append(model_name)
        if model_name == "gemini-4-hydrogen":
            vclock["t"] += 605.0
            raise TimeoutError("Request timed out after 600.0s waiting for background interaction.")
        return '{"ok": "fallback_38"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", all_h_timeout_38_ok)
    res_fb = client.generate_json(step="label", system="sys", prompt="p_h3", schema={})
    assert res_fb.model == "gemini-3.8-flash"
    assert seen_all_fail.count("gemini-4-hydrogen") == len(keys)
    assert client._model_outage_until.get("gemini-4-hydrogen", 0.0) == 0.0


def test_bug_041_38_flash_and_hydrogen_background_wait_ceiling_and_queued_watchdog(tmp_path, monkeypatch):
    """BUG-041:
    1) gemini-3.8-flash nằm trong background_models -> chạy background=True ngay từ lượt 1 với trần 900s (tránh APITimeoutError 420s đồng bộ) và đồng bộ FileService.get_file_logs.
    2) Tác vụ nền chậm tới 720s (vượt mốc 600s cũ) + tối đa 10 lỗi poll tạm vẫn hoàn tất sạch.
    3) Nếu job nền kẹt ở trạng thái 'queued' >= 300s (background_queue_timeout_s) -> ngắt sớm, cancel+delete và đổi key.
    4) Timeout nhỏ (< 60s) trong test không bị ép thành 900s hay chạy nền ngoài ý muốn.
    """
    import copy
    import json
    from types import SimpleNamespace
    from tomtat.llm.gemini import GeminiClient
    from tomtat.services import FileService

    vclock = {"t": 1_700_200_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBgKey_0001", "AIzaBgKey_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    assert "gemini-3.8-flash" in cfg["gemini"]["background_models"]
    assert cfg["gemini"]["background_min_wait_s"] == 900
    assert cfg["gemini"]["background_queue_timeout_s"] == 300

    # Cho gemini-3.8-flash lên đầu chuỗi để test lượt 1 trên 3.8-flash
    cfg_38 = copy.deepcopy(cfg)
    cfg_38["gemini"]["model"] = "gemini-3.8-flash"
    cfg_38["gemini"]["fallback_models"] = ["gemini-3.6-flash"]
    client_38 = GeminiClient(cfg_38, keys)

    cancelled_ids: list[str] = []
    deleted_ids: list[str] = []
    poll_state = {"calls": 0, "transient_left": 7}

    class Fake38BgClient:
        def create(self, **kw):
            assert kw.get("background") is True
            assert kw.get("store") is True
            poll_state["start"] = vclock["t"]
            return SimpleNamespace(id="inter-38-slow", status="in_progress")

        def get(self, *, id, timeout=None):
            poll_state["calls"] += 1
            if poll_state["transient_left"] > 0:
                poll_state["transient_left"] -= 1
                raise TimeoutError("brief poll timeout")
            vclock["t"] += 120.0
            if vclock["t"] - poll_state["start"] >= 720.0:
                return SimpleNamespace(id=id, status="completed", output_text='{"ok": "38_720s"}', usage=None)
            return SimpleNamespace(id=id, status="in_progress")

        def cancel(self, *, id, timeout=None):
            cancelled_ids.append(id)

        def delete(self, *, id, timeout=None):
            deleted_ids.append(id)

    monkeypatch.setattr(client_38, "_get_or_create_client", lambda k: SimpleNamespace(interactions=Fake38BgClient()))
    log_dir = tmp_path / "work" / "S38" / "logs"
    res38 = client_38.generate_json(step="label", system="sys", prompt="p_38", schema={}, log_dir=log_dir, attempt=1)
    assert res38.data == {"ok": "38_720s"}
    raw38 = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert raw38[0]["background"] is True
    assert raw38[0]["timeout_s"] == 900.0

    # FileService không được đánh dấu stale khi log 900s đang chạy ở giây 650
    (log_dir / "active_650s.json").write_text(
        json.dumps({
            "step": "label", "attempt": 1, "model": "gemini-3.8-flash",
            "background": True, "timeout_s": 900.0, "in_progress": True,
            "phase": "calling_api", "started_epoch": __import__("time").time() - 650.0,
        }),
        encoding="utf-8",
    )
    svc = FileService(cfg_38)
    act_entry = next(lg for lg in svc.get_file_logs("S38")["logs"] if lg["filename"] == "active_650s.json")
    assert act_entry["in_progress"] is True

    # Test watchdog kẹt 'queued' trên gemini-4-hydrogen: ngắt sớm sau 300s, cancel+delete và xoay sang key 2 (hoàn tất ở 720s)
    client_h = GeminiClient(cfg, keys)
    create_seq: list[str] = []

    class FakeQueuedThenOk:
        def create(self, **kw):
            cur_k = getattr(client_h, "_tls_call_key").value
            create_seq.append(cur_k)
            iid = f"inter-{len(create_seq)}"
            poll_state[iid] = vclock["t"]
            st0 = "queued" if len(create_seq) == 1 else "in_progress"
            return SimpleNamespace(id=iid, status=st0)

        def get(self, *, id, timeout=None):
            if id == "inter-1":
                vclock["t"] += 160.0
                return SimpleNamespace(id=id, status="queued")
            vclock["t"] += 150.0
            if vclock["t"] - poll_state[id] >= 720.0:
                return SimpleNamespace(id=id, status="completed", output_text='{"ok": "h_720s"}', usage=None)
            return SimpleNamespace(id=id, status="in_progress")

        def cancel(self, *, id, timeout=None):
            cancelled_ids.append(id)

        def delete(self, *, id, timeout=None):
            deleted_ids.append(id)

    monkeypatch.setattr(client_h, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeQueuedThenOk()))
    res_h = client_h.generate_json(step="abstract", system="sys", prompt="p_h_q", schema={})
    assert res_h.data == {"ok": "h_720s"}
    assert len(create_seq) == 2
    assert "inter-1" in cancelled_ids and "inter-1" in deleted_ids

    # Timeout nhỏ (< 60s) trong test không bị ép background hay nới thành 900s
    fake_sync_inter = SimpleNamespace(create=lambda **kw: None, get=lambda **kw: None)
    assert client_38._should_use_background(15.0, SimpleNamespace(interactions=fake_sync_inter), model_name="gemini-3.8-flash") is False


def test_bug_041_transient_background_processing_429_does_not_lock_keys_or_strikes(tmp_path, monkeypatch):
    """BUG-041 (cập nhật chủ đích theo BUG-045): Lỗi chạy nền
    `_BackgroundInteractionError: 429 RESOURCE_EXHAUSTED: There was a problem processing your request`
    phải được phân loại qua `_is_transient_processing_429`:
    1) Ở 1–2 lần đầu KHÔNG khóa vĩnh viễn ngay (đặt cooldown theo cặp (key, model) và ghi `cooldown_bg_overload`
       với `rate_limit_kind='bg_processing_429'`), và một lượt thành công xen giữa sẽ xóa sạch strikes_429.
    2) Chỉ khi chạm đủ 3 lần liên tiếp mới khóa `(key, model)` sang `429_bg_3x` (xem chi tiết ở `test_bug_045_*`),
       và `_heal_regional_rpm_exhausted_items` mặc định không tự mở khóa các mục `429_bg_3x` / `bg_processing_429`.
    3) modals.js vẫn hiển thị nhãn `bg_processing_429` / `QUÁ TẢI XỬ LÝ NỀN` và phân biệt rõ khi đã khóa RPD (`mark_exhausted_rpd`).
    """
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from tomtat.llm import get_key_rpd_details
    from tomtat.llm.base import _heal_regional_rpm_exhausted_items, _is_transient_processing_429
    from tomtat.llm.gemini import GeminiClient

    bg_err_msg = "RESOURCE_EXHAUSTED: There was a problem processing your request. You will only be charged for tokens successfully generated."
    assert _is_transient_processing_429(bg_err_msg.lower()) is True
    assert _is_transient_processing_429("Quota exceeded: 20 requests per day") is False
    assert _is_transient_processing_429("quota_limit_value: 0") is False

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBg429_0001", "AIzaBg429_0002", "AIzaBg429_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen"]

    client = GeminiClient(cfg, keys)
    attempts_by_key: dict[str, int] = {}
    force_ok_keys: set[str] = set()

    class FakeBgOverloadClient:
        def create(self, **kw):
            cur_k = getattr(client, "_tls_call_key").value
            attempts_by_key[cur_k] = attempts_by_key.get(cur_k, 0) + 1
            if cur_k in (keys[0], keys[1]) and cur_k not in force_ok_keys:
                return SimpleNamespace(id=f"bg-fail-{cur_k}", status="in_progress")
            return SimpleNamespace(id="bg-ok", status="completed", output_text='{"ok": true}', usage=None)

        def get(self, *, id, timeout=None):
            return SimpleNamespace(
                id=id,
                status="failed",
                errors=[{"code": "RESOURCE_EXHAUSTED", "message": "There was a problem processing your request. You will only be charged for tokens successfully generated."}],
            )

        def cancel(self, *, id, timeout=None):
            pass

        def delete(self, *, id, timeout=None):
            pass

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBgOverloadClient()))
    log_dir = tmp_path / "work" / "BG429" / "logs"

    # 1-2 lần lỗi bg_429 trên key[0], key[1] chưa khóa RPD ngay (chỉ strike 1, 2)
    for run_i in range(2):
        client._model_cursor["gemini-4-hydrogen"] = 0
        res = client.generate_json(step="label", system="sys", prompt=f"p_{run_i}", schema={}, log_dir=log_dir, attempt=1)
        assert res.model == "gemini-4-hydrogen"
        assert res.data == {"ok": True}

    assert (keys[0], "gemini-4-hydrogen") not in client._exhausted
    assert (keys[1], "gemini-4-hydrogen") not in client._exhausted
    assert client._idle_429_strikes.get((keys[0], "gemini-4-hydrogen")) == 2
    assert client._idle_429_strikes.get((keys[1], "gemini-4-hydrogen")) == 2

    # Khi key[0] gọi thành công ở lượt kế tiếp -> reset strikes về 0
    force_ok_keys.add(keys[0])
    client._model_cursor["gemini-4-hydrogen"] = 0
    res_ok = client.generate_json(step="label", system="sys", prompt="p_recover", schema={}, log_dir=log_dir, attempt=1)
    assert res_ok.data == {"ok": True}
    assert (keys[0], "gemini-4-hydrogen") not in client._idle_429_strikes

    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert any(lg.get("action") == "cooldown_bg_overload" and lg.get("rate_limit_kind") == "bg_processing_429" for lg in logs)
    assert not any(lg.get("action") == "mark_exhausted_rpd" for lg in logs)

    # Mặc định (BUG-045), các mục 429_bg_3x / 429_project_3x bị khóa do bg_processing_429 KHÔNG tự bị mở khóa oan
    qfile = tmp_path / "work" / "quota_exhausted.json"
    qfile.write_text(json.dumps({
        "date": "2026-11-21",
        "schema_version": 2,
        "exhausted": [
            {"key": keys[0], "model": "gemini-4-hydrogen"},
            {"key": keys[1], "model": "gemini-4-hydrogen"},
            {"key": keys[2], "model": "gemini-4-hydrogen"},
        ],
        "exhausted_meta": [
            {"key": keys[0], "model": "gemini-4-hydrogen", "reason": "429_bg_3x", "error": bg_err_msg, "at": "2026-11-21T16:00:00"},
            {"key": keys[1], "model": "gemini-4-hydrogen", "reason": "429_daily", "error": "20 requests per day exceeded", "at": "2026-11-21T16:00:00"},
            {"key": keys[2], "model": "gemini-4-hydrogen", "reason": "invalid_key", "error": "API key not valid", "at": "2026-11-21T16:00:00"},
        ],
        "strikes_429": [
            {"key": keys[0], "model": "gemini-3.8-flash", "count": 2},
        ],
    }), encoding="utf-8")

    (log_dir / "20261121-160000-000001_label_1_t1.json").write_text(json.dumps({
        "step": "label", "attempt": 1, "model": "gemini-3.8-flash",
        "key_label": "Key #1 (...0001)", "action": "cooldown_bg_overload",
        "error": f"_BackgroundInteractionError: {bg_err_msg}", "in_progress": False,
    }), encoding="utf-8")

    reloaded = GeminiClient(cfg, keys)
    assert (keys[0], "gemini-4-hydrogen") in reloaded._exhausted
    assert (keys[1], "gemini-4-hydrogen") in reloaded._exhausted
    assert (keys[2], "gemini-4-hydrogen") in reloaded._exhausted
    assert reloaded._idle_429_strikes.get((keys[0], "gemini-3.8-flash")) == 2

    det = get_key_rpd_details(cfg, api_keys=keys, live_client=None)
    assert det["keys"][0]["models"]["gemini-4-hydrogen"]["exhausted"] is True
    assert det["keys"][0]["models"]["gemini-4-hydrogen"]["reason_code"] == "429_bg_3x"
    assert det["keys"][1]["models"]["gemini-4-hydrogen"]["exhausted"] is True

    # Hàm trợ giúp _heal_regional_rpm_exhausted_items khi bật tường minh include_transient_processing=True vẫn hoạt động có kiểm soát
    healed_exh, _, _, changed_opt = _heal_regional_rpm_exhausted_items(
        tmp_path / "work", "2026-11-21",
        [{"key": keys[0], "model": "gemini-4-hydrogen"}],
        {(keys[0], "gemini-4-hydrogen"): {"reason": "429_bg_3x", "error": bg_err_msg, "at": ""}},
        {},
        api_keys=keys,
        include_transient_processing=True,
    )
    assert changed_opt is True
    assert healed_exh == []

    modals_js = read_frontend_source("modals")
    assert "bg_processing_429" in modals_js
    assert "QUÁ TẢI XỬ LÝ NỀN" in modals_js


def test_bug_041_retry_payload_differentiation_and_sync_fallback_bg_upgrade(tmp_path, monkeypatch):
    """BUG-041:
    1) Khi retry trên prompt dài sau 429 QPS, _differentiate_request_payload biến đổi đa tầng cả system lẫn neo đầu VĂN BẢN.
    2) Nếu một model không nằm trong background_models chạy đồng bộ (used_bg=False) gặp APITimeoutError,
       lượt thử kế tiếp tự bật force_bg_next=True chuyển sang background=True thay vì tiếp tục kẹt đồng bộ.
    """
    from types import SimpleNamespace
    from google.genai._gaos.lib.compat_errors import APITimeoutError
    from tomtat.llm.gemini import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaSyncBg_0001", "AIzaSyncBg_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["rpd_soft_cap_margin"] = {}
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0
    cfg["gemini"]["persistent_zero_quota_cycles"] = 0
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = []  # Ép lượt 1 chạy đồng bộ trên 3.8-flash (420s < 540s)
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["model"] = "gemini-3.8-flash"
    cfg["gemini"]["fallback_models"] = ["gemini-3.6-flash"]

    client = GeminiClient(cfg, keys)
    long_prm = (
        "Tiêu đề kiểm thử\n"
        + ("Nội dung quy tắc dài để vượt ngưỡng 500 ký tự " * 14)
        + "\n## DỮ LIỆU ĐẦU VÀO\n=== VĂN BẢN 1 ===\nĐây là đoạn văn bản gốc số 1."
    )
    csys, cprm = client._differentiate_request_payload(
        "label", "Hệ thống gốc", long_prm,
        cur_model="gemini-4-hydrogen", key_lbl="Key #2 (...0002)",
        net_try=2, attempt=1, global_qps_hits=1, qps_pass=1,
    )
    assert csys == "Hệ thống gốc"
    assert cprm == long_prm

    bg_flags: list[bool] = []

    class FakeSyncTimeoutThenBgOk:
        def create(self, **kw):
            is_bg = bool(kw.get("background", False))
            bg_flags.append(is_bg)
            if not is_bg:
                raise APITimeoutError(request=None)
            return SimpleNamespace(id="bg-upgraded", status="completed", output_text='{"ok": "bg_upgraded"}', usage=None)

        def get(self, *, id, timeout=None):
            return SimpleNamespace(id=id, status="completed", output_text='{"ok": "bg_upgraded"}', usage=None)

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeSyncTimeoutThenBgOk()))
    res = client.generate_json(step="label", system="sys", prompt="p_sync_upgrade", schema={})
    assert res.data == {"ok": "bg_upgraded"}
    assert bg_flags == [False, True]


def test_bug_043_primary_model_does_not_fallback_after_three_qps_errors_while_keys_remain(tmp_path, monkeypatch):
    """BUG-043: Khi prioritize_primary_model_rpd=True (mặc định), gặp >= 3 lần lỗi 429 QPS liên tiếp
    trên model chính (gemini-4-hydrogen) KHÔNG được bỏ Hydrogen nhảy xuống gemini-3.8-flash ở lượt #4
    chừng nào vẫn còn API key khả dụng chưa thử trên gemini-4-hydrogen."""
    import json

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaHydQps_{i:04d}" for i in range(1, 7)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    assert cfg["gemini"]["prioritize_primary_model_rpd"] is True

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err429Qps(Exception):
        status_code = 429

    qps_msg = (
        "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical "
        "or near-identical request payloads has been exceeded. See https://ai.dev/rate-limit to manage "
        "your rate limits.', 'code': 'too_many_requests'}}"
    )
    calls: list[tuple[str, str]] = []

    def four_qps_then_ok_on_hydrogen(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        # 4 lượt đầu tiên (vượt ngưỡng 3 lần cũ) đều gặp 429 QPS; lượt thứ 5 thành công ngay trên Hydrogen!
        if len(calls) <= 4:
            raise Err429Qps(qps_msg)
        return '{"ok": "stayed_on_hydrogen"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", four_qps_then_ok_on_hydrogen)

    log_dir = tmp_path / "work" / "S_QPS43" / "logs"
    res = client.generate_json(
        step="abstract", system="sys", prompt="p_qps_stay_hydrogen", schema={}, log_dir=log_dir, attempt=1
    )
    assert res.model == "gemini-4-hydrogen"
    assert res.data == {"ok": "stayed_on_hydrogen"}
    # Cả 5 lượt gọi (4 lần QPS + 1 lần OK) đều phải giữ trên gemini-4-hydrogen, tuyệt đối không nhảy sang 3.8-flash ở lượt #4
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * 5
    assert [k for _, k in calls] == keys[:5]
    assert len(client._exhausted) == 0

    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    assert len(logs) == 5
    assert all(lg["model"] == "gemini-4-hydrogen" for lg in logs)
    assert [lg.get("qps_retry") for lg in logs[:4]] == [1, 2, 3, 4]
    assert logs[4]["status"] == "completed"

    # Nếu đã thử hết toàn bộ 6 key của gemini-4-hydrogen trong vòng 1 mà cả 6 key đều bị 429 QPS,
    # thì mới chuyển sang model dự phòng kế tiếp (không lặp lại thêm 2 vòng x 6 = 12 lần QPS vô ích trên Hydrogen)
    calls.clear()

    def all_six_hydrogen_qps_then_38_ok(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            raise Err429Qps(qps_msg)
        return '{"ok": "fallback_after_full_hydrogen_round"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", all_six_hydrogen_qps_then_38_ok)
    res_fb = client.generate_json(step="abstract", system="sys", prompt="p_qps_full_round", schema={}, attempt=1)
    assert res_fb.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * len(keys) + ["gemini-3.8-flash"]


def test_bug_045_bg_processing_429_cools_down_and_exhausts_after_three_strikes(tmp_path, monkeypatch):
    """BUG-045: Khi Google trả `_BackgroundInteractionError: 429 RESOURCE_EXHAUSTED: There was a problem processing your request`:
    1) Strike 1 & 2 đặt cooldown theo (key, model) (`>= 180s`, `>= 300s`, reason='bg_overload'),
       ghi `cooldown_bg_overload`, KHÔNG lặp lại Round 2/3 trong cùng lượt gọi (`all_cooled_in_round`),
       và các lượt gọi kế tiếp trong lúc cooldown phải bỏ qua model đó trong 0s (0 API calls).
    2) Đủ 3 lần liên tiếp (không thành công xen giữa) phải khóa `(key, model)` sang `_exhausted`
       với `reason='429_bg_3x'`, `action='mark_exhausted_rpd'`, giữ nguyên sau khi khởi tạo lại `GeminiClient`
       (không bị `_heal_regional_rpm_exhausted_items` mở khóa oan), nhưng không khóa nhầm model khác.
    3) Một lượt thành công xen giữa trước strike 3 sẽ xóa sạch `strikes_429` và cooldown.
    """
    import json
    from types import SimpleNamespace
    from tomtat.llm.gemini import GeminiClient

    vclock = {"t": 1_700_300_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBg45_0001", "AIzaBg45_0002", "AIzaBg45_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 1.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["background_poll_interval_s"] = 0.01

    client = GeminiClient(cfg, keys)
    active_client_box = [client]
    calls: list[tuple[str, str]] = []
    mode_by_pair: dict[tuple[str, str], str] = {}
    fail_ts: dict[tuple[str, str], float] = {}

    class FakeBgAndFallbackClient:
        def create(self, **kw):
            cur_k = getattr(active_client_box[0], "_tls_call_key").value
            m = kw.get("model", "")
            calls.append((m, cur_k))
            act = mode_by_pair.get((m, cur_k))
            if act is None:
                act = "bg_429" if m == "gemini-4-hydrogen" else "ok"
            if act == "reg_rpm":
                class ErrReg429(Exception):
                    status_code = 429
                raise ErrReg429(_REGIONAL_RPM_429_WITH_ZERO)
            if act == "bg_429":
                return SimpleNamespace(id=f"bg45|{m}|{cur_k}", status="in_progress")
            return SimpleNamespace(id="ok-id", status="completed", output_text='{"ok": true}', usage=None)

        def get(self, *, id, timeout=None):
            _, m, cur_k = id.split("|", 2)
            fail_ts[(m, cur_k)] = vclock["t"]
            return SimpleNamespace(
                id=id,
                status="failed",
                errors=[{
                    "code": "RESOURCE_EXHAUSTED",
                    "message": "There was a problem processing your request. You will only be charged for tokens successfully generated.",
                }],
            )

        def cancel(self, *, id, timeout=None):
            pass

        def delete(self, *, id, timeout=None):
            pass

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBgAndFallbackClient()))
    log_dir = tmp_path / "work" / "BG45" / "logs"

    # Pass 1: Cả 3 key Hydrogen bị bg_429 -> chỉ thử đúng 1 vòng (3 lần, KHÔNG lặp 3x3=9 lần), chuyển ngay sang 3.8-flash
    r1 = client.generate_json(step="abstract", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert r1.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * 3 + ["gemini-3.8-flash"]
    for k in keys:
        assert (k, "gemini-4-hydrogen") not in client._exhausted
        assert client._idle_429_strikes[(k, "gemini-4-hydrogen")] == 1
        assert abs((client._pair_cooldown[(k, "gemini-4-hydrogen")] - fail_ts[("gemini-4-hydrogen", k)]) - 180.0) < 0.05
        assert client._pair_cooldown_reason[(k, "gemini-4-hydrogen")] == "bg_overload"

    # Trong thời gian cooldown (t + 5s): file kế tiếp phải bỏ qua Hydrogen trong 0s (0 lần gọi Hydrogen)
    vclock["t"] += 5.0
    calls.clear()
    sleep_log.clear()
    r_skip1 = client.generate_json(step="abstract", system="sys", prompt="p_skip1", schema={}, log_dir=log_dir, attempt=1)
    assert r_skip1.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-3.8-flash"]
    assert sleep_log == []

    # Pass 2 (sau hết cooldown 180s): thử lại 1 vòng Hydrogen -> strike 2, cooldown == 300s
    vclock["t"] += 190.0
    calls.clear()
    r2 = client.generate_json(step="abstract", system="sys", prompt="p2", schema={}, log_dir=log_dir, attempt=1)
    assert r2.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * 3 + ["gemini-3.8-flash"]
    for k in keys:
        assert (k, "gemini-4-hydrogen") not in client._exhausted
        assert client._idle_429_strikes[(k, "gemini-4-hydrogen")] == 2
        assert abs((client._pair_cooldown[(k, "gemini-4-hydrogen")] - fail_ts[("gemini-4-hydrogen", k)]) - 300.0) < 0.05

    # Trong cooldown 300s (t + 200s): vẫn bỏ qua Hydrogen tức thì (0 lần gọi Hydrogen)
    vclock["t"] += 200.0
    calls.clear()
    r_skip2 = client.generate_json(step="abstract", system="sys", prompt="p_skip2", schema={}, log_dir=log_dir, attempt=1)
    assert r_skip2.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-3.8-flash"]

    # Pass 3 (sau hết cooldown 300s): strike 3 -> khóa vĩnh viễn trong chu kỳ ngày (429_bg_3x)
    vclock["t"] += 120.0
    calls.clear()
    r3 = client.generate_json(step="abstract", system="sys", prompt="p3", schema={}, log_dir=log_dir, attempt=1)
    assert r3.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"] * 3 + ["gemini-3.8-flash"]
    for k in keys:
        assert (k, "gemini-4-hydrogen") in client._exhausted
        assert client._exhausted_meta[(k, "gemini-4-hydrogen")]["reason"] == "429_bg_3x"
        assert (k, "gemini-4-hydrogen") not in client._idle_429_strikes
        assert (k, "gemini-3.8-flash") not in client._exhausted

    # Khởi tạo lại GeminiClient mới (nạp quota_exhausted.json): vẫn khóa 429_bg_3x, gọi tiếp không bao giờ chạm Hydrogen nữa
    vclock["t"] += 3600.0
    reloaded = GeminiClient(cfg, keys)
    active_client_box[0] = reloaded
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBgAndFallbackClient()))
    for k in keys:
        assert (k, "gemini-4-hydrogen") in reloaded._exhausted
        assert reloaded._exhausted_meta[(k, "gemini-4-hydrogen")]["reason"] == "429_bg_3x"
    calls.clear()
    r4 = reloaded.generate_json(step="abstract", system="sys", prompt="p4", schema={}, log_dir=log_dir, attempt=1)
    assert r4.model == "gemini-3.8-flash"
    assert [m for m, _ in calls] == ["gemini-3.8-flash"]

    # Kiểm tra log ghi đủ cooldown_bg_overload (1/3, 2/3) và mark_exhausted_rpd (3/3)
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    bg_logs = [lg for lg in logs if lg.get("rate_limit_kind") == "bg_processing_429"]
    assert any(lg.get("action") == "cooldown_bg_overload" and lg.get("strikes_429") == 1 for lg in bg_logs)
    assert any(lg.get("action") == "cooldown_bg_overload" and lg.get("strikes_429") == 2 for lg in bg_logs)
    assert any(lg.get("action") == "mark_exhausted_rpd" and lg.get("strikes_429") == 3 for lg in bg_logs)

    # Kiểm tra vòng hỗn hợp (1 key regional_rpm + 2 key bg_429) -> dừng sau Round 1 & hồi phục khi thành công trước strike 3
    reloaded.unlock_quota()
    calls.clear()
    mode_by_pair[("gemini-4-hydrogen", keys[0])] = "reg_rpm"
    mode_by_pair[("gemini-4-hydrogen", keys[1])] = "bg_429"
    mode_by_pair[("gemini-4-hydrogen", keys[2])] = "bg_429"
    r_mix = reloaded.generate_json(step="abstract", system="sys", prompt="p_mix", schema={})
    assert r_mix.model == "gemini-3.8-flash"
    assert len([c for c in calls if c[0] == "gemini-4-hydrogen"]) == 3
    assert reloaded._idle_429_strikes.get((keys[0], "gemini-4-hydrogen"), 0) == 0
    assert reloaded._idle_429_strikes[(keys[1], "gemini-4-hydrogen")] == 1

    # Cho key[1] thành công sau strike 1 -> reset strike về 0
    vclock["t"] += 200.0
    mode_by_pair[("gemini-4-hydrogen", keys[1])] = "ok"
    reloaded._model_cursor["gemini-4-hydrogen"] = 1
    r_rec = reloaded.generate_json(step="abstract", system="sys", prompt="p_rec", schema={})
    assert r_rec.model == "gemini-4-hydrogen"
    assert (keys[1], "gemini-4-hydrogen") not in reloaded._idle_429_strikes
    assert (keys[1], "gemini-4-hydrogen") not in reloaded._pair_cooldown


def test_bug_045_bg_processing_429_ui_cli_rpd_details_and_unlock_contract(tmp_path, monkeypatch, capsys):
    """BUG-045: Kiểm tra hợp đồng hiển thị/thống kê bg_processing_429 trên get_rpd_status, get_key_rpd_details,
    FileService.get_file_logs, CLI `tomtat rpd`, probe_key_model (429_probe), unlock_quota(), modals.js và app.css."""
    import argparse
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from tomtat.cli import cmd_rpd
    from tomtat.config import Config
    from tomtat.llm import get_key_rpd_details, get_rpd_status
    from tomtat.llm.gemini import GeminiClient
    from tomtat.services import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBgUi45_0001", "AIzaBgUi45_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg_dict = load_config()
    cfg_dict["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg_dict.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg = Config(cfg_dict)
    cfg.root = cfg_dict.root
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input" / "BG45UI.docx").write_bytes(sample_bytes)

    client = GeminiClient(cfg, keys)
    with client._key_lock:
        client._key_bg_429_counts[(keys[0], "gemini-4-hydrogen")] = 3
        client._mark_exhausted(
            keys[0], "gemini-4-hydrogen",
            reason="429_bg_3x",
            error="_BackgroundInteractionError: Error code: 429 - RESOURCE_EXHAUSTED: There was a problem processing your request.",
        )
        client._key_bg_429_counts[(keys[1], "gemini-4-hydrogen")] = 1
        client._idle_429_strikes[(keys[1], "gemini-4-hydrogen")] = 1
        client._set_cooldown(keys[1], 180.0, model="gemini-4-hydrogen", reason="bg_overload")
        client._save_quota_state_unlocked()

    logs_dir = tmp_path / "work" / "BG45UI" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "20261121-200001-000001_abstract_1_t1.json").write_text(
        json.dumps({
            "started_at": "2026-11-21T20:00:01",
            "started_epoch": 1763730001.0,
            "step": "abstract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-4-hydrogen",
            "key_label": "Key #2 (...0002)",
            "action": "cooldown_bg_overload",
            "strikes_429": 1,
            "in_progress": False,
            "status": "error",
            "duration_s": 11.2,
            "error": "_BackgroundInteractionError: Error code: 429 - There was a problem processing your request.",
        }),
        encoding="utf-8",
    )
    (logs_dir / "20261121-200002-000002_abstract_1_t2.json").write_text(
        json.dumps({
            "started_at": "2026-11-21T20:00:02",
            "started_epoch": 1763730002.0,
            "step": "abstract",
            "attempt": 1,
            "net_try": 2,
            "model": "gemini-4-hydrogen",
            "key_label": "Key #1 (...0001)",
            "action": "mark_exhausted_rpd",
            "rate_limit_kind": "bg_processing_429",
            "strikes_429": 3,
            "in_progress": False,
            "status": "error",
            "duration_s": 10.8,
            "error": "_BackgroundInteractionError: Error code: 429 - There was a problem processing your request.",
        }),
        encoding="utf-8",
    )

    rpd_st = {x["model"]: x for x in get_rpd_status(cfg, api_keys=keys)}
    assert rpd_st["gemini-4-hydrogen"]["bg_429_used"] == 2
    assert rpd_st["gemini-4-hydrogen"]["exhausted_keys"] == 1

    det = get_key_rpd_details(cfg, api_keys=keys, live_client=client)
    c0 = det["keys"][0]["models"]["gemini-4-hydrogen"]
    c1 = det["keys"][1]["models"]["gemini-4-hydrogen"]
    assert c0["status"] == "exhausted"
    assert c0["reason_code"] == "429_bg_3x"
    assert "429 xử lý nền" in c0["reason_vi"]
    assert c0["bg_429_count"] == 3
    assert c1["status"] == "cooldown_bg_overload"
    assert "429 nền" in c1["status_vi"]
    assert c1["bg_429_count"] == 1

    # FileService trả đủ rate_limit_kind & strikes_429
    svc = FileService(cfg)
    f_logs = svc.get_file_logs("BG45UI")["logs"]
    assert f_logs[0]["action"] == "mark_exhausted_rpd"
    assert f_logs[0]["rate_limit_kind"] == "bg_processing_429"
    assert f_logs[0]["strikes_429"] == 3
    assert f_logs[1]["action"] == "cooldown_bg_overload"
    assert f_logs[1]["rate_limit_kind"] == "bg_processing_429"
    assert f_logs[1]["strikes_429"] == 1

    # CLI `tomtat rpd --exhausted-only` hiển thị cả 429_nền và cooldown_bg_overload
    cmd_rpd(argparse.Namespace(unlock=False, model="gemini-4-hydrogen", exhausted_only=True), cfg)
    out = capsys.readouterr().out
    assert "429_nền=" in out
    assert "Key #1 (...0001)" in out
    assert "Key #2 (...0002)" in out

    # unlock_quota() không tham số phải dọn sạch cả _pair_cooldown & _pair_cooldown_reason
    assert client.unlock_quota() >= 1
    assert not client._pair_cooldown
    assert not client._pair_cooldown_reason
    assert not client._exhausted

    # probe_key_model nhận 429 tổng quát không phải RPM/QPS -> đánh dấu 429_probe đồng bộ với outcome='exhausted_rpd'
    class ErrGeneric429(Exception):
        status_code = 429

    monkeypatch.setattr(
        client,
        "_get_or_create_client",
        lambda k: SimpleNamespace(interactions=SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(ErrGeneric429("RESOURCE_EXHAUSTED")))),
    )
    pr = client.probe_key_model(keys[0], "gemini-4-hydrogen")
    assert pr["outcome"] == "exhausted_rpd"
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "429_probe"

    # Kiểm tra hợp đồng modals.js và app.css
    modals_js = read_frontend_source("modals")
    app_css = read_frontend_source("css")
    assert 'lg.action === "mark_exhausted_rpd"' in modals_js
    assert "3/3 lỗi 429 xử lý nền" in modals_js
    assert "cooldown_bg_overload" in modals_js
    assert "bg_429_count" in modals_js
    assert ".rpd-st-cooldown_bg_overload" in app_css


def test_bug_046_suspended_keys_persist_across_cycle_reset_and_bulk_unlock(tmp_path, monkeypatch):
    """BUG-046:
    1) Key gặp 401 ACCOUNT_STATE_INVALID hoặc 403 CONSUMER_SUSPENDED bị khóa ngay mọi model,
       ghi vào work/disabled_keys.json, KHÔNG tính RPD, và phân loại rõ disabled_kind.
    2) Mở khóa hàng loạt (unlock_quota() / unlock_quota_on_disk()) VÀ chuyển sang chu kỳ mới
       sau 15:00 VN (cycle_date đổi) KHÔNG tự mở khóa các key đã bị vô hiệu hóa/suspended.
    3) Nếu người dùng kháng nghị thành công và probe_key_model trả 200 OK, key tự động được
       gỡ khỏi disabled_keys.json và mở khóa trở lại.
    """
    import json
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, get_key_rpd_details, get_rpd_status, unlock_quota_on_disk
    from tomtat.llm.base import _error_consumes_rpd

    cur_cycle = {"date": "2026-11-21"}
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cur_cycle["date"])

    keys = [
        "AIzaBug46_DeadSA_0001",
        "AIzaBug46_SuspPj_0002",
        "AIzaBug46_Daily_0003",
        "AIzaBug46_Good_0004",
    ]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    sa_err_msg = (
        "Error code: 401 - [{'error': {'code': 401, "
        "'message': 'The bound service account is deleted or disabled. "
        "The service account bound to the API key must be active.', "
        "'status': 'UNAUTHENTICATED', 'details': [{'reason': 'ACCOUNT_STATE_INVALID'}]}}] "
    )
    proj_err_msg = (
        "Error code: 403 - [{'error': {'code': 403, "
        "'message': 'Project has been suspended.', 'status': 'PERMISSION_DENIED', "
        "'details': [{'reason': 'CONSUMER_SUSPENDED'}]}}]"
    )
    assert _error_consumes_rpd(sa_err_msg) is False
    assert _error_consumes_rpd(proj_err_msg) is False

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class ErrAuth(Exception):
        def __init__(self, code: int, msg: str):
            super().__init__(msg)
            self.status_code = code

    def call_with_dead_key(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        if cur_k == keys[0]:
            raise ErrAuth(401, sa_err_msg)
        return '{"ok": "good"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", call_with_dead_key)
    res = client.generate_json(step="label", system="sys", prompt="p_46", schema={}, attempt=1)
    assert res.data == {"ok": "good"}

    dis_file = tmp_path / "work" / "disabled_keys.json"
    assert dis_file.exists()
    dis_data = json.loads(dis_file.read_text(encoding="utf-8"))
    assert len(dis_data["disabled"]) == 1
    assert dis_data["disabled"][0]["key"] == keys[0]
    assert dis_data["disabled"][0]["kind"] == "suspended_sa"
    for m in client._all_configured_models():
        assert (keys[0], m) in client._exhausted
        assert client._exhausted_meta[(keys[0], m)]["reason"] == "invalid_key"
        assert client._exhausted_meta[(keys[0], m)]["disabled_kind"] == "suspended_sa"

    # probe_key_model gặp 403 CONSUMER_SUSPENDED -> cách ly vĩnh viễn với kind='suspended_project'
    probe_behavior = {"mode": "suspended_proj"}

    def fake_probe_create(**kwargs):
        if probe_behavior["mode"] == "suspended_proj":
            raise ErrAuth(403, proj_err_msg)
        return SimpleNamespace(
            status="completed",
            outputs=[SimpleNamespace(type="text", text='{"ok": true}')],
            usage=None,
            id="probe_ok",
            previous_interaction_id=None,
        )

    monkeypatch.setattr(
        client,
        "_get_or_create_client",
        lambda k: SimpleNamespace(interactions=SimpleNamespace(create=fake_probe_create)),
    )
    pr_susp = client.probe_key_model(keys[1], "gemini-4-hydrogen")
    assert pr_susp["outcome"] == "invalid_key"
    assert pr_susp["disabled_kind"] == "suspended_project"
    for m in client._all_configured_models():
        assert (keys[1], m) in client._exhausted

    # Key thứ 3 bị hết RPD ngày thông thường
    client._mark_exhausted(keys[2], "gemini-4-hydrogen", reason="429_daily", error="20 requests per day")

    # Mở khóa hàng loạt trên RAM và trên đĩa: Key #3 được mở, Key #1 & #2 VẪN bị cách ly!
    client.unlock_quota()
    assert (keys[2], "gemini-4-hydrogen") not in client._exhausted
    for m in client._all_configured_models():
        assert (keys[0], m) in client._exhausted
        assert (keys[1], m) in client._exhausted

    client._mark_exhausted(keys[2], "gemini-4-hydrogen", reason="429_daily", error="20 requests per day")
    unlock_quota_on_disk(cfg, api_keys=keys)
    det_after_bulk = get_key_rpd_details(cfg, api_keys=keys)
    assert det_after_bulk["disabled_keys_count"] == 2
    assert det_after_bulk["active_key_count"] == 2
    assert det_after_bulk["keys"][2]["models"]["gemini-4-hydrogen"]["exhausted"] is False
    assert det_after_bulk["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "invalid_key"
    assert det_after_bulk["keys"][1]["models"]["gemini-4-hydrogen"]["status"] == "invalid_key"

    # Chuyển sang chu kỳ 15:00 VN ngày hôm sau ("2026-11-22"):
    # quota_exhausted.json bị xóa/reset, nhưng Keys #1 & #2 VẪN tự động khóa ở cả Client lẫn RPD status!
    cur_cycle["date"] = "2026-11-22"
    client._check_and_reset_cycle()
    assert (keys[2], "gemini-4-hydrogen") not in client._exhausted
    for m in client._all_configured_models():
        assert (keys[0], m) in client._exhausted
        assert (keys[1], m) in client._exhausted

    reloaded = GeminiClient(cfg, keys)
    for m in reloaded._all_configured_models():
        assert (keys[0], m) in reloaded._exhausted
        assert (keys[1], m) in reloaded._exhausted
    st_next = get_rpd_status(cfg, api_keys=keys)
    assert st_next[0]["disabled_keys_count"] == 2
    assert st_next[0]["active_key_count"] == 2
    assert st_next[0]["available_keys"] == 2

    # Khi kháng nghị thành công & probe_key_model trả 200 OK -> gỡ khỏi disabled_keys.json
    monkeypatch.setattr(
        reloaded,
        "_get_or_create_client",
        lambda k: SimpleNamespace(interactions=SimpleNamespace(create=fake_probe_create)),
    )
    probe_behavior["mode"] = "ok"
    pr_ok = reloaded.probe_key_model(keys[0], "gemini-4-hydrogen")
    assert pr_ok["outcome"] == "available"
    assert pr_ok["unlocked"] is True
    for m in reloaded._all_configured_models():
        assert (keys[0], m) not in reloaded._exhausted
        assert (keys[1], m) in reloaded._exhausted
    dis_after_heal = json.loads(dis_file.read_text(encoding="utf-8"))
    assert [it["key"] for it in dis_after_heal["disabled"]] == [keys[1]]


def test_bug_046_zero_quota_regional_backoff_escalates_and_spreads_without_exhausting(tmp_path, monkeypatch):
    """BUG-046:
    1) Với project bị cấp quota_limit_value='0' theo vùng (như Key #17..#29), 3 lần đầu giữ
       cooldown 65s (bảo toàn invariant BUG-040), từ lần thứ 4 liên tiếp không OK tự leo thang
       900s -> 3600s -> 7200s và tự lan sang các model khác của cùng key khi >= 3 model bị.
    2) TUYỆT ĐỐI không thêm cặp (key, model) đó vào _exhausted hay _idle_429_strikes.
    3) get_key_rpd_details nhận diện zero_quota_suspected từ log thực tế (OK=0 + >=3 lỗi limit=0).
    """
    import json
    import time as _time
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, get_key_rpd_details

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)

    keys = [
        "AIzaBug46_ZeroReg_0017",
        "AIzaBug46_Normal_0018",
    ]
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 30.0

    client = GeminiClient(cfg, keys)
    low_err = _REGIONAL_RPM_429_WITH_ZERO.lower()
    k0 = keys[0]

    with client._key_lock:
        cds = [client._record_zero_regional_and_cooldown_unlocked(k0, "gemini-4-hydrogen", low_err) for _ in range(6)]
        assert cds[:3] == [65.0, 65.0, 65.0]
        assert cds[3] == 900.0
        assert cds[4] == 3600.0
        assert cds[5] == 7200.0
        # Khi >= 3 model trên cùng key chạm streak >= 4, tự giãn hạ nhiệt cho các model còn lại trên key đó
        for _ in range(4):
            client._record_zero_regional_and_cooldown_unlocked(k0, "gemini-3.8-flash", low_err)
            client._record_zero_regional_and_cooldown_unlocked(k0, "gemini-3.6-flash", low_err)
        now = _time.time()
        assert client._pair_cooldown.get((k0, "gemini-3.5-flash-lite"), 0.0) - now > 3000.0
        assert client._pair_cooldown_reason.get((k0, "gemini-3.5-flash-lite")) == "regional_rpm"
        client._save_quota_state_unlocked()

    assert not client._exhausted
    assert not client._idle_429_strikes

    # Phải bền qua khởi động lại cùng chu kỳ
    reloaded = GeminiClient(cfg, keys)
    assert reloaded._key_zero_regional_streak[(k0, "gemini-4-hydrogen")] == 6

    # Kiểm tra log detection cho get_key_rpd_details (trường hợp log có quota_limit_value='0' nằm sau ký tự thứ 280)
    log_dir = tmp_path / "work" / "S_Z46" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, 4):
        (log_dir / f"20261121-16000{i}-00000{i}_label_1_t1.json").write_text(
            json.dumps({
                "started_at": f"2026-11-21T16:00:0{i}",
                "step": "label",
                "attempt": 1,
                "model": "gemini-4-hydrogen",
                "key_label": "Key #1 (...0017)",
                "action": "cooldown_regional_rpm",
                "rate_limit_kind": "regional_rpm",
                "error": _REGIONAL_RPM_429_WITH_ZERO,
                "in_progress": False,
            }),
            encoding="utf-8",
        )
    det = get_key_rpd_details(cfg, api_keys=keys, live_client=reloaded)
    assert det["zero_quota_suspected_count"] == 1
    assert det["zero_quota_keys"][0]["key_label"] == "Key #1 (...0017)"
    assert det["keys"][0]["zero_quota_suspected"] is True
    assert det["keys"][0]["models"]["gemini-4-hydrogen"]["zero_quota_suspected"] is True


def test_bug_046_clean_payload_diff_qps_cap_and_ui_cli_contract(tmp_path, monkeypatch, capsys):
    """BUG-046:
    1) _differentiate_request_payload KHÔNG được nhúng nhãn khóa (`khóa=Key #...`), `vòng_qps=`
       hay nonce kiểu timestamp ngẫu nhiên vào system/prompt gửi Google.
    2) Với pool lớn (> 8 key), 429 QPS trên model chính chỉ thử tối đa 8 key/vòng trước khi hạ nhiệt
       / chuyển model thay vì quét cạn toàn bộ 58 key trong 1 cơn bão QPS.
    3) Kiểm tra config.yaml, UI (modals.js / sidebar.js) và CLI `tomtat rpd` hiển thị cảnh báo
       key bị khóa/suspended + zero-quota vùng, bỏ qua key invalid_key khi Test hàng loạt.
    """
    import argparse
    import yaml
    from tomtat import cli
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    keys = [f"AIzaBug46_Pool_{i:04d}" for i in range(1, 13)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    client.backoff_max = 10.0
    client.prioritize_primary_model_rpd = True

    long_prompt = (
        "Hãy xử lý hồ sơ.\n"
        + ("Nội dung nền chi tiết. " * 30)
        + "\n## DỮ LIỆU ĐẦU VÀO\n=== VĂN BẢN 1 ===\nNội dung bài báo."
    )
    sys_out, prm_out = client._differentiate_request_payload(
        "abstract",
        "System prompt cố định",
        long_prompt,
        cur_model="gemini-4-hydrogen",
        key_lbl="Key #49 (...1c4g)",
        net_try=2,
        attempt=1,
        global_qps_hits=1,
        qps_pass=1,
        log_dir=tmp_path / "work" / "S87500" / "logs",
    )
    for forbidden in ("khóa=", "Key #49", "1c4g", "vòng_qps=", "qps=1", "hồ_sơ=S87500"):
        assert forbidden not in sys_out
        assert forbidden not in prm_out
    assert sys_out == "System prompt cố định"
    assert prm_out == long_prompt
    client.backoff_max = 0.0

    # Pool 12 key bị 429 QPS trên gemini-4-hydrogen -> dừng quét model chính ở <= 8 key rồi sang 3.8-flash
    class Err429Qps(Exception):
        status_code = 429

    qps_msg = "Error code: 429 - The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded."
    calls: list[str] = []

    def qps_storm_on_hydrogen(model_name, step, system, prompt, schema, client=None):
        calls.append(model_name)
        if model_name == "gemini-4-hydrogen":
            raise Err429Qps(qps_msg)
        return '{"ok": "fallback_capped"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", qps_storm_on_hydrogen)
    res = client.generate_json(step="abstract", system="sys", prompt="p_storm_46", schema={}, attempt=1)
    assert res.model == "gemini-3.8-flash"
    assert calls.count("gemini-4-hydrogen") == 8

    # Kiểm tra config.yaml pacing (BUG-067: mặc định 2 worker + sticky key an toàn Free Tier, trần cứng max_workers=3)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert raw_cfg["gemini"]["global_min_dispatch_interval_s"] >= 1.0
    assert raw_cfg["gemini"]["qps_global_cooldown_s"] >= 15
    assert raw_cfg["gemini"]["max_qps_recovery_rounds"] <= 2

    # Kiểm tra UI & CLI contract
    modals_js = read_frontend_source("modals")
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert 'cell.status !== "invalid_key"' in modals_js or 'c.status !== "invalid_key"' in modals_js
    assert "disabled_keys" in modals_js
    assert "zero_quota_suspected" in modals_js
    assert 'lg.action === "invalid_key"' in modals_js
    assert "disabled_keys_count" in sidebar_js

    client._quarantine_disabled_key(keys[0], "suspended_sa", 401, "ACCOUNT_STATE_INVALID")
    cli.cmd_rpd(argparse.Namespace(unlock=False, model=None, exhausted_only=True), cfg)
    out = capsys.readouterr().out
    assert "Bị khóa/suspended: 1" in out
    assert "đã cách ly qua reset 15:00 VN" in out


def test_bug_048_isolated_model_payload_qps_no_cross_file_freeze_and_anti_spiral(tmp_path, monkeypatch):
    """BUG-048 (1):
    1) _schedule_payload_qps_backoff không đóng băng chéo toàn bộ hồ sơ/model 30-90s trên _global_qps_next_ts,
       cách ly QPS backoff theo cặp (payload_sig, model) để fallback sang 3.8-flash không kế thừa chờ của Hydrogen.
    2) bg_processing_429 và regional_rpm xen kẽ KHÔNG xóa qps_streak về 0, tránh kẹt vô hạn trên Hydrogen qua cap QPS.
    3) Anti-spiral trong while rem_wait_s > 0: nếu luồng đã chờ >= 10s mà QPS gate tiếp tục bị đẩy > 12s
       và còn model dự phòng sẵn sàng -> hủy chờ (fallback_qps_wait) và chuyển model ngay thay vì cộng dồn ~1 phút+.
    4) Ghi log wait_reason chính xác (qps_payload / qps_gateway / dispatch_stagger / cooldown / rpm) và bỏ qua
       _touch_payload_gap_after_failure sau lỗi bg_processing_429 chậm (>= 4s).
    """
    import json
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    vclock = {"t": 1_700_500_000.0}
    sleep_log: list[float] = []
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: (
            sleep_log.append(float(s)),
            vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
        ),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug48Qps_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 1.5
    cfg["gemini"]["qps_global_cooldown_s"] = 15.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 1. QPS backoff cách ly theo (payload, model) và không đẩy _global_qps_next_ts lên 30-90s
    qps_cd = client._schedule_payload_qps_backoff("sig_docA", 4, model="gemini-4-hydrogen")
    assert 15.0 <= qps_cd <= 36.5
    assert client._global_qps_next_ts - vclock["t"] <= 11.0
    assert client._reserve_payload_wait("sig_docA", model="gemini-4-hydrogen") >= 14.0
    assert client._reserve_payload_wait("sig_docA", model="gemini-3.8-flash") <= 10.0

    # 2. Xen kẽ 429 QPS + bg_processing_429 + regional_rpm vẫn giữ qps_streak -> dừng quét Hydrogen ở 8 QPS hits
    client._global_qps_next_ts = 0.0
    client._model_qps_next_ts.clear()
    client._payload_next_ts.clear()
    client._payload_penalty_ts.clear()
    client._payload_model_next_ts.clear()
    client._payload_model_penalty_ts.clear()

    class Err429(Exception):
        status_code = 429

    calls: list[tuple[str, str]] = []

    def mixed_qps_and_bg(model_name, step, system, prompt, schema, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            idx = keys.index(cur_k)
            if idx % 3 == 1:
                vclock["t"] += 11.0  # mô phỏng bg_overload chậm > 4s
                raise Err429("RESOURCE_EXHAUSTED: There was a problem processing your request.")
            if idx % 3 == 2:
                raise Err429(_REGIONAL_RPM_429_WITH_ZERO)
            raise Err429("The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded.")
        return '{"ok": "fallback_38"}', {}, "completed"

    client_ref = client
    touch_calls: list[float] = []
    orig_touch = client._touch_payload_gap_after_failure
    monkeypatch.setattr(
        client,
        "_touch_payload_gap_after_failure",
        lambda sig: (touch_calls.append(vclock["t"]), orig_touch(sig)),
    )
    monkeypatch.setattr(client, "_call_once", mixed_qps_and_bg)
    log_dir = tmp_path / "work" / "S48A" / "logs"
    res = client.generate_json(step="abstract", system="sys", prompt="p_48a", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-3.8-flash"
    # Mỗi lần lặp idx%3==0 dính QPS; trước BUG-048 bg/regional xóa qps_streak về 0 nên phải quét hết 14 key/nhiều vòng!
    assert len([c for c in calls if c[0] == "gemini-4-hydrogen"]) < len(keys)
    # Slow bg_processing_429 (>= 4s) KHÔNG gọi _touch_payload_gap_after_failure
    assert touch_calls == []

    # Kiểm tra log có wait_reason hợp lệ
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    waited_logs = [lg for lg in logs if (lg.get("wait_s") or 0) >= 0.5]
    assert waited_logs
    for wlg in waited_logs:
        assert wlg.get("wait_reason") in ("qps_payload", "qps_gateway", "dispatch_stagger", "cooldown", "rpm")

    # 3. Anti-spiral trong while rem_wait_s > 0: thức dậy sau >=10s thấy gate tiếp tục >12s -> chuyển model ngay
    client2 = GeminiClient(cfg, keys[:4])
    monkeypatch.setattr(client2, "_get_or_create_client", lambda k: object())
    sig_spiral = "manual_sig"
    client2._model_qps_next_ts["gemini-4-hydrogen"] = vclock["t"] + 11.0
    spiral_calls: list[str] = []

    def push_qps_while_sleeping(model_name, step, system, prompt, schema, client=None):
        spiral_calls.append(model_name)
        return '{"ok": "no_spiral"}', {}, "completed"

    orig_sleep = fake_time.sleep
    pushed = [False]

    def sleep_and_push_gate(s):
        orig_sleep(s)
        if not pushed[0] and s >= 10.0:
            pushed[0] = True
            # Mô phỏng luồng khác dính 429 QPS trong lúc ta đang ngủ, đẩy gate của Hydrogen ra xa thêm 25s
            client2._model_qps_next_ts["gemini-4-hydrogen"] = vclock["t"] + 25.0

    fake_time.sleep = sleep_and_push_gate
    monkeypatch.setattr(client2, "_call_once", push_qps_while_sleeping)
    res_sp = client2.generate_json(step="abstract", system="sys", prompt=sig_spiral, schema={}, log_dir=tmp_path / "work" / "S48S" / "logs")
    assert res_sp.model == "gemini-3.8-flash"
    assert spiral_calls == ["gemini-3.8-flash"]
    sp_logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / "work" / "S48S" / "logs").glob("*.json"))]
    assert any(lg.get("action") == "fallback_qps_wait" for lg in sp_logs)


def test_bug_048_zero_regional_startup_hydration_key_prioritization_and_client_lock_speed(tmp_path, monkeypatch):
    """BUG-048 (2):
    1) Sau restart server, _load_exhausted tự khôi phục _key_zero_regional_streak từ log regional_rpm_429 (OK=0)
       và đặt cooldown leo thang nếu lượt cuối còn hiệu lực; _acquire_paced_key_client_with_ts ưu tiên key khỏe
       trước các key nghi quota_limit_value=0 dù con trỏ đứng ngay đầu nhóm key lỗi.
    2) Khởi tạo genai.Client() chậm (0.15s) diễn ra ngoài _key_lock và tự cập nhật scheduled_ts để không
       ăn vào cửa sổ min_interval_s của lượt kế tiếp.
    3) _differentiate_request_payload xử lý đúng cấu trúc prompt thật (~11k tiền tố): xoay ### Mẫu chuẩn,
       nguyên tắc và hoán đổi section reference ở lượt retry mà vẫn giữ log gốc sạch.
    4) FileService.get_file_logs truyền wait_reason ra UI và modals.js render đúng nhãn chờ.
    """
    import json
    import shutil
    import subprocess
    import time as _time
    from datetime import datetime as _dt
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.services import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    keys = ["AIzaBug48_ZeroReg_0001", "AIzaBug48_Healthy_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input" / "S48Z.docx").write_bytes(sample_bytes)

    # Tạo 4 log zero_regional gần đây (OK=0) cho Key #1 trong chu kỳ (15:00 2026-11-21 -> 15:00 2026-11-22), chưa lưu quota_exhausted.json
    logs_dir = tmp_path / "work" / "S48Z" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    now_ep = _time.time()
    for i in range(1, 5):
        ep = now_ep - (120 - i * 10)
        iso = _dt.fromtimestamp(ep).isoformat(timespec="seconds")
        (logs_dir / f"20261121-16000{i}-00000{i}_abstract_1_t{i}.json").write_text(
            json.dumps({
                "started_at": iso,
                "started_epoch": ep,
                "step": "abstract",
                "attempt": 1,
                "model": "gemini-4-hydrogen",
                "key_label": "Key #1 (...0001)",
                "action": "cooldown_regional_rpm",
                "rate_limit_kind": "regional_rpm",
                "status": "error",
                "error": _REGIONAL_RPM_429_WITH_ZERO,
                "in_progress": False,
            }),
            encoding="utf-8",
        )
    # 1 log đang chờ với wait_reason (dùng model 3.8-flash để không chiếm cửa sổ 13s RPM của Key #2 trên Hydrogen)
    (logs_dir / "20261121-160500-000001_abstract_1_t5.json").write_text(
        json.dumps({
            "started_at": _dt.fromtimestamp(now_ep).isoformat(timespec="seconds"),
            "started_epoch": now_ep,
            "step": "abstract",
            "attempt": 1,
            "model": "gemini-3.8-flash",
            "key_label": "Key #2 (...0002)",
            "phase": "waiting_rpm",
            "wait_s": 8.2,
            "wait_reason": "qps_gateway",
            "status": "waiting",
            "in_progress": True,
        }),
        encoding="utf-8",
    )

    # Clear log RPD cache trước khi khởi tạo client mới
    from tomtat.llm import base as _llm_base
    with _llm_base._LOG_RPD_CACHE_LOCK:
        _llm_base._LOG_RPD_CACHE.clear()

    restarted = GeminiClient(cfg, keys)
    assert restarted._key_zero_regional_streak[(keys[0], "gemini-4-hydrogen")] >= 4
    assert restarted._pair_cooldown.get((keys[0], "gemini-4-hydrogen"), 0.0) > _time.time()

    # Kể cả khi cooldown của Key #1 vừa hết & cursor ở 0, vẫn phải chọn Key #2 (khỏe) trước!
    with restarted._key_lock:
        restarted._clear_cooldown_unlocked(keys[0], model="gemini-4-hydrogen")
        restarted._model_cursor["gemini-4-hydrogen"] = 0

    class SlowGenai:
        def Client(self, **kw):
            # Bảo đảm _key_lock KHÔNG bị giữ khi khởi tạo genai.Client()
            assert restarted._key_lock.acquire(blocking=False) is True
            restarted._key_lock.release()
            _time.sleep(0.15)
            return object()

    restarted._genai = SlowGenai()
    k_pick1, _, w_pick1, _ = restarted._acquire_paced_key_client_with_ts("gemini-4-hydrogen")
    assert k_pick1 == keys[1]
    assert w_pick1 == 0.0

    # Sau khi _get_or_create_client mất 0.15s, lượt gọi tiếp trên cùng key khỏe #2 vẫn giữ đủ min_interval_s (~13.0s)
    k_pick2, _, w_pick2, _ = restarted._acquire_paced_key_client_with_ts(
        "gemini-4-hydrogen", skip={keys[0]}
    )
    assert k_pick2 == keys[1]
    assert w_pick2 >= 12.85

    # Kiểm tra _differentiate_request_payload với prompt cấu trúc thật
    real_like_prompt = (
        "# NHIỆM VỤ: BƯỚC 3 - BIÊN SOẠN BẢN TÓM TẮT\n"
        "## THÔNG SỐ VÀ GIỚI HẠN ĐỘ DÀI\nCần <= 70%.\n"
        "## NGUYÊN TẮC CỐT LÕI KHI BIÊN SOẠN\n"
        "- Nguyên tắc số 1 về độ chính xác.\n"
        "- Nguyên tắc số 2 về văn phong.\n"
        "- Nguyên tắc số 3 về số liệu.\n"
        "## BÀI MẪU CHUẨN ĐÃ ĐƯỢC DUYỆT\n"
        "### Mẫu chuẩn #1 (Bài A)\nNội dung mẫu 1.\n"
        "### Mẫu chuẩn #2 (Bài B)\nNội dung mẫu 2.\n"
        "## BẢN TRÍCH CHỌN ĐÃ CHỌN\nTrích chọn quan trọng " + ("dữ liệu ".__mul__(30)) + "\n"
        "## TOÀN BỘ VĂN BẢN GỐC\n=== VĂN BẢN 1 ===\nNội dung gốc."
    )
    s_try1, p_try1 = restarted._differentiate_request_payload(
        "abstract", "sys", real_like_prompt, cur_model="gemini-4-hydrogen",
        key_lbl="Key #2", net_try=1, attempt=1, global_qps_hits=0,
        log_dir=tmp_path / "work" / "S48Z" / "logs",
    )
    s_try2, p_try2 = restarted._differentiate_request_payload(
        "abstract", "sys", real_like_prompt, cur_model="gemini-4-hydrogen",
        key_lbl="Key #2", net_try=2, attempt=1, global_qps_hits=1,
        log_dir=tmp_path / "work" / "S48Z" / "logs",
    )
    assert s_try1 == "sys" and s_try2 == "sys"
    assert p_try1 == real_like_prompt
    assert p_try2 == real_like_prompt

    # FileService trả wait_reason & modals.js format đúng nhãn chờ
    svc = FileService(cfg)
    flogs = svc.get_file_logs("S48Z", is_running=True)["logs"]
    w_item = next(x for x in flogs if x.get("phase") == "waiting_rpm")
    assert w_item["wait_reason"] == "qps_gateway"

    node_exe = shutil.which("node")
    if node_exe:
        modals_uri = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").as_uri()
        js_code = read_frontend_source("modals")
        assert "formatWaitLogLabels" in js_code
        assert "hạ nhiệt 429 QPS" in js_code
        assert "giãn nhịp luồng" in js_code


def test_bug_051_manual_key_lock_blocks_calls_persists_reset_and_bulk_unlock(tmp_path, monkeypatch):
    """BUG-051:
    1) Khóa cả key (mặc định vĩnh viễn qua reset 15:00 VN) ngăn hoàn toàn generate_json gọi key đó trên mọi model.
    2) Khóa cả bộ key -> dừng sạch với LLMError báo khóa thủ công, 0 request gửi đi.
    3) Khóa theo cặp (key, model) mặc định theo chu kỳ hôm nay: chỉ chặn model đó, tự mở khi sang chu kỳ mới;
       cặp đặt permanent=True vẫn giữ qua chu kỳ mới.
    4) Mở khóa 429 hàng loạt (unlock_quota() và unlock_quota_on_disk()) giữ nguyên khóa thủ công; chỉ mở khi
       chỉ định đích danh (toàn key không xuyên qua khóa cả key bởi mở 1 model lẻ) hoặc include_manual=True.
    """
    import pytest
    from tomtat.llm import GeminiClient, LLMError, unlock_quota_on_disk
    from tomtat.llm import base as llm_base
    from tomtat.llm import gemini as gemini_mod

    monkeypatch.setattr(gemini_mod, "_COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    k1 = "AIzaManualLockTestKey0001_AAAA"
    k2 = "AIzaManualLockTestKey0002_BBBB"
    k3 = "AIzaManualLockTestKey0003_CCCC"
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [k1, k2, k3])

    cur_cycle = ["2026-11-22"]
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cur_cycle[0])
    monkeypatch.setattr(gemini_mod, "_get_quota_cycle_date", lambda: cur_cycle[0])

    cfg = {
        "paths": {"work": str(tmp_path / "work")},
        "gemini": {
            "model": "gemini-4-hydrogen",
            "fallback_models": ["gemini-3.8-flash", "gemini-3.5-flash"],
            "min_interval_s": 0.0,
            "min_interval_s_by_model": {},
            "rpm_limits": {},
            "global_min_dispatch_interval_s": 0.0,
            "backoff_base_s": 0.0,
            "backoff_max_s": 0.0,
            "retry_attempts": 1,
        },
    }
    client = GeminiClient(cfg, [k1, k2, k3])
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    called: list[tuple[str, str]] = []

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        used_k = gemini_mod_client_key()
        called.append((used_k, model_name))
        return '{"ok": true}', {}, "completed"

    def gemini_mod_client_key():
        return getattr(client._tls_call_key, "value", "")

    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 1. Khóa thủ công toàn bộ k1 -> không bao giờ gọi k1 trên mọi model
    n_locked = client.lock_quota(k1, note="AI Studio chạm 100% RPD")
    assert n_locked >= 3
    for i in range(6):
        client.generate_json(step="extract", system="s", prompt=f"p{i}", schema={}, attempt=1)
    assert called
    assert all(k != k1 for k, _ in called)

    # Khóa theo cặp (k2, gemini-4-hydrogen) -> k2 không được gọi trên hydrogen, nhưng gọi được trên model khác nếu cần
    client.lock_quota(k2, "gemini-4-hydrogen")
    called.clear()
    for i in range(4):
        client.generate_json(step="extract", system="s", prompt=f"m{i}", schema={}, attempt=1)
    assert all(k == k3 and m == "gemini-4-hydrogen" for k, m in called)

    # Đánh dấu k3 hết 429 thật -> fallback sang 3.8-flash phải bỏ qua k1 (khóa cả key) và được gọi k2 trên 3.8-flash!
    client._mark_exhausted(k3, "gemini-4-hydrogen", reason="429_daily")
    called.clear()
    res = client.generate_json(step="extract", system="s", prompt="fb1", schema={}, attempt=1)
    assert res.model == "gemini-3.8-flash"
    assert all(k != k1 for k, _ in called)

    # 2. Mở khóa hàng loạt 429 (unlock_quota) phải mở k3, KHÔNG được gỡ khóa thủ công của k1 hay (k2, hydrogen)
    unlocked_bulk = client.unlock_quota()
    assert unlocked_bulk >= 1
    assert (k3, "gemini-4-hydrogen") not in client._exhausted
    for m_chk in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash"):
        assert (k1, m_chk) in client._exhausted
    assert (k2, "gemini-4-hydrogen") in client._exhausted

    # Không cho mở xuyên khóa cả key của k1 bằng lệnh mở 1 model đơn lẻ
    client.unlock_quota(key=k1, model="gemini-4-hydrogen")
    assert (k1, "gemini-4-hydrogen") in client._exhausted

    # 3. Giả lập khởi động lại process trong cùng chu kỳ -> toàn bộ khóa thủ công được khôi phục nguyên vẹn
    restarted = GeminiClient(cfg, [k1, k2, k3])
    monkeypatch.setattr(restarted, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(restarted, "_call_once", fake_call_once)
    for m_chk in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash"):
        assert (k1, m_chk) in restarted._exhausted
    assert (k2, "gemini-4-hydrogen") in restarted._exhausted

    # _heal_regional_rpm_exhausted_items không bao giờ tự hồi phục manual_key / manual_pair
    cur_items = [{"key": k, "model": m} for (k, m) in restarted._exhausted]
    healed_items, _, _, _ = llm_base._heal_regional_rpm_exhausted_items(
        tmp_path / "work", cur_cycle[0], cur_items, dict(restarted._exhausted_meta), {}
    )
    assert {(x["key"], x["model"]) for x in healed_items} >= {
        (k1, "gemini-4-hydrogen"),
        (k1, "gemini-3.8-flash"),
        (k2, "gemini-4-hydrogen"),
    }

    # Test thêm 1 cặp (k2, gemini-3.5-flash) với permanent=True -> phải sống sót qua reset 15:00 VN
    restarted.lock_quota(k2, "gemini-3.5-flash", permanent=True, note="Khóa hẳn model 3.5 trên key 2")
    unlock_quota_on_disk(cfg, api_keys=[k1, k2, k3])
    restarted2 = GeminiClient(cfg, [k1, k2, k3])
    monkeypatch.setattr(restarted2, "_get_or_create_client", lambda k: object())
    assert (k1, "gemini-4-hydrogen") in restarted2._exhausted
    assert (k2, "gemini-4-hydrogen") in restarted2._exhausted
    assert (k2, "gemini-3.5-flash") in restarted2._exhausted

    # 4. Sang chu kỳ ngày mới (sau 15:00 VN):
    # - Khóa cả key k1 (mặc định permanent) VẪN GIỮ KHÓA
    # - Khóa theo cặp permanent=True (k2, gemini-3.5-flash) VẪN GIỮ KHÓA
    # - Khóa theo cặp hôm nay (k2, gemini-4-hydrogen) TỰ MỞ
    cur_cycle[0] = "2026-11-23"
    with restarted2._key_lock:
        restarted2._check_and_reset_cycle()
    for m_chk in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash"):
        assert (k1, m_chk) in restarted2._exhausted
    assert (k2, "gemini-4-hydrogen") not in restarted2._exhausted
    assert (k2, "gemini-3.5-flash") in restarted2._exhausted

    # Khóa cả k2 và k3 -> 100% key bị khóa thủ công -> gọi generate_json báo lỗi ngay với 0 API calls
    restarted2.lock_quota(k2)
    restarted2.lock_quota(k3)
    zero_calls: list[str] = []

    def must_not_call(*args, **kwargs):
        zero_calls.append("CALLED")
        return "{}", {}, "completed"

    monkeypatch.setattr(restarted2, "_call_once", must_not_call)
    with pytest.raises(LLMError) as exc_info:
        restarted2.generate_json(step="extract", system="s", prompt="blocked_all", schema={}, attempt=1)
    assert zero_calls == []
    assert "khóa thủ công" in str(exc_info.value).lower()

    # Mở khóa đích danh k2 và mở tất cả manual qua include_manual=True
    assert restarted2.unlock_quota(key=k2) >= 1
    assert (k2, "gemini-4-hydrogen") not in restarted2._exhausted
    assert (k2, "gemini-3.5-flash") not in restarted2._exhausted
    assert (k1, "gemini-4-hydrogen") in restarted2._exhausted
    assert restarted2.unlock_quota(include_manual=True) >= 1
    assert not restarted2._exhausted


def test_bug_051_probe_refusal_external_sync_api_cli_and_ui_contract(
    tmp_path, monkeypatch, capsys
):
    """BUG-051:
    1) probe_key_model trên key/cặp đã khóa thủ công phải từ chối ngay (`outcome == 'manual_locked'`) với 0 request SDK.
    2) Khóa thủ công ghi trên đĩa bởi tiến trình ngoài (CLI / lock_quota_on_disk) được GeminiClient đang chạy
       đồng bộ nóng và chặn gọi ngay, giữ nguyên chỉ số `Key #idx` trong api_keys.txt (gồm comment inline).
    3) Web API (`/api/rpd/lock`, `/api/rpd/unlock`, `/api/rpd/keys`, `/api/rpd`) & CLI (`tomtat rpd --lock`)
       hoạt động đồng nhất và tuyệt đối không lộ API key thô.
    4) Kiểm tra JS/CSS contract & DOM test cho `modals.js` và `sidebar.js`.
    """
    import argparse
    import shutil
    import subprocess
    import textwrap
    from tomtat import cli, config as cfg_mod
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, get_key_rpd_details, get_rpd_status, lock_quota_on_disk
    from tomtat.llm import gemini as gemini_mod
    from tomtat.llm.base import _safe_key_id
    from tomtat.services import batch_service
    from tomtat.web import create_app

    monkeypatch.setattr(gemini_mod, "_COOLDOWN_S", 0.0)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr(gemini_mod, "_get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    k1 = "AIzaTestApiKeyOne_0001_ZZZZ"
    k2 = "AIzaTestApiKeyTwo_0002_YYYY"
    keys_file = tmp_path / "api_keys.txt"
    keys_file.write_text(f"{k1}  # key 1 AI Studio\n{k2}\n", encoding="utf-8-sig")
    parsed_keys = cfg_mod.get_api_keys(root=tmp_path)
    assert parsed_keys == [k1, k2]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [k1, k2])

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(batch_service, "_CACHED_CLIENT", None)

    client = GeminiClient(cfg, [k1, k2])
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: client._clients.get(k) or object())
    sdk_calls: list[tuple[str, str]] = []

    class _FakeInteractions:
        def create(self, **kwargs):
            sdk_calls.append((kwargs.get("model", ""), "probe"))
            return object()

    client._clients[k1] = type("FakeSdkClient", (), {"interactions": _FakeInteractions()})()

    # 1. Khóa ngoài qua lock_quota_on_disk -> live client tự phát hiện & probe từ chối không gọi SDK
    lock_quota_on_disk(cfg, api_keys=[k1, k2], key=k1, note="Chặn từ CLI")
    probe_res = client.probe_key_model(k1, "gemini-4-hydrogen")
    assert probe_res["outcome"] == "manual_locked"
    assert probe_res["unlocked"] is False
    assert sdk_calls == []
    assert k1 not in probe_res["message"]

    # Gọi generate_json trên live client -> tự sync từ đĩa, bỏ qua k1 và chỉ gọi k2
    gen_keys: list[str] = []

    def _capture_call_once(m, st, sy, pr, sc, client=None):
        gen_keys.append(getattr(live_client_ref._tls_call_key, "value", ""))
        return '{"ok": true}', {}, "completed"

    live_client_ref = client
    monkeypatch.setattr(client, "_call_once", _capture_call_once)
    client.generate_json(step="extract", system="s", prompt="ext1", schema={}, attempt=1)
    assert gen_keys == [k2]

    # 2. Kiểm tra Web API /api/rpd/lock, /api/rpd/keys, /api/rpd, /api/rpd/probe, /api/rpd/unlock
    monkeypatch.setattr(batch_service, "_CACHED_CLIENT", client)
    monkeypatch.setattr(batch_service, "_CACHED_KEYS", [k1, k2])
    app = create_app(cfg)
    tc = app.test_client()

    # Mở khóa trước để test toàn bộ luồng từ Web API
    res_un_all = tc.post("/api/rpd/unlock", json={"include_manual": True})
    assert res_un_all.status_code == 200
    assert res_un_all.get_json()["details"]["manual_locked_keys_count"] == 0

    k1_id = _safe_key_id(k1)
    k2_id = _safe_key_id(k2)
    res_lock = tc.post("/api/rpd/lock", json={"key_id": k1_id, "note": "AI Studio đạt RPD"})
    assert res_lock.status_code == 200
    body_lock = res_lock.get_json()
    assert body_lock["ok"] is True
    assert body_lock["scope"] == "key"
    assert body_lock["details"]["manual_locked_keys_count"] == 1
    assert body_lock["details"]["active_key_count"] == 1
    raw_txt = res_lock.get_data(as_text=True)
    assert k1 not in raw_txt and k2 not in raw_txt

    # Khóa cặp (k2, gemini-3.8-flash)
    res_lock_pair = tc.post(
        "/api/rpd/lock",
        json={"key_id": k2_id, "model": "gemini-3.8-flash", "permanent": False},
    )
    assert res_lock_pair.status_code == 200
    det = res_lock_pair.get_json()["details"]
    assert det["manual_locked_keys_count"] == 1
    assert det["manual_locked_pairs_count"] == 1
    # Số thứ tự Key #1 và Key #2 vẫn nguyên vẹn
    assert [r["index"] for r in det["keys"]] == [1, 2]
    row1, row2 = det["keys"]
    assert row1["manual_locked"] is True
    assert row1["models"]["gemini-4-hydrogen"]["status"] == "manual_locked"
    assert row1["models"]["gemini-4-hydrogen"]["manual_lock_scope"] == "key"
    assert row2["manual_locked"] is False
    assert row2["models"]["gemini-3.8-flash"]["status"] == "manual_locked"
    assert row2["models"]["gemini-3.8-flash"]["manual_lock_scope"] == "pair"
    assert row2["models"]["gemini-4-hydrogen"]["status"] == "available"

    # /api/rpd báo manual_locked_keys_count cho sidebar.js
    rpd_bar = tc.get("/api/rpd").get_json()["rpd_status"]
    assert rpd_bar[0]["manual_locked_keys_count"] == 1

    # /api/rpd/probe trên key đang khóa thủ công -> trả manual_locked với 0 request SDK
    res_probe = tc.post("/api/rpd/probe", json={"key_id": k1_id, "model": "gemini-4-hydrogen"})
    assert res_probe.status_code == 200
    assert res_probe.get_json()["outcome"] == "manual_locked"
    assert sdk_calls == []

    # Bulk /api/rpd/unlock {} KHÔNG được gỡ khóa thủ công
    res_bulk = tc.post("/api/rpd/unlock", json={})
    assert res_bulk.status_code == 200
    assert res_bulk.get_json()["details"]["manual_locked_keys_count"] == 1
    assert res_bulk.get_json()["details"]["manual_locked_pairs_count"] == 1

    # 3. Kiểm tra CLI `tomtat rpd` hiển thị, mở khóa & khóa bằng số thứ tự Key #
    cli.cmd_rpd(argparse.Namespace(unlock=False, lock=False, key="", model="", exhausted_only=True), cfg)
    out = capsys.readouterr().out
    assert "KHÓA THỦ CÔNG" in out
    assert "Key #1" in out

    rc_unlock = cli.cmd_rpd(
        argparse.Namespace(unlock=True, lock=False, key="1", model="", exhausted_only=False, include_manual=False),
        cfg,
    )
    assert rc_unlock == 0
    assert get_key_rpd_details(cfg)["manual_locked_keys_count"] == 0

    rc_lock = cli.cmd_rpd(
        argparse.Namespace(
            unlock=False, lock=True, key="#2", model="gemini-4-hydrogen",
            permanent=False, today_only=True, note="Khóa qua CLI", exhausted_only=False,
        ),
        cfg,
    )
    assert rc_lock == 0
    assert get_key_rpd_details(cfg)["manual_locked_pairs_count"] == 2  # k2@3.8 + k2@4-hydrogen

    cli.cmd_rpd(
        argparse.Namespace(unlock=True, lock=False, key="", model="", exhausted_only=False, include_manual=True),
        cfg,
    )
    assert get_rpd_status(cfg)[0]["manual_locked_keys_count"] == 0
    assert get_key_rpd_details(cfg)["manual_locked_pairs_count"] == 0

    # 4. Kiểm tra UI contract & Node DOM render cho modals.js / sidebar.js / app.css
    node_exe = shutil.which("node")
    assert node_exe
    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").resolve().as_uri()
    app_css = read_frontend_source("css")
    modals_js_src = read_frontend_source("modals")
    sidebar_js_src = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")

    assert ".rpd-st-manual_locked" in app_css
    assert "/api/rpd/lock" in modals_js_src
    assert 'c.status !== "invalid_key"' in modals_js_src
    assert 'c.status !== "manual_locked"' in modals_js_src
    assert "btn-rpd-unlock-manual-all" in modals_js_src
    assert "manual_locked_keys_count" in sidebar_js_src

    node_script = textwrap.dedent(f"""
    import assert from "node:assert/strict";

    const makeEl = () => ({{
      innerHTML: "",
      textContent: "",
      title: "",
      value: "",
      dataset: {{}},
      scrollTop: 0,
      selectionStart: 0,
      children: [],
      classList: {{
        add() {{}},
        remove() {{}},
        toggle() {{}},
        contains() {{ return false; }},
      }},
      setAttribute() {{}},
      appendChild(ch) {{ this.children.push(ch); }},
      addEventListener() {{}},
      querySelector() {{ return null; }},
      querySelectorAll() {{ return []; }},
      setSelectionRange() {{}},
      focus() {{}},
    }});
    const els = new Map([
      ["rpd-models-list", makeEl()],
      ["preview-modal", makeEl()],
      ["preview-modal-title", makeEl()],
      ["preview-modal-body", makeEl()],
    ]);
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelector: () => makeEl(),
      querySelectorAll: () => [],
    }};
    globalThis.window = {{ confirm: () => true }};
    globalThis.fetch = async (url) => ({{
      ok: true,
      headers: {{ get: () => "application/json" }},
      json: async () => ({{
        cycle_date: "2026-11-22",
        next_reset_local: "15:00 giờ VN",
        key_count: 2,
        active_key_count: 1,
        disabled_keys: [],
        manual_locked_keys: [{{ index: 1, key_id: "k_1_AAAA", key_label: "Key #1 (...AAAA)" }}],
        manual_locked_pairs: [],
        zero_quota_keys: [],
        rpd_status: [{{ model: "gemini-4-hydrogen", used: 5, ok_used: 5, transient_used: 0, limit: 40, rpd_per_key: 20, key_count: 2, exhausted_keys: 1, manual_locked_keys_count: 1, available_keys: 1 }}],
        models: [{{ model: "gemini-4-hydrogen", used: 5, ok_used: 5, transient_used: 0, limit: 40, rpd_per_key: 20, available_keys: 1, qps_429_used: 0, regional_rpm_429_used: 0, bg_429_used: 0 }}],
        keys: [
          {{
            index: 1, key_id: "k_1_AAAA", key_tail: "AAAA", key_label: "Key #1 (...AAAA)",
            disabled: false, manual_locked: true, manual_lock_permanent: true,
            total_ok_used: 0, total_used: 0, total_qps_429: 0, total_regional_rpm_429: 0, total_bg_429: 0,
            models: {{
              "gemini-4-hydrogen": {{ status: "manual_locked", status_vi: "Khóa tay (cả key)", exhausted: true, manual_locked: true, manual_lock_scope: "key", rpd_limit: 20, used: 0, ok_used: 0, transient_used: 0, strikes_429: 0, qps_429_count: 0, regional_rpm_429_count: 0, bg_429_count: 0 }},
            }},
          }},
          {{
            index: 2, key_id: "k_2_BBBB", key_tail: "BBBB", key_label: "Key #2 (...BBBB)",
            disabled: false, manual_locked: false, manual_lock_permanent: false,
            total_ok_used: 5, total_used: 5, total_qps_429: 0, total_regional_rpm_429: 0, total_bg_429: 0,
            models: {{
              "gemini-4-hydrogen": {{ status: "available", status_vi: "Còn RPD", exhausted: false, manual_locked: false, manual_lock_scope: "", rpd_limit: 20, used: 5, ok_used: 5, transient_used: 0, strikes_429: 0, qps_429_count: 0, regional_rpm_429_count: 0, bg_429_count: 0 }},
            }},
          }},
        ],
      }}),
    }});

    const {{ renderRpdStatus }} = await import("{modules_dir}/sidebar.js");
    const {{ openRpdModal }} = await import("{modules_dir}/modals.js");

    renderRpdStatus([{{ model: "gemini-4-hydrogen", used: 5, ok_used: 5, transient_used: 0, limit: 40, rpd_per_key: 20, key_count: 2, exhausted_keys: 1, manual_locked_keys_count: 1, available_keys: 1 }}]);
    assert.ok(els.get("rpd-models-list").children[0].title.includes("Khóa thủ công: 1"));

    await openRpdModal("gemini-4-hydrogen");
    const modalHtml = els.get("preview-modal-body").innerHTML;
    assert.ok(modalHtml.includes("btn-rpd-unlock-manual-all"));
    assert.ok(modalHtml.includes('data-unlock-key-all="k_1_AAAA"'));
    assert.ok(modalHtml.includes('data-lock-key="k_2_BBBB"'));
    assert.ok(!modalHtml.includes("btn-rpd-probe-exh")); // Khóa thủ công không nằm trong danh sách bulk Test
    assert.ok(!modalHtml.includes("btn-rpd-unlock-bulk")); // Khóa thủ công không nằm trong danh sách bulk Mở 429
    """)
    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", node_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert res.returncode == 0, f"Node test failed:\n{res.stderr}\n{res.stdout}"


def test_bug_052_clean_traffic_no_prompt_mutation_zero_quota_quarantine_and_caps(tmp_path, monkeypatch):
    """BUG-052:
    1) config.yaml mặc định lưu lượng sạch Free Tier (workers=3, max_workers=3,
       payload_differentiation=false, stop_at_local_ok_rpd=true, max_errors_per_call=20,
       prioritize_primary_model_rpd=false, background_execution='never', background_models=[],
       max_rounds_per_model=2, global_min_dispatch_interval_s>=3.0) và api_keys.txt sạch.
    2) _differentiate_request_payload không bao giờ chèn thẻ giả, xoay ví dụ hay đảo section.
    3) 429 regional RPM kèm 'quota_limit_value': '0' khóa ngay toàn bộ model của key
       với reason='429_zero_quota' (cả generate_json & probe_key_model), bền qua reload,
       và đồng bộ qua FileService + modals.js + get_key_rpd_details.
    4) stop_at_local_ok_rpd dừng gọi (key, model) ngay khi đạt đủ RPD OK (reason='local_ok_rpd'),
       bền qua reload, không bị lỗi 503 kích hoạt nhầm.
    5) max_errors_per_call chặn bão request lỗi liên tiếp trong một lần gọi bước.
    """
    import json
    from types import SimpleNamespace
    import pytest
    import yaml
    from tomtat.config import get_api_keys, load_config
    from tomtat.llm import GeminiClient, LLMError, get_key_rpd_details
    from tomtat.services import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    # 1. Hợp đồng config.yaml & api_keys.txt (cập nhật theo BUG-065/BUG-067/BUG-076: Free Tier an toàn + SSE Streaming tiền cảnh store=False cho mọi model)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert g_raw["payload_differentiation"] is False
    assert g_raw["stop_at_local_ok_rpd"] is True
    assert g_raw["max_errors_per_call"] == 6
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False
    assert g_raw["prioritize_primary_model_rpd"] is False
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["use_streaming"] is True
    assert g_raw["stream_idle_timeout_s"] == 300
    assert g_raw["background_execution"] == "never"
    assert g_raw["background_models"] == []
    assert g_raw["max_rounds_per_model"] == 2
    assert float(g_raw["global_min_dispatch_interval_s"]) >= 3.0
    assert g_raw["thinking_level"] == {
        "label": "low",
        "extract": "medium",
        "label_extract": "medium",
        "abstract": "medium",
        "judge": "low",
    }

    real_keys_file = PROJECT_ROOT / "api_keys.txt"
    if real_keys_file.exists():
        real_keys = get_api_keys(PROJECT_ROOT)
        assert len(real_keys) >= 1
        assert len(real_keys) == len(set(real_keys))

    keys = ["AIzaBug50_Zero_0001", "AIzaBug50_Good_0002", "AIzaBug50_Extra_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["min_interval_s_by_model"] = {}
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 1.0
    cfg["gemini"]["rpd_soft_cap_margin"] = {}
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0
    cfg["gemini"]["persistent_zero_quota_cycles"] = 0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 2. Không đột biến prompt hay xoay section dù prompt >= 600 ký tự & đang retry QPS
    long_p = (
        "# BƯỚC 3\n"
        "## KINH NGHIỆM RÚT RA TỪ CÁC BÀI NGƯỜI DUYỆT ĐÃ CHỐT TRƯỚC ĐÂY\n"
        "- Bài A: Mẫu 1\n- Bài B: Mẫu 2\n"
        "## BÀI MẪU CHUẨN\n### Mẫu chuẩn 1\nVăn mẫu\n"
        "## BẢN TRÍCH CHỌN\n" + ("Câu trích dài. " * 40)
    )
    sys_clean, prm_clean = client._differentiate_request_payload(
        "abstract",
        "System ổn định",
        long_p,
        cur_model="gemini-4-hydrogen",
        key_lbl="Key #1",
        net_try=3,
        attempt=2,
        global_qps_hits=2,
        qps_pass=1,
        log_dir=tmp_path / "work" / "S50" / "logs",
    )
    assert sys_clean == "System ổn định"
    assert prm_clean == long_p

    # 3. 429 regional RPM kèm quota_limit_value='0' khóa ngay toàn bộ model với reason='429_zero_quota'
    class Err429(Exception):
        status_code = 429

    tried_zero: list[str] = []

    def call_zero_reg_then_ok(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(client_ref, "_tls_call_key").value
        tried_zero.append(cur_k)
        if cur_k == keys[0]:
            raise Err429(_REGIONAL_RPM_429_WITH_ZERO)
        return '{"ok": "key2_clean"}', {}, "completed"

    client_ref = client
    monkeypatch.setattr(client, "_call_once", call_zero_reg_then_ok)
    log_dir_50 = tmp_path / "work" / "S50_ZERO" / "logs"
    res_z = client.generate_json(step="label", system="sys", prompt="p50_zero", schema={}, log_dir=log_dir_50, attempt=1)
    assert res_z.data == {"ok": "key2_clean"}
    assert tried_zero == [keys[0], keys[1]]
    for m_all in client._all_configured_models():
        assert (keys[0], m_all) in client._exhausted
        assert client._exhausted_meta[(keys[0], m_all)]["reason"] == "429_zero_quota"

    raw_logs_z = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_50.glob("*.json"))]
    assert raw_logs_z[0]["action"] == "mark_exhausted_rpd"
    assert raw_logs_z[0]["rate_limit_kind"] == "zero_quota_regional"

    svc = FileService(cfg)
    svc_logs = svc.get_file_logs("S50_ZERO")["logs"]
    zero_log = next(lg for lg in svc_logs if lg["action"] == "mark_exhausted_rpd")
    assert zero_log["rate_limit_kind"] == "zero_quota_regional"

    modals_js = read_frontend_source("modals")
    assert "zero_quota_regional" in modals_js

    # Reload từ đĩa không tự mở khóa 429_zero_quota
    reloaded = GeminiClient(cfg, keys)
    for m_all in reloaded._all_configured_models():
        assert (keys[0], m_all) in reloaded._exhausted
        assert reloaded._exhausted_meta[(keys[0], m_all)]["reason"] == "429_zero_quota"

    det = get_key_rpd_details(cfg, api_keys=keys, live_client=reloaded)
    assert det["keys"][0]["zero_quota_suspected"] is True
    assert det["keys"][0]["models"]["gemini-4-hydrogen"]["status"] == "exhausted"
    assert det["keys"][0]["models"]["gemini-4-hydrogen"]["status_vi"] == "Quota vùng = 0 (Warned)"

    # probe_key_model gặp quota_limit_value='0' cũng tự khóa toàn bộ model
    class ProbeZeroClient:
        def create(self, **kw):
            raise Err429(_REGIONAL_RPM_429_WITH_ZERO)

    reloaded.unlock_quota()
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: SimpleNamespace(interactions=ProbeZeroClient()))
    pr = reloaded.probe_key_model(keys[0], "gemini-4-hydrogen")
    assert pr["outcome"] == "exhausted_rpd"
    assert pr["unlocked"] is False
    for m_all in reloaded._all_configured_models():
        assert (keys[0], m_all) in reloaded._exhausted
        assert reloaded._exhausted_meta[(keys[0], m_all)]["reason"] == "429_zero_quota"

    # 4. stop_at_local_ok_rpd: đủ 2 lần OK trên keys[0] -> khóa local_ok_rpd, bền qua reload, lỗi 503 không kích hoạt
    cfg_rpd = load_config()
    cfg_rpd["paths"] = {"work": str(tmp_path / "work_local_rpd")}
    cfg_rpd["gemini"]["models_chain"] = ["gemini-4-hydrogen"]
    cfg_rpd["gemini"]["model"] = "gemini-4-hydrogen"
    cfg_rpd["gemini"]["fallback_models"] = []
    cfg_rpd["gemini"]["min_interval_s"] = 0.0
    cfg_rpd["gemini"]["min_interval_s_by_model"] = {}
    cfg_rpd["gemini"]["rpm_limits"] = {}
    cfg_rpd["gemini"]["rpd_limits"] = {"gemini-4-hydrogen": 2}
    cfg_rpd["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_rpd["gemini"]["backoff_base_s"] = 0.0
    cfg_rpd["gemini"]["backoff_max_s"] = 0.0
    cfg_rpd["gemini"]["stop_at_local_ok_rpd"] = True
    cfg_rpd["gemini"]["rpd_soft_cap_margin"] = {}
    cfg_rpd["gemini"]["key_selection_strategy"] = "round_robin"
    cfg_rpd["gemini"]["hop_key_on_transient"] = True

    keys_2 = ["AIzaBug50_OkCap_A", "AIzaBug50_OkCap_B"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_2)
    c_rpd = GeminiClient(cfg_rpd, keys_2)
    monkeypatch.setattr(c_rpd, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls_ok_cap: list[str] = []

    def fail_then_ok(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_rpd, "_tls_call_key").value
        calls_ok_cap.append(cur_k)
        # Gọi 503 trên A ở lượt 1 để chứng minh lỗi transient không tính vào local_ok_rpd
        if len(calls_ok_cap) == 1:
            raise Err503("503 overloaded")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c_rpd, "_call_once", fail_then_ok)
    c_rpd._increment_rpd("gemini-4-hydrogen", keys_2[0], category="transient", count=5)
    assert (keys_2[0], "gemini-4-hydrogen") not in c_rpd._exhausted

    # Đưa cursor về keys_2[0] và gọi 2 lượt OK thành công trên keys_2[0]
    c_rpd._model_cursor["gemini-4-hydrogen"] = 1
    c_rpd.generate_json(step="label", system="s", prompt="p1", schema={})
    c_rpd._model_cursor["gemini-4-hydrogen"] = 0
    c_rpd.generate_json(step="label", system="s", prompt="p2", schema={})
    assert (keys_2[0], "gemini-4-hydrogen") in c_rpd._exhausted
    assert c_rpd._exhausted_meta[(keys_2[0], "gemini-4-hydrogen")]["reason"] == "local_ok_rpd"

    # Reload vẫn giữ khóa local_ok_rpd; lượt OK kế tiếp đi thẳng sang keys_2[1] (không bắn lên keys_2[0])
    c_rpd_re = GeminiClient(cfg_rpd, keys_2)
    assert (keys_2[0], "gemini-4-hydrogen") in c_rpd_re._exhausted
    assert c_rpd_re._exhausted_meta[(keys_2[0], "gemini-4-hydrogen")]["reason"] == "local_ok_rpd"
    next_calls: list[str] = []
    monkeypatch.setattr(c_rpd_re, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(
        c_rpd_re,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (
            next_calls.append(getattr(c_rpd_re, "_tls_call_key").value),
            '{"ok": "used_key_b"}',
            {},
            "completed",
        )[1:],
    )
    c_rpd_re._model_cursor["gemini-4-hydrogen"] = 0
    res_b = c_rpd_re.generate_json(step="label", system="s", prompt="p3", schema={})
    assert res_b.data == {"ok": "used_key_b"}
    assert next_calls == [keys_2[1]]

    # 5. max_errors_per_call chặn bão request lỗi ở đúng ngưỡng cấu hình
    keys_storm = [f"AIzaBug50_Storm_{i}" for i in range(6)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_storm)
    cfg_cap = load_config()
    cfg_cap["paths"] = {"work": str(tmp_path / "work_storm_cap")}
    cfg_cap["gemini"]["models_chain"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg_cap["gemini"]["model"] = "gemini-4-hydrogen"
    cfg_cap["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg_cap["gemini"]["min_interval_s"] = 0.0
    cfg_cap["gemini"]["min_interval_s_by_model"] = {}
    cfg_cap["gemini"]["rpm_limits"] = {}
    cfg_cap["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_cap["gemini"]["backoff_base_s"] = 0.0
    cfg_cap["gemini"]["backoff_max_s"] = 0.0
    cfg_cap["gemini"]["max_transient_per_model"] = 10
    cfg_cap["gemini"]["max_errors_per_call"] = 4

    c_cap = GeminiClient(cfg_cap, keys_storm)
    monkeypatch.setattr(c_cap, "_get_or_create_client", lambda k: object())
    storm_count = {"n": 0}

    def always_503(*a, **kw):
        storm_count["n"] += 1
        raise Err503("503 Service Unavailable")

    monkeypatch.setattr(c_cap, "_call_once", always_503)
    with pytest.raises(LLMError) as exc_cap:
        c_cap.generate_json(step="label", system="s", prompt="p_storm", schema={})
    assert storm_count["n"] == 4
    assert "max_errors_per_call" in str(exc_cap.value)


def test_bug_059_inline_system_instruction_and_doc_first_prompts(tmp_path, monkeypatch):
    """BUG-059 (1):
    1) config.yaml bật mặc định inline_system_instruction=true, parallel_label_extract=true,
       model_outage_threshold=3, model_outage_cooldown_s=90, slow_step_threshold_s={label:50, extract:75},
       slow_step_cooldown_s=300; Config.reload() giữ/nạp lại parallel_label_extract.
    2) _call_once và _call_background khi inline_system_instruction=true KHÔNG truyền system_instruction
       tĩnh lên Interactions API mà gộp sạch vào cuối input (sau văn bản gốc), đồng thời giữ nguyên
       log JSON (record["system"], record["prompt"]) và _differentiate_request_payload sạch 100%;
       hỗ trợ tắt inline_system_instruction=false nếu cần.
    3) Cả 4 prompt (label.md, extract.md, abstract.md cả thường & compress_only, judge.md) đặt nội dung
       văn bản riêng của từng file LÊN ĐẦU (document-first) để 2 file khác nhau có LCP rất nhỏ (< 250 ký tự).
    """
    import json
    from types import SimpleNamespace
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.prompts import PromptRenderer

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["inline_system_instruction"] is True
    # BUG-070: siết mạch ngắt 503 xuống threshold=1 và cooldown=180s (3p->6p->12p->15p) để tiết kiệm RPD khi Google tính 503 vào RPD
    assert int(g_raw["model_outage_threshold"]) == 1
    assert float(g_raw["model_outage_cooldown_s"]) == 180.0
    assert float(g_raw["model_outage_max_cooldown_s"]) == 900.0
    assert int(g_raw["max_503_retries_per_model"]) == 1
    assert g_raw["slow_step_threshold_s"] == {"label": 50, "extract": 100}
    assert float(g_raw["slow_step_cooldown_s"]) == 300.0
    assert raw_cfg["combine_label_extract"] is True
    assert raw_cfg["parallel_label_extract"] is False

    # Config.reload() nạp lại parallel_label_extract & combine_label_extract
    cfg_rl = load_config()
    cfg_rl["parallel_label_extract"] = True
    cfg_rl.reload()
    assert cfg_rl["parallel_label_extract"] is False
    assert cfg_rl["combine_label_extract"] is True

    # Wire-level _call_once & _call_background với inline_system_instruction=True vs False
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0

    keys = ["AIzaBug59WireKey_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    client = GeminiClient(cfg, keys)

    wire_calls: list[dict] = []

    class FakeSyncInteractions:
        def create(self, **kw):
            wire_calls.append(dict(kw))
            return SimpleNamespace(output_text='{"ok": true}', usage=None, status="completed")

    fake_sync_sdk = SimpleNamespace(interactions=FakeSyncInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sync_sdk)

    raw_sys = "Nguyên tắc hệ thống chuẩn của dự án."
    raw_prm = "## DỮ LIỆU ĐẦU VÀO\nNội dung riêng của hồ sơ S99901.\n\n# NHIỆM VỤ: BƯỚC 1"
    log_dir = tmp_path / "work" / "S99901" / "logs"
    res = client.generate_json(
        step="label", system=raw_sys, prompt=raw_prm, schema={"type": "object"}, log_dir=log_dir, attempt=1
    )
    assert res.data == {"ok": True}
    assert len(wire_calls) == 1
    assert "system_instruction" not in wire_calls[0]
    sent_inp = wire_calls[0]["input"]
    assert sent_inp.startswith("## DỮ LIỆU ĐẦU VÀO\nNội dung riêng của hồ sơ S99901.")
    assert sent_inp.endswith(f"## NGUYÊN TẮC NGHIỆP VỤ CHUNG\n{raw_sys}")
    # Log JSON vẫn giữ nguyên system/prompt sạch
    saved_log = json.loads(sorted(log_dir.glob("*.json"))[0].read_text(encoding="utf-8"))
    assert saved_log["system"] == raw_sys
    assert saved_log["prompt"] == raw_prm

    # Edge cases của _compose_wire_inputs: system rỗng, prompt rỗng, và inline_system_instruction=False
    assert client._compose_wire_inputs("", "doc only") == ("doc only", None)
    assert client._compose_wire_inputs(raw_sys, "") == (raw_sys, None)

    # Kiểm tra _call_background cũng bỏ system_instruction khi inline_system_instruction=True
    bg_calls: list[dict] = []

    class FakeBgInteractions:
        def create(self, **kw):
            bg_calls.append(dict(kw))
            return SimpleNamespace(id="bg-59", status="completed", output_text='{"ok": "bg"}', usage=None)

        def get(self, *, id, timeout=None):
            return SimpleNamespace(id=id, status="completed", output_text='{"ok": "bg"}', usage=None)

        def delete(self, *, id, timeout=None):
            pass

    client._call_background(
        SimpleNamespace(interactions=FakeBgInteractions()),
        "gemini-4-hydrogen",
        "abstract",
        raw_sys,
        raw_prm,
        {"type": "object"},
        600.0,
        None,
    )
    assert len(bg_calls) == 1
    assert "system_instruction" not in bg_calls[0]
    assert bg_calls[0]["input"].endswith(f"## NGUYÊN TẮC NGHIỆP VỤ CHUNG\n{raw_sys}")

    # Tắt inline_system_instruction -> khôi phục legacy system_instruction
    cfg["gemini"]["inline_system_instruction"] = False
    client.sync_config(cfg)
    wire_calls.clear()
    client._call_once("gemini-4-hydrogen", "label", raw_sys, raw_prm, {}, client=fake_sync_sdk)
    assert wire_calls[0]["system_instruction"] == raw_sys
    assert wire_calls[0]["input"] == raw_prm

    # Kiểm tra cả 4 prompt template đều đặt văn bản gốc lên trước hướng dẫn và có LCP < 250 giữa 2 bài khác nhau
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")

    def _lcp_len(a: str, b: str) -> int:
        n = 0
        for ca, cb in zip(a, b):
            if ca == cb:
                n += 1
            else:
                break
        return n

    doc_a = "Hồ sơ A: Nông nghiệp công nghệ cao tại Đồng bằng sông Cửu Long tăng trưởng 12,4% năm 2026."
    doc_b = "Hồ sơ B: Tuyến đường sắt đô thị số 3 tại Hà Nội hoàn tất chạy thử kỹ thuật đoạn ngầm."
    docs_mock = [{"n": 1, "words": 200}]

    # 1. label.md
    lb_a = renderer.render("label.md", docs=docs_mock, source_text=doc_a, learned_label_memory="Ghi nhớ mẫu")
    lb_b = renderer.render("label.md", docs=docs_mock, source_text=doc_b, learned_label_memory="Ghi nhớ mẫu")
    assert lb_a.index(doc_a) < lb_a.index("# NHIỆM VỤ: BƯỚC 1")
    assert _lcp_len(lb_a, lb_b) < 250

    # 2. extract.md
    budget = {
        "total_words": 200, "extract_min": 20, "extract_max": 100,
        "extract_target_low": 40, "extract_target_high": 90, "extract_target_mid": 66,
        "target_low_pct": 20, "target_high_pct": 45, "target_mid_pct": 33,
    }
    ex_a = renderer.render("extract.md", docs=docs_mock, budget=budget, query="", ai_extract="", units_listing=f"[1] {doc_a}", retry_message="")
    ex_b = renderer.render("extract.md", docs=docs_mock, budget=budget, query="", ai_extract="", units_listing=f"[1] {doc_b}", retry_message="")
    assert ex_a.index(doc_a) < ex_a.index("# NHIỆM VỤ: BƯỚC 2")
    assert _lcp_len(ex_a, ex_b) < 250

    # 3. abstract.md (thường + compress_only)
    targets = {"short_low": 40, "short_high": 50, "short_max": 58, "direction": "shorter"}
    ab_a = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_a, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn phong cách", retry_errors=[],
        previous_abstract="", compress_only=False, compress_info=None, learned_style_memory="",
        query="", ai_abstract="", source_text=doc_a, merged_source=f"【{doc_a}】",
    )
    ab_b = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_b, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn phong cách", retry_errors=[],
        previous_abstract="", compress_only=False, compress_info=None, learned_style_memory="",
        query="", ai_abstract="", source_text=doc_b, merged_source=f"【{doc_b}】",
    )
    assert ab_a.index(doc_a) < ab_a.index("# NHIỆM VỤ: BƯỚC 3")
    assert _lcp_len(ab_a, ab_b) < 250

    cinfo = {"prev_words": 70, "prev_pct": "87.5", "excess_words": 12, "goal_low": 35, "goal_high": 45, "cut_pct": 40, "line_count": 3, "avg_words_per_line": 23}
    ab_ca = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_a, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn", retry_errors=[],
        previous_abstract=doc_a, compress_only=True, compress_info=cinfo, learned_style_memory="",
        query="", ai_abstract="", source_text="NGUON_KHONG_DUOC_GUI", merged_source="MERGED_KHONG_DUOC_GUI",
    )
    ab_cb = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_b, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn", retry_errors=[],
        previous_abstract=doc_b, compress_only=True, compress_info=cinfo, learned_style_memory="",
        query="", ai_abstract="", source_text="NGUON_KHONG_DUOC_GUI", merged_source="MERGED_KHONG_DUOC_GUI",
    )
    assert ab_ca.index(doc_a) < ab_ca.index("CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP")
    assert "MERGED_KHONG_DUOC_GUI" not in ab_ca and "NGUON_KHONG_DUOC_GUI" not in ab_ca
    assert _lcp_len(ab_ca, ab_cb) < 250

    # 4. judge.md
    jg_a = renderer.render(
        "judge.md", style="khoa học", style_guide="Hướng dẫn", docs=docs_mock, query="",
        extract=doc_a, abstract=f"Tóm tắt A: {doc_a}", abstract_words=20,
        source_text=doc_a, merged_source=f"【{doc_a}】",
    )
    jg_b = renderer.render(
        "judge.md", style="khoa học", style_guide="Hướng dẫn", docs=docs_mock, query="",
        extract=doc_b, abstract=f"Tóm tắt B: {doc_b}", abstract_words=20,
        source_text=doc_b, merged_source=f"【{doc_b}】",
    )
    assert jg_a.index(doc_a) < jg_a.index("# NHIỆM VỤ: BƯỚC 5")
    assert _lcp_len(jg_a, jg_b) < 250


def test_bug_059_per_model_qps_backoff_escalating_503_outage_and_slow_step_routing(tmp_path, monkeypatch):
    """BUG-059 (2):
    1) Khi trượt từ model 1 (3 lỗi QPS) sang model 2, _schedule_payload_qps_backoff nhận bước theo model
       (qps_streak + qps_pass = 1, 2, 3) thay vì global_qps_hits cộng dồn (4, 5, 6 -> 33s liên tục).
    2) Mạch ngắt bão 503 leo thang cooldown 90s -> 180s -> 300s (cần 3 lỗi 503 liên tiếp) khi model vẫn
       nghẽn qua nhiều chu kỳ, và tự reset về 90s sau khi có 200 OK; đồng thời fallback 503 giữ khoảng
       cách payload >= 1.5s ngay cả sau lượt 503 chạy lâu (>= 4s).
    3) slow_step_threshold_s / slow_step_cooldown_s: khi model chính chậm >= 50s ở bước nhẹ (label),
       tự đẩy model đó xuống sau model dự phòng nhanh hơn RIÊNG cho bước label trong 300s, nhưng giữ
       nguyên model chính cho bước abstract (và tôn trọng prioritize_primary_model_rpd=True).
    """
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    vclock = {"t": 1_700_800_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Key_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 20.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test cơ chế QPS/503 outage/slow_step khi tắt ưu tiên cạn RPD model chính
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 1. Per-model QPS backoff không cộng dồn global_qps_hits sang model fallback
    recorded_qps_hits: list[tuple[str | None, int]] = []
    orig_sched = client._schedule_payload_qps_backoff

    def spy_sched(sig, hits, *, model=None):
        recorded_qps_hits.append((model, hits))
        return orig_sched(sig, hits, model=model)

    monkeypatch.setattr(client, "_schedule_payload_qps_backoff", spy_sched)

    class Err429(Exception):
        status_code = 429

    qps_err_msg = (
        "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or "
        "near-identical request payloads has been exceeded.', 'code': 'too_many_requests'}}"
    )
    m2_seen = {"n": 0}

    def qps_on_h_and_once_on_38(model_name, step, system, prompt, schema, client=None):
        if model_name == "gemini-4-hydrogen":
            raise Err429(qps_err_msg)
        if model_name == "gemini-3.8-flash" and m2_seen["n"] == 0:
            m2_seen["n"] += 1
            raise Err429(qps_err_msg)
        return '{"ok": "after_qps"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", qps_on_h_and_once_on_38)
    res_q = client.generate_json(step="abstract", system="s", prompt="p_qps_59", schema={})
    assert res_q.model == "gemini-3.8-flash"
    # Hydrogen: 1, 2, 3 -> chuyển 3.8-flash bắt đầu lại từ 1 (KHÔNG phải 4!)
    assert recorded_qps_hits == [
        ("gemini-4-hydrogen", 1),
        ("gemini-4-hydrogen", 2),
        ("gemini-4-hydrogen", 3),
        ("gemini-3.8-flash", 1),
    ]

    # 2. Leo thang cooldown bão 503: 90s -> 180s -> 300s (reset sau 200 OK) + gap >= 1.5s sau slow 503
    client2 = GeminiClient(cfg, keys)
    monkeypatch.setattr(client2, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    h_mode = {"state": "503"}

    def slow_503_on_h(model_name, step, system, prompt, schema, client=None):
        if model_name == "gemini-4-hydrogen" and h_mode["state"] == "503":
            vclock["t"] += 5.0  # mô phỏng 503 chậm >= 4s
            raise Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client2, "_call_once", slow_503_on_h)

    # Chu kỳ bão 1 -> cooldown 90s
    r1 = client2.generate_json(step="abstract", system="s", prompt="p_503_1", schema={})
    assert r1.model == "gemini-3.8-flash"
    cd1 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 85.0 <= cd1 <= 91.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 1

    # Hết 90s, vẫn bão -> leo thang 180s
    vclock["t"] += 95.0
    r2 = client2.generate_json(step="abstract", system="s", prompt="p_503_2", schema={})
    assert r2.model == "gemini-3.8-flash"
    cd2 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= cd2 <= 181.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 2

    # Hết 180s, vẫn bão -> leo thang chạm trần 300s (không vượt 300s)
    vclock["t"] += 185.0
    r3 = client2.generate_json(step="abstract", system="s", prompt="p_503_3", schema={})
    assert r3.model == "gemini-3.8-flash"
    cd3 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 295.0 <= cd3 <= 301.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 3

    # Hết 300s, Hydrogen khỏe lại (200 OK) -> reset strikes về 0
    vclock["t"] += 305.0
    h_mode["state"] = "ok"
    r4 = client2.generate_json(step="abstract", system="s", prompt="p_503_4", schema={})
    assert r4.model == "gemini-4-hydrogen"
    assert client2._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0

    # 3. Step-scoped slow_step_threshold_s: Hydrogen chậm 65s ở bước label -> đẩy sau cho bước label, giữ nguyên cho abstract
    seen_models: list[tuple[str, str]] = []

    def slow_label_on_h(model_name, step, system, prompt, schema, client=None):
        seen_models.append((step, model_name))
        if model_name == "gemini-4-hydrogen" and step == "label":
            vclock["t"] += 65.0  # >= 50s ngưỡng slow_step_threshold_s["label"]
        else:
            vclock["t"] += 2.0
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client2, "_call_once", slow_label_on_h)
    r_lb1 = client2.generate_json(step="label", system="s", prompt="p_slow_1", schema={})
    assert r_lb1.model == "gemini-4-hydrogen"
    # Lượt label kế tiếp phải đi thẳng model nhanh hơn (gemini-3.8-flash), KHÔNG chờ Hydrogen
    assert client2._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    # Nhưng bước abstract vẫn ưu tiên gemini-4-hydrogen đầu tiên!
    assert client2._ordered_models_for_call("abstract")[0] == "gemini-4-hydrogen"
    r_lb2 = client2.generate_json(step="label", system="s", prompt="p_slow_2", schema={})
    assert r_lb2.model == "gemini-3.8-flash"
    r_ab = client2.generate_json(step="abstract", system="s", prompt="p_slow_ab", schema={})
    assert r_ab.model == "gemini-4-hydrogen"

    # Hết 300s cooldown -> Hydrogen quay lại đầu chuỗi cho label; nếu phản hồi nhanh (10s < 50s) thì không bị đẩy nữa
    vclock["t"] += 305.0
    assert client2._ordered_models_for_call("label")[0] == "gemini-4-hydrogen"
    monkeypatch.setattr(
        client2,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 10.0), '{"ok": true}', {}, "completed")[1:],
    )
    r_lb3 = client2.generate_json(step="label", system="s", prompt="p_fast_again", schema={})
    assert r_lb3.model == "gemini-4-hydrogen"
    assert ("gemini-4-hydrogen", "label") not in client2._step_slow_model_until

    # unlock_quota() dọn sạch _step_slow_model_until và _model_outage_strikes
    client2._step_slow_model_until[("gemini-4-hydrogen", "extract")] = vclock["t"] + 300.0
    client2._model_outage_strikes["gemini-4-hydrogen"] = 2
    client2.unlock_quota()
    assert client2._step_slow_model_until == {}
    assert client2._model_outage_strikes == {}


def test_bug_059_parallel_label_extract_concurrency_cancellation_partial_resume_and_ui(tmp_path, make_docx):
    """BUG-059 (3):
    1) Khi chạy cả bài (only_step=None, parallel_label_extract=True) với client hỗ trợ song song,
       step_label và step_extract chạy ĐỒNG THỜI (chứng minh bằng threading.Barrier(2)), gộp sạch
       label + extract + LABEL_REVIEW_FLAG rồi chạy tiếp abstract.
    2) Khi 1 bước lỗi (vd label lỗi) và bước anh em (extract) kịp hoàn tất: bảo toàn extract trên đĩa
       để lần chạy nối tiếp (restart=False) CHỈ chạy lại label + abstract, không đốt thêm RPD cho extract;
       nếu bước anh em đang chờ thì nhận tín hiệu hủy ngay lập tức (fail-fast).
    3) Hủy từ người dùng (cancel_event) dừng sạch cả 2 luồng và trả cancelled=True.
    4) Frontend sidebar.js / editor.js có đủ nhãn tiếng Việt cho trạng thái `label_extract`.
    """
    import threading
    from tomtat.config import load_config
    from tomtat.llm.base import BaseClient, LLMCancelledError, LLMError, LLMResult, get_active_cancel_event
    from tomtat.pipeline import LABEL_REVIEW_FLAG, process_file
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = True
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    sents = [
        f"Báo cáo khoa học mục số {i} phân tích tác động của nhiệt độ và độ ẩm đến năng suất cây trồng vùng nhiệt đới."
        for i in range(1, 21)
    ]
    doc_path = make_docx(tmp_path / "input" / "S59001.docx", ["", " ".join(sents), "", ""])

    # 1. Chứng minh thực sự chạy đồng thời bằng Barrier(2) (chạy tuần tự sẽ deadlock/BrokenBarrierError)
    barrier = threading.Barrier(2, timeout=3.0)
    seen_steps: list[str] = []
    seen_lock = threading.Lock()
    observed_cur_step = {"val": ""}

    class ParallelBarrierClient(BaseClient):
        model = "fake-par"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            with seen_lock:
                seen_steps.append(step)
            if step in ("label", "extract"):
                # Đọc state hiện tại để xác nhận current_step="label_extract"
                ws_chk = FileWorkspace(cfg.work_dir, doc_path)
                cur_s = ws_chk.load_state().get("current_step")
                if cur_s == "label_extract":
                    observed_cur_step["val"] = cur_s
                barrier.wait()  # Chỉ vượt qua được khi CẢ HAI thread cùng vào song song!
            if step == "label":
                return LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "chuyên ngành"}],
                        "confidence": "trung_binh",  # tạo LABEL_REVIEW_FLAG để kiểm tra gộp flags
                        "reason": "test song song",
                    },
                    text="{}",
                    model="model-lb",
                )
            if step == "extract":
                return LLMResult(
                    data={"selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5, 6, 7]}], "note": "ok"},
                    text="{}",
                    model="model-ex",
                )
            return LLMResult(
                data={"abstract": " ".join(sents[:4]), "note": "ok"},
                text="{}",
                model="model-ab",
            )

    out_par = process_file(doc_path, cfg, ParallelBarrierClient(cfg), force=True, restart=True)
    assert out_par.get("error") is None
    assert observed_cur_step["val"] == "label_extract"
    assert set(seen_steps[:2]) == {"label", "extract"}
    assert seen_steps[2] == "abstract"
    st_ok = out_par["state"]
    assert st_ok["status"] == "da_co_nhap"
    assert st_ok["label"]["value"] == "khoa học"
    assert LABEL_REVIEW_FLAG in st_ok["flags"]
    assert st_ok["extract"]["words"] > 0

    # 2. Lỗi 1 bước + bảo toàn bước anh em đã xong -> lần resume KHÔNG gọi lại bước đã xong
    doc_p2 = make_docx(tmp_path / "input" / "S59002.docx", ["", " ".join(sents), "", ""])
    extract_done = threading.Event()

    class PartialFailClient(BaseClient):
        model = "fake-partial"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "extract":
                res = LLMResult(
                    data={"selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5, 6, 7]}], "note": "saved"},
                    text="{}",
                    model="model-ex",
                )
                extract_done.set()
                return res
            if step == "label":
                extract_done.wait(timeout=2.0)
                raise LLMError("Giả lập lỗi bước label")
            raise AssertionError("Không được chạy abstract khi label lỗi")

    out_pf = process_file(doc_p2, cfg, PartialFailClient(cfg), force=True, restart=True)
    assert out_pf["state"]["status"] == "loi"
    assert out_pf["state"]["extract"]["words"] > 0  # extract đã xong phải được bảo toàn!
    assert not out_pf["state"]["label"].get("value")

    resume_steps: list[str] = []

    class ResumeOnlyMissingClient(BaseClient):
        model = "fake-resume"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            resume_steps.append(step)
            if step == "label":
                return LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                    },
                    text="{}",
                    model="model-lb",
                )
            if step == "abstract":
                return LLMResult(data={"abstract": " ".join(sents[:4]), "note": "ok"}, text="{}", model="model-ab")
            raise AssertionError(f"Không được gọi lại bước đã hoàn tất: {step}")

    out_res = process_file(doc_p2, cfg, ResumeOnlyMissingClient(cfg), force=True, restart=False)
    assert out_res["state"]["status"] == "da_co_nhap"
    assert resume_steps == ["label", "abstract"]  # Không gọi lại extract!

    # 3. Hủy từ người dùng (cancel_event) dừng ngay cả 2 luồng
    doc_p3 = make_docx(tmp_path / "input" / "S59003.docx", ["", " ".join(sents), "", ""])
    cancel_ev = threading.Event()
    started_both = threading.Barrier(2, timeout=3.0)

    class WaitCancelClient(BaseClient):
        model = "fake-cancel"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            started_both.wait()
            ev = get_active_cancel_event()
            assert ev is not None
            if step == "label":
                cancel_ev.set()
            if ev.wait(timeout=3.0):
                raise LLMCancelledError("Đã dừng")
            raise AssertionError("Không nhận được tín hiệu hủy")

    out_can = process_file(doc_p3, cfg, WaitCancelClient(cfg), force=True, restart=True, cancel_event=cancel_ev)
    assert out_can.get("cancelled") is True

    # 4. Hợp đồng nhãn tiếng Việt trên giao diện Web UI
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    assert "label_extract:" in sidebar_js
    assert "label_extract:" in editor_js


def test_bug_059_hardening_semaphore_slow_races_half_open_step_timeout_and_cancel_save(
    tmp_path, monkeypatch, make_docx
):
    """BUG-059 (4 — Hardening):
    1) Semaphore cấp >= workers * 2 slot (6 cho 3 luồng) khi bật parallel_label_extract mà không làm vỡ get_pool_scaling.
    2) timeout_s_by_step ({label: 120, extract: 150}) giới hạn thời gian treo cho bước nhẹ, giữ nguyên trần 600s/420s cho abstract
       và tôn trọng prioritize_primary_model_rpd=True.
    3) Slow-step hardening: lan sang mọi bước nhẹ (label <-> extract, KHÔNG chạm abstract), chống race sibling cũ xóa mất cooldown,
       leo thang 300s -> 600s, và phát hiện ngay cuộc gọi đang in-flight vượt ngưỡng.
    4) Outage hardening: 1 lỗi 503 treo >= 30s ngắt mạch ngay, timeout outage leo thang 180s -> 360s -> 600s, và half-open
       single-probe gate chặn nhiều luồng cùng đâm vào model đang hồi phục.
    5) _run_label_and_extract_parallel bảo toàn bước anh em đã kịp xong kể cả khi người dùng bấm Dừng giữa chừng.
    6) prompts/extract.md rút gọn tiêu đề mở đầu và prompts/abstract.md compress_only giữ đủ quy tắc đa văn bản.
    """
    import threading
    from types import SimpleNamespace
    import yaml
    from tomtat.config import get_pool_scaling, load_config
    from tomtat.llm import BaseClient, GeminiClient
    from tomtat.llm.base import LLMCancelledError, LLMResult, get_active_cancel_event
    from tomtat.pipeline import process_file
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    vclock = {"t": 1_700_900_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    # 1. Config & Semaphore sizing (38 keys, 3 workers, parallel_label_extract=True -> sem_limit >= 6)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert raw_cfg["gemini"]["timeout_s_by_step"] == {"label": 120, "extract": 210}

    keys_38 = [f"AIzaBug59HardKey_{i:04d}" for i in range(1, 39)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_38)
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = True
    cfg["workers"] = 3
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test timeout_s_by_step khi tắt ưu tiên model chính (c_prio bên dưới test =True)

    sc38 = get_pool_scaling(cfg, api_keys=keys_38)
    assert sc38["recommended_workers"] == 3
    client = GeminiClient(cfg, keys_38)
    assert BaseClient._sem_limit >= 6

    # 2. timeout_s_by_step áp cho label/extract nhưng giữ nguyên 420s/600s cho abstract & step=None
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="label") == 120.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="extract") == 210.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="abstract") == 420.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p") == 420.0
    assert client._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label", timeout_retries=1) <= 180.0
    cfg_prio = load_config()
    cfg_prio["paths"] = {"work": str(tmp_path / "work_prio")}
    cfg_prio["gemini"]["prioritize_primary_model_rpd"] = True
    c_prio = GeminiClient(cfg_prio, keys_38[:4])
    assert c_prio._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label") == 600.0

    # 3. Cross-step slow propagation, stale-sibling protection, escalation (300s -> 600s), and live in-flight detection
    cfg_r = load_config()
    cfg_r["paths"] = {"work": str(tmp_path / "work_r")}
    cfg_r["gemini"]["model"] = "gemini-4-hydrogen"
    cfg_r["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg_r["gemini"]["min_interval_s"] = 0.0
    cfg_r["gemini"]["rpm_limits"] = {}
    cfg_r["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_r["gemini"]["backoff_base_s"] = 2.0
    cfg_r["gemini"]["backoff_max_s"] = 10.0
    cfg_r["gemini"]["model_outage_threshold"] = 3
    cfg_r["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg_r["gemini"]["model_timeout_outage_threshold"] = 2
    cfg_r["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg_r["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg_r["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg_r["gemini"]["prioritize_primary_model_rpd"] = False  # test slow_step & outage khi tắt ưu tiên model chính
    c_r = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_r, "_get_or_create_client", lambda k: object())

    # 3a. In-flight slow detection: label treo in-flight 55s -> cả label và extract lập tức đẩy Hydrogen xuống sau
    c_r._active_step_calls[("gemini-4-hydrogen", "label")] = [vclock["t"] - 55.0]
    assert c_r._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    assert c_r._ordered_models_for_call("extract") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    assert c_r._ordered_models_for_call("abstract")[0] == "gemini-4-hydrogen"
    c_r._active_step_calls.clear()

    # 3b. Hoàn tất chậm 65s ở label -> lan sang cả extract (KHÔNG chạm abstract); sibling cũ (t0 < set_at) xong nhanh không xóa oan
    monkeypatch.setattr(
        c_r,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 65.0), '{"ok": 1}', {}, "completed")[1:],
    )
    c_r.generate_json(step="label", system="s", prompt="p_slow_prop", schema={})
    assert ("gemini-4-hydrogen", "label") in c_r._step_slow_model_until
    assert ("gemini-4-hydrogen", "extract") in c_r._step_slow_model_until
    assert ("gemini-4-hydrogen", "abstract") not in c_r._step_slow_model_until
    cd_slow_1 = c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] - vclock["t"]
    assert 295.0 <= cd_slow_1 <= 301.0

    # Mô phỏng sibling cũ (bắt đầu trước mốc set_at, xong nhanh 10s) -> TUYỆT ĐỐI không được xóa mất slow cooldown!
    def sibling_started_earlier_finishes_fast(m, st, sy, pr, sc, client=None):
        # Đẩy đồng hồ tiến 10s nhưng đặt set_at mới hơn t0 (mô phỏng luồng khác vừa đặt slow sau khi sibling này khởi chạy)
        c_r._step_slow_model_set_at[(m, "label")] = vclock["t"] + 5.0
        c_r._step_slow_model_until[(m, "label")] = vclock["t"] + 305.0
        vclock["t"] += 10.0
        return '{"ok": "fast_old_sibling"}', {}, "completed"

    monkeypatch.setattr(c_r, "_call_once", sibling_started_earlier_finishes_fast)
    c_r._step_slow_model_until.pop(("gemini-4-hydrogen", "label"), None)
    c_r._step_slow_model_until.pop(("gemini-4-hydrogen", "extract"), None)
    c_r.generate_json(step="label", system="s", prompt="p_stale_sib", schema={})
    assert ("gemini-4-hydrogen", "label") in c_r._step_slow_model_until
    # Khôi phục trạng thái cho bước test leo thang tiếp theo
    c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] = vclock["t"] + 290.0
    c_r._step_slow_model_until[("gemini-4-hydrogen", "extract")] = vclock["t"] + 290.0
    monkeypatch.setattr(
        c_r,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 65.0), '{"ok": 1}', {}, "completed")[1:],
    )

    # Hết 300s -> half-open probe gate: nếu đã có 1 probe đang chạy trên Hydrogen thì luồng thứ 2 không đâm vào Hydrogen
    vclock["t"] += 305.0
    c_r._active_model_calls["gemini-4-hydrogen"] = 1
    assert c_r._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    c_r._active_model_calls.clear()

    # Probe thứ 2 lại chậm 65s -> leo thang lên 600s!
    c_r.generate_json(step="label", system="s", prompt="p_slow_prop_2", schema={})
    cd_slow_2 = c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] - vclock["t"]
    assert 595.0 <= cd_slow_2 <= 601.0

    # 4. Catastrophic slow 503 (>= 30s) trên 3.8-flash ngắt mạch ngay ở lần 1 + half-open outage gate + timeout outage leo thang
    c_out = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_out, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls_slow503: list[str] = []

    def slow_503_on_38(m, st, sy, pr, sc, client=None):
        calls_slow503.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 35.0  # 1 lỗi 503 treo 35s >= 30s -> ngắt mạch ngay!
            raise Err503("503 slow overload")
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c_out, "_call_once", slow_503_on_38)
    r_s503 = c_out.generate_json(step="abstract", system="s", prompt="p_s503", schema={})
    assert r_s503.model == "gemini-3.8-flash"
    assert calls_slow503 == ["gemini-4-hydrogen", "gemini-3.8-flash"]  # Chỉ 1 lần 503 chậm đã trượt ngay!
    assert c_out._model_outage_until.get("gemini-4-hydrogen", 0.0) > vclock["t"]
    assert "gemini-4-hydrogen" in c_out._model_recovering

    # Khi cooldown outage hết hạn mà có 1 probe đang chạy -> luồng thứ 2 phải tránh sang 3.8-flash
    vclock["t"] += 95.0
    c_out._active_model_calls["gemini-4-hydrogen"] = 1
    assert c_out._ordered_models_for_call("abstract")[0] == "gemini-3.8-flash"
    c_out._active_model_calls.clear()

    # Timeout outage leo thang 180s -> 360s
    c_to = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_to, "_get_or_create_client", lambda k: object())

    def always_timeout_h(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            vclock["t"] += 120.0
            raise TimeoutError("Request timed out")
        return '{"ok": "after_to"}', {}, "completed"

    monkeypatch.setattr(c_to, "_call_once", always_timeout_h)
    r_to1 = c_to.generate_json(step="abstract", system="s", prompt="p_to1", schema={})
    assert r_to1.model == "gemini-3.8-flash"
    to_cd1 = c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= to_cd1 <= 181.0

    vclock["t"] += 185.0
    r_to2 = c_to.generate_json(step="abstract", system="s", prompt="p_to2", schema={})
    assert r_to2.model == "gemini-3.8-flash"
    to_cd2 = c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 355.0 <= to_cd2 <= 361.0

    # 5. _run_label_and_extract_parallel bảo toàn bước anh em đã kịp xong khi người dùng bấm Dừng
    cfg_can = load_config()
    cfg_can["paths"] = {
        "input": str(tmp_path / "input_can"),
        "output": str(tmp_path / "output_can"),
        "work": str(tmp_path / "work_can"),
        "prompts": str(cfg_can.prompts_dir),
        "report": str(tmp_path / "output_can" / "baocao.xlsx"),
    }
    cfg_can["judge"]["enabled"] = False
    cfg_can["combine_label_extract"] = False
    cfg_can["parallel_label_extract"] = True
    (tmp_path / "input_can").mkdir(parents=True, exist_ok=True)
    sents = [
        f"Nghiên cứu thực nghiệm mục số {i} phân tích hiệu quả xử lý nước thải sinh học bằng tảo lục."
        for i in range(1, 21)
    ]
    doc_can = make_docx(tmp_path / "input_can" / "S59099.docx", ["", " ".join(sents), "", ""])
    cancel_ev = threading.Event()
    label_done = threading.Event()

    class LabelFinishesBeforeCancelClient(BaseClient):
        model = "fake-can-keep"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "label":
                res = LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "chuyên ngành"}],
                        "confidence": "cao",
                        "reason": "ok",
                    },
                    text="{}",
                    model="model-lb",
                )
                label_done.set()
                return res
            if step == "extract":
                label_done.wait(timeout=2.0)
                cancel_ev.set()
                ev = get_active_cancel_event()
                assert ev is not None and ev.is_set()
                raise LLMCancelledError("Đã dừng")
            raise AssertionError(f"Unexpected step {step}")

    out_can_keep = process_file(
        doc_can, cfg_can, LabelFinishesBeforeCancelClient(cfg_can), force=True, restart=True, cancel_event=cancel_ev
    )
    assert out_can_keep.get("cancelled") is True
    st_saved = FileWorkspace(cfg_can.work_dir, doc_can).load_state()
    assert st_saved["label"]["value"] == "khoa học"  # Không bị mất nhãn đã hoàn tất!

    # 6. Hợp đồng prompt extract.md gọn đầu & abstract.md compress_only đa văn bản đầy đủ
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    ext_txt = (PROJECT_ROOT / "prompts" / "extract.md").read_text(encoding="utf-8")
    assert ext_txt.startswith("## VĂN BẢN ĐÁNH SỐ\n")
    cinfo = {"prev_words": 90, "prev_pct": "90.0", "excess_words": 20, "goal_low": 48, "goal_high": 58, "cut_pct": 40, "line_count": 2, "avg_words_per_line": 45}
    ab_multi_c = renderer.render(
        "abstract.md",
        style="báo chí - công luận",
        docs=[{"n": 1, "words": 50}, {"n": 2, "words": 50}],
        extract="a",
        extract_words=100,
        targets={"short_low": 48, "short_high": 60, "short_max": 70, "direction": "shorter"},
        ratio_limit=0.70,
        style_guide="SG",
        retry_errors=[],
        previous_abstract="Đoạn 1.\n\nĐoạn 2.",
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        ai_abstract="",
        source_text="",
        merged_source="",
    )
    assert "đâm thẳng trực tiếp vào tóm tắt nội dung" in ab_multi_c


def test_bug_059_half_open_probe_lease_blocks_concurrent_workers_and_retries(tmp_path, monkeypatch):
    """BUG-059 (5 — Half-open single-probe lease):
    1) Khi model rời outage (_model_recovering), 4 luồng chạy đồng thời (giống parallel label+extract trên 2 file)
       chỉ ĐÚNG 1 luồng được giành lease probe vào model đó; 3 luồng kia lập tức đi sang model dự phòng
       ngay cả trước khi probe kịp vào _call_once hoặc đang ngủ dispatch_stagger.
    2) Khi probe gặp lỗi retryable theo key (vd JSONDecodeError) và chuyển sang key kế tiếp trên cùng model
       (_active_model_calls tạm về 0), lease _model_outage_probe_owner VẪN giữ nguyên nên luồng khác
       không thể lọt vào giữa 2 nhịp retry.
    3) Tương tự cho _step_slow_recovering ở bước nhẹ (chỉ 1 probe bước nhẹ, trong khi abstract vẫn đi thẳng
       vào model chính) và giải phóng lease sạch kể cả khi bị hủy (LLMCancelledError).
    """
    import threading
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import LLMCancelledError, bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Lease_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.05
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.1
    cfg["gemini"]["backoff_max_s"] = 2.5
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test half-open probe lease khi tắt ưu tiên model chính

    # --- 1. 4 luồng đồng thời đua nhau ngay khi outage vừa hết hạn ---
    c1 = GeminiClient(cfg, keys)
    monkeypatch.setattr(c1, "_get_or_create_client", lambda k: object())
    c1._model_recovering.add("gemini-4-hydrogen")

    barrier4 = threading.Barrier(4, timeout=5.0)
    h_entered = threading.Event()
    release_h = threading.Event()
    fb_done_count = {"n": 0}
    fb_lock = threading.Lock()
    call_models: list[str] = []

    def gated_call_once(m, st, sy, pr, sc, client=None):
        with fb_lock:
            call_models.append(m)
        if m == "gemini-4-hydrogen":
            h_entered.set()
            assert release_h.wait(timeout=5.0)
            return '{"ok": "h_probe"}', {}, "completed"
        with fb_lock:
            fb_done_count["n"] += 1
            if fb_done_count["n"] >= 3:
                release_h.set()
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c1, "_call_once", gated_call_once)

    results1: list[str] = []
    errors1: list[BaseException] = []

    def worker1(idx: int):
        try:
            barrier4.wait()
            step_nm = "label" if idx % 2 == 0 else "extract"
            res = c1.generate_json(step=step_nm, system="s", prompt=f"p_race_{idx}", schema={})
            with fb_lock:
                results1.append(res.model)
        except BaseException as exc:  # noqa: BLE001
            with fb_lock:
                errors1.append(exc)

    threads = [threading.Thread(target=worker1, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8.0)

    assert not errors1
    assert len(results1) == 4
    assert call_models.count("gemini-4-hydrogen") == 1
    assert call_models.count("gemini-3.8-flash") == 3
    assert c1._model_outage_probe_owner == {}
    assert "gemini-4-hydrogen" not in c1._model_recovering

    # --- 2. Giữ chặt probe lease XUYÊN SUỐT giữa 2 lần retry trên cùng model ---
    cfg2 = load_config()
    cfg2["paths"] = {"work": str(tmp_path / "work2")}
    cfg2["gemini"] = dict(cfg["gemini"])
    cfg2["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg2["gemini"]["backoff_base_s"] = 0.0
    cfg2["gemini"]["backoff_max_s"] = 2.5
    c2 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c2, "_get_or_create_client", lambda k: object())
    c2._model_recovering.add("gemini-4-hydrogen")

    between_retries = threading.Event()
    resume_retry = threading.Event()
    h_retry_calls = {"n": 0}
    orig_acquire = c2._acquire_paced_key_client_with_ts

    def hooked_acquire(model, skip=None):
        if model == "gemini-4-hydrogen" and skip:
            # Ngay giữa 2 lần retry: _active_model_calls đã về 0 nhưng lease vẫn phải khóa!
            assert c2._active_model_calls.get("gemini-4-hydrogen", 0) == 0
            between_retries.set()
            assert resume_retry.wait(timeout=5.0)
        return orig_acquire(model, skip=skip)

    monkeypatch.setattr(c2, "_acquire_paced_key_client_with_ts", hooked_acquire)

    def retry_then_ok(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            h_retry_calls["n"] += 1
            if h_retry_calls["n"] == 1:
                return "not-valid-json", {}, "completed"
            return '{"ok": "retry_ok"}', {}, "completed"
        return '{"ok": "fb_during_retry"}', {}, "completed"

    monkeypatch.setattr(c2, "_call_once", retry_then_ok)

    t1_out = {}
    t1 = threading.Thread(
        target=lambda: t1_out.__setitem__(
            "res", c2.generate_json(step="abstract", system="s", prompt="p_retry_probe", schema={})
        )
    )
    t1.start()
    assert between_retries.wait(timeout=5.0)

    # Trong lúc luồng 1 đang ở giữa 2 lần retry, luồng 2 phải bị đẩy sang gemini-3.8-flash!
    res_sib = c2.generate_json(step="abstract", system="s", prompt="p_sib_during_retry", schema={})
    assert res_sib.model == "gemini-3.8-flash"
    resume_retry.set()
    t1.join(timeout=5.0)
    assert t1_out["res"].model == "gemini-4-hydrogen"
    assert h_retry_calls["n"] == 2
    assert c2._model_outage_probe_owner == {}

    # --- 3. Slow-step half-open lease: chặn bước nhẹ thứ 2, giữ nguyên abstract, và giải phóng lease khi hủy ---
    c3 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c3, "_get_or_create_client", lambda k: object())
    c3._step_slow_recovering.add("gemini-4-hydrogen")

    probe_in_call = threading.Event()
    cancel_probe = threading.Event()
    seen_c3: list[tuple[str, str]] = []

    def slow_probe_call_once(m, st, sy, pr, sc, client=None):
        seen_c3.append((st, m))
        if st == "label" and m == "gemini-4-hydrogen":
            probe_in_call.set()
            cancel_probe.wait(timeout=5.0)
            return '{"ok": "late"}', {}, "completed"
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c3, "_call_once", slow_probe_call_once)

    probe_exc: list[BaseException] = []

    def run_cancelable_probe():
        try:
            with bind_cancel_event(cancel_probe):
                c3.generate_json(step="label", system="s", prompt="p_slow_probe", schema={})
        except BaseException as exc:  # noqa: BLE001
            probe_exc.append(exc)

    tp = threading.Thread(target=run_cancelable_probe)
    tp.start()
    assert probe_in_call.wait(timeout=5.0)

    # Bước nhẹ thứ 2 (extract) phải nhảy sang 3.8-flash, nhưng abstract vẫn dùng 4-hydrogen!
    r_ext = c3.generate_json(step="extract", system="s", prompt="p_slow_sib_ext", schema={})
    assert r_ext.model == "gemini-3.8-flash"
    r_abs = c3.generate_json(step="abstract", system="s", prompt="p_slow_abs", schema={})
    assert r_abs.model == "gemini-4-hydrogen"

    # Hủy probe -> phải ném LLMCancelledError và giải phóng sạch _step_slow_probe_owner!
    cancel_probe.set()
    tp.join(timeout=5.0)
    assert len(probe_exc) == 1 and isinstance(probe_exc[0], LLMCancelledError)
    assert c3._step_slow_probe_owner == {}
    assert c3._model_outage_probe_owner == {}


def test_bug_059_wait_and_semaphore_pre_call_skip_on_probe_inflight_slow_and_slow_cooldown(tmp_path, monkeypatch):
    """BUG-059 (6 — Wait loop & semaphore pre-call checks):
    1) Trong vòng chờ eff_wait_s > 0: nếu cuộc gọi khác trên model vượt ngưỡng in-flight slow
       (_is_model_inflight_slow_unlocked) HOẶC luồng khác vừa giành half-open outage probe,
       luồng đang chờ lập tức bỏ qua model đó sang model dự phòng (fallback_slow_model / fallback_model_outage).
    2) Ngay sau khi lấy semaphore (cả nhánh đồng bộ cancel_ev=None lẫn _call_once_cancellable):
       nếu model vừa vào slow-step cooldown hoặc vừa bị in-flight slow trong lúc chờ semaphore,
       _PreCallSkipped(entered_slow=True) đẩy thẳng sang model dự phòng với action='fallback_slow_model'.
    """
    import json
    import threading
    import time as _real_time
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59PreCall_{i:04d}" for i in range(1, 10)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test wait-loop & semaphore skip khi tắt ưu tiên model chính

    # --- 1. Wait-loop: phát hiện in-flight slow mới và half-open probe mới trong lúc ngủ chờ ---
    vclock = {"t": 1_701_000_000.0}
    sleep_hook = {"fn": None}

    def fake_sleep(s):
        vclock["t"] += max(0.0, float(s))
        if sleep_hook["fn"] is not None:
            fn = sleep_hook["fn"]
            sleep_hook["fn"] = None
            fn()

    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=fake_sleep,
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)

    c_wait = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_wait, "_get_or_create_client", lambda k: object())
    # Đặt dispatch slot vừa gửi để _reserve_gateway_wait ép eff_wait_s > 0
    c_wait.global_min_dispatch_interval_s = 3.0

    called_w: list[str] = []
    monkeypatch.setattr(
        c_wait,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (called_w.append(m), ('{"ok": true}', {}, "completed"))[1],
    )

    # 1a. In-flight slow xuất hiện trong lúc ngủ chờ -> fallback_slow_model
    c_wait._dispatch_slots = [vclock["t"]]
    sleep_hook["fn"] = lambda: c_wait._active_step_calls.__setitem__(
        ("gemini-4-hydrogen", "label"), [vclock["t"] - 55.0]
    )
    log_dir_1a = tmp_path / "work" / "W1A" / "logs"
    r1a = c_wait.generate_json(step="extract", system="s", prompt="p_wait_inflight", schema={}, log_dir=log_dir_1a)
    assert r1a.model == "gemini-3.8-flash"
    assert called_w == ["gemini-3.8-flash"]
    logs_1a = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_1a.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_1a)
    c_wait._active_step_calls.clear()

    # 1b. Luồng khác giành half-open outage probe trong lúc ngủ chờ -> fallback_model_outage
    called_w.clear()
    c_wait._dispatch_slots = [vclock["t"]]

    def _inject_other_probe():
        c_wait._model_recovering.add("gemini-4-hydrogen")
        c_wait._model_outage_probe_owner["gemini-4-hydrogen"] = object()

    sleep_hook["fn"] = _inject_other_probe
    log_dir_1b = tmp_path / "work" / "W1B" / "logs"
    r1b = c_wait.generate_json(step="abstract", system="s", prompt="p_wait_probe", schema={}, log_dir=log_dir_1b)
    assert r1b.model == "gemini-3.8-flash"
    assert called_w == ["gemini-3.8-flash"]
    logs_1b = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_1b.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_model_outage" for lg in logs_1b)

    # --- 2. Semaphore pre-call checks (dùng real clock + semaphore 1 slot bị chiếm) ---
    monkeypatch.setattr("tomtat.llm.gemini.time", _real_time)
    monkeypatch.setattr("tomtat.llm.base.time", _real_time)

    cfg_sem = load_config()
    cfg_sem["paths"] = {"work": str(tmp_path / "work_sem")}
    cfg_sem["gemini"] = dict(cfg["gemini"])
    cfg_sem["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_sem["gemini"]["backoff_base_s"] = 0.0
    cfg_sem["gemini"]["backoff_max_s"] = 2.5

    c_sem = GeminiClient(cfg_sem, keys)
    monkeypatch.setattr(c_sem, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c_sem, "_reserve_payload_wait", lambda sig, min_wait_s=0.0, *, model=None: 0.0)
    monkeypatch.setattr(c_sem, "_reserve_gateway_wait", lambda min_wait_s=0.0, *, model=None: 0.0)
    called_sem: list[str] = []
    monkeypatch.setattr(
        c_sem,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (called_sem.append(m), ('{"ok": true}', {}, "completed"))[1],
    )

    # Dùng semaphore 1 slot riêng cho client test để không ảnh hưởng luồng khác
    one_sem = threading.Semaphore(1)
    c_sem._semaphore = one_sem

    # 2a. Nhánh đồng bộ (cancel_ev=None): trong lúc chờ semaphore, Hydrogen vào slow-step cooldown
    one_sem.acquire()
    res_sync = {}
    log_dir_2a = tmp_path / "work_sem" / "S2A" / "logs"

    def _run_sync():
        res_sync["res"] = c_sem.generate_json(
            step="label", system="s", prompt="p_sem_sync", schema={}, log_dir=log_dir_2a
        )

    ts = threading.Thread(target=_run_sync)
    ts.start()
    # Chờ luồng ghi log calling_api (đã vượt qua wait loop và đang đứng chờ semaphore)
    deadline = _real_time.monotonic() + 3.0
    while _real_time.monotonic() < deadline and not list(log_dir_2a.glob("*.json")):
        _real_time.sleep(0.01)
    _real_time.sleep(0.05)
    with c_sem._key_lock:
        c_sem._mark_model_slow_steps_unlocked("gemini-4-hydrogen", _real_time.time(), escalate=False)
    one_sem.release()
    ts.join(timeout=5.0)

    assert res_sync["res"].model == "gemini-3.8-flash"
    assert called_sem == ["gemini-3.8-flash"]
    logs_2a = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_2a.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_2a)

    # 2b. Nhánh có cancel_ev (_call_once_cancellable): trong lúc chờ semaphore, Hydrogen bị in-flight slow
    c_sem.unlock_quota()
    called_sem.clear()
    one_sem.acquire()
    res_can = {}
    log_dir_2b = tmp_path / "work_sem" / "S2B" / "logs"
    cancel_ev = threading.Event()

    def _run_cancellable():
        with bind_cancel_event(cancel_ev):
            res_can["res"] = c_sem.generate_json(
                step="label", system="s", prompt="p_sem_cancel", schema={}, log_dir=log_dir_2b
            )

    tc = threading.Thread(target=_run_cancellable)
    tc.start()
    deadline = _real_time.monotonic() + 3.0
    while _real_time.monotonic() < deadline and not list(log_dir_2b.glob("*.json")):
        _real_time.sleep(0.01)
    _real_time.sleep(0.05)
    with c_sem._key_lock:
        c_sem._active_step_calls[("gemini-4-hydrogen", "extract")] = [_real_time.time() - 80.0]
    one_sem.release()
    tc.join(timeout=5.0)
    c_sem._active_step_calls.clear()

    assert res_can["res"].model == "gemini-3.8-flash"
    assert called_sem == ["gemini-3.8-flash"]
    logs_2b = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_2b.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_2b)


def test_bug_059_half_open_probe_reopens_on_first_failure_and_light_timeout_marks_slow(tmp_path, monkeypatch):
    """BUG-059 (7 — Immediate half-open re-open & first-timeout slow-step marking):
    1) Probe thăm dò trên model đang ở _model_recovering gặp 1 lỗi 503 nhanh (< 30s) lập tức mở lại mạch ngắt
       ngay ở lần đầu (leo thang 180s), KHÔNG chờ đủ model_outage_threshold=3 lần.
    2) Probe thăm dò trên model đang ở _model_recovering gặp 1 lỗi Timeout lập tức mở lại mạch ngắt
       ngay ở lần đầu (leo thang 360s), KHÔNG chờ đủ model_timeout_outage_threshold=2 lần.
    3) Lần timeout ĐẦU TIÊN (120s/150s) trên bước nhẹ (label/extract) lập tức đánh dấu model chậm
       trên cả label & extract (300s) và trượt sang model dự phòng nhanh hơn, đồng thời giữ nguyên model
       chính cho bước abstract (chưa vào outage toàn bộ khi chưa đạt threshold=2).
    """
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    vclock = {"t": 1_701_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Reopen_{i:04d}" for i in range(1, 12)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test half-open reopen & light timeout khi tắt ưu tiên model chính

    def _sub_cfg(sub_name: str) -> dict:
        return {**cfg, "paths": {"work": str(tmp_path / sub_name)}}

    # 1. Probe half-open 503 nhanh (< 30s) -> mở lại mạch ngay ở lần 1 (KHÔNG đốt 3 lần!)
    c_503 = GeminiClient(_sub_cfg("work_503"), keys)
    monkeypatch.setattr(c_503, "_get_or_create_client", lambda k: object())
    c_503._model_recovering.add("gemini-4-hydrogen")
    c_503._model_outage_strikes["gemini-4-hydrogen"] = 1

    class Err503(Exception):
        status_code = 503

    calls_503: list[str] = []

    def fast_503_on_h(m, st, sy, pr, sc, client=None):
        calls_503.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 1.0  # 503 nhanh (< 30s)
            raise Err503("503 unavailable")
        return '{"ok": "fb_503"}', {}, "completed"

    monkeypatch.setattr(c_503, "_call_once", fast_503_on_h)
    r503 = c_503.generate_json(step="abstract", system="s", prompt="p_reopen_503", schema={})
    assert r503.model == "gemini-3.8-flash"
    assert calls_503 == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_503._model_outage_strikes["gemini-4-hydrogen"] == 2
    assert 174.0 <= (c_503._model_outage_until["gemini-4-hydrogen"] - vclock["t"]) <= 181.0

    # 2. Probe half-open Timeout -> mở lại mạch ngay ở lần 1 (KHÔNG đốt 2 lần!)
    # (Mỗi kịch bản độc lập dùng thư mục work riêng vì BUG-070 đã lưu bền vững model_outages xuống đĩa)
    c_to = GeminiClient(_sub_cfg("work_to"), keys)
    monkeypatch.setattr(c_to, "_get_or_create_client", lambda k: object())
    c_to._model_recovering.add("gemini-4-hydrogen")
    c_to._model_timeout_outage_strikes["gemini-4-hydrogen"] = 1

    calls_to: list[str] = []

    def one_timeout_on_h(m, st, sy, pr, sc, client=None):
        calls_to.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 60.0
            raise TimeoutError("Request timed out")
        return '{"ok": "fb_to"}', {}, "completed"

    monkeypatch.setattr(c_to, "_call_once", one_timeout_on_h)
    rto = c_to.generate_json(step="abstract", system="s", prompt="p_reopen_to", schema={})
    assert rto.model == "gemini-3.8-flash"
    assert calls_to == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_to._model_timeout_outage_strikes["gemini-4-hydrogen"] == 2
    assert 354.0 <= (c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]) <= 361.0

    # 3. Lần timeout ĐẦU TIÊN (120s) ở bước nhẹ (label) -> đánh dấu chậm cả label & extract, trượt ngay, giữ nguyên abstract
    c_lt = GeminiClient(_sub_cfg("work_lt"), keys)
    monkeypatch.setattr(c_lt, "_get_or_create_client", lambda k: object())
    calls_lt: list[tuple[str, str]] = []

    def light_timeout_on_h(m, st, sy, pr, sc, client=None):
        calls_lt.append((st, m))
        if m == "gemini-4-hydrogen" and st == "label":
            vclock["t"] += 120.0
            raise TimeoutError("Request timed out after 120.0s")
        vclock["t"] += 2.0
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c_lt, "_call_once", light_timeout_on_h)
    r_lb = c_lt.generate_json(step="label", system="s", prompt="p_lt_1", schema={})
    assert r_lb.model == "gemini-3.8-flash"
    # Chỉ 1 lần timeout trên Hydrogen đã trượt ngay sang 3.8-flash
    assert calls_lt == [("label", "gemini-4-hydrogen"), ("label", "gemini-3.8-flash")]
    # Cả label lẫn extract bị đánh dấu chậm 300s, nhưng chưa khóa outage toàn bộ (abstract vẫn dùng Hydrogen)
    assert ("gemini-4-hydrogen", "label") in c_lt._step_slow_model_until
    assert ("gemini-4-hydrogen", "extract") in c_lt._step_slow_model_until
    assert ("gemini-4-hydrogen", "abstract") not in c_lt._step_slow_model_until
    assert c_lt._model_outage_until.get("gemini-4-hydrogen", 0.0) <= vclock["t"]

    calls_lt.clear()
    r_ex = c_lt.generate_json(step="extract", system="s", prompt="p_lt_ext", schema={})
    assert r_ex.model == "gemini-3.8-flash"
    assert calls_lt == [("extract", "gemini-3.8-flash")]

    calls_lt.clear()
    r_ab = c_lt.generate_json(step="abstract", system="s", prompt="p_lt_abs", schema={})
    assert r_ab.model == "gemini-4-hydrogen"
    assert calls_lt == [("abstract", "gemini-4-hydrogen")]

    # 4. Stale-sibling outage protection (_model_outage_set_at):
    # Luồng anh em bắt đầu TRƯỚC khi outage được đặt nhưng trả 200 OK sau đó KHÔNG được xóa mất
    # _model_outage_until / _model_outage_strikes / _model_recovering của model đang bão!
    c_st = GeminiClient(_sub_cfg("work_st"), keys)
    monkeypatch.setattr(c_st, "_get_or_create_client", lambda k: object())

    def stale_sibling_finishes_after_outage_set(m, st, sy, pr, sc, client=None):
        # Trong lúc luồng này đang in-flight (api_call_t0 = t), luồng khác đặt outage tại t + 5s!
        c_st._model_outage_set_at[m] = vclock["t"] + 5.0
        c_st._model_outage_until[m] = vclock["t"] + 95.0
        c_st._model_outage_strikes[m] = 1
        c_st._model_recovering.add(m)
        vclock["t"] += 110.0  # hoàn tất sau khi outage đã hết hạn, nhưng bắt đầu TRƯỚC outage_set_at
        return '{"ok": "stale_200"}', {}, "completed"

    monkeypatch.setattr(c_st, "_call_once", stale_sibling_finishes_after_outage_set)
    r_stale = c_st.generate_json(step="abstract", system="s", prompt="p_stale_outage", schema={})
    assert r_stale.model == "gemini-4-hydrogen"
    # Outage strikes và _model_recovering PHẢI còn nguyên để probe mới thực sự kiểm chứng hồi phục!
    assert "gemini-4-hydrogen" in c_st._model_recovering
    assert c_st._model_outage_strikes.get("gemini-4-hydrogen") == 1

    # 5. Lỗi 503 nối tiếp bởi timeout dài (>= 30s) trên cùng model (không có 200 OK xen giữa)
    #    phải kích hoạt ngay outage breaker thay vì để các bước abstract tiếp tục treo 420s!
    c_mix = GeminiClient(_sub_cfg("work_mix"), keys)
    monkeypatch.setattr(c_mix, "_get_or_create_client", lambda k: object())
    mix_seq = {"n": 0}
    mix_calls: list[str] = []

    def err503_then_long_timeout_on_h(m, st, sy, pr, sc, client=None):
        mix_calls.append(m)
        if m == "gemini-4-hydrogen":
            mix_seq["n"] += 1
            if mix_seq["n"] == 1:
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            vclock["t"] += 150.0
            raise TimeoutError("Request timed out after 150.0s")
        return '{"ok": "mix_fb"}', {}, "completed"

    monkeypatch.setattr(c_mix, "_call_once", err503_then_long_timeout_on_h)
    r_mix = c_mix.generate_json(step="extract", system="s", prompt="p_mix_1", schema={})
    assert r_mix.model == "gemini-3.8-flash"
    assert mix_calls == ["gemini-4-hydrogen", "gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_mix._model_outage_until.get("gemini-4-hydrogen", 0.0) > vclock["t"]
    # Lượt abstract kế tiếp phải bỏ qua ngay 4-hydrogen đang outage thay vì treo 420s/600s!
    mix_calls.clear()
    r_mix_ab = c_mix.generate_json(step="abstract", system="s", prompt="p_mix_ab", schema={})
    assert r_mix_ab.model == "gemini-3.8-flash"
    assert mix_calls == ["gemini-3.8-flash"]


def test_bug_059_concurrent_wave_stale_outage_routing_fallback_and_cancellable_thinking(tmp_path, monkeypatch):
    """BUG-059 (8 — Hardening chống leo thang lặp, routing fallback & adaptive thinking hủy được):
    1) Cuộc gọi bước nặng (abstract) đang in-flight trên model chính KHÔNG được chặn probe bước nhẹ
       (label/extract) khi slow-step cooldown hết hạn (_has_other_slow_probe_unlocked).
    2) Hai luồng cùng đợt bão 503 hoặc luồng cũ khởi chạy TRƯỚC outage_set_at trả 503/timeout muộn
       KHÔNG được cộng dồn strikes hay mở lại mạch ngắt oan (already_in_outage / is_stale_pre_outage).
    3) Nếu model đầu bị bỏ qua do outage/probe-busy rồi toàn bộ model đứng sau đột ngột cạn key giữa chừng,
       vòng quét bù routing_fallback_passes phải quay lại thử model còn key đã bỏ qua thay vì báo nhầm hết RPD.
    4) _call_once_cancellable truyền đúng _tls_timeout_retries sang luồng con để adaptive_thinking_on_timeout
       hạ thinking_level (medium -> low) khi retry sau timeout kể cả khi có cancel_event.
    """
    import threading
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import bind_cancel_event

    vclock = {"t": 1_701_200_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Polish_{i:04d}" for i in range(1, 8)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["adaptive_thinking_on_timeout"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test concurrent wave outage & slow probe khi tắt ưu tiên model chính

    def _sub_cfg_p(sub_name: str) -> dict:
        return {**cfg, "paths": {"work": str(tmp_path / sub_name)}}

    # 1. Abstract in-flight trên 4-hydrogen KHÔNG chặn label probe khi slow-step hồi phục
    c1 = GeminiClient(_sub_cfg_p("work_p1"), keys)
    c1._step_slow_recovering.add("gemini-4-hydrogen")
    c1._active_model_calls["gemini-4-hydrogen"] = 1
    c1._active_step_calls[("gemini-4-hydrogen", "abstract")] = [vclock["t"] - 20.0]
    assert c1._ordered_models_for_call("label")[0] == "gemini-4-hydrogen"
    # Nhưng nếu là cuộc gọi bước nhẹ đang chạy thì VẪN phải chặn luồng bước nhẹ thứ 2!
    c1._active_step_calls.clear()
    c1._active_step_calls[("gemini-4-hydrogen", "extract")] = [vclock["t"] - 5.0]
    assert c1._ordered_models_for_call("label")[0] == "gemini-3.8-flash"

    class Err503(Exception):
        status_code = 503

    class Err429Zero(Exception):
        status_code = 429

    # 2a. Cùng đợt bão 503 (already_in_outage) -> trượt sang 3.8-flash, KHÔNG leo thang strikes 1 -> 2
    c2 = GeminiClient(_sub_cfg_p("work_p2"), keys)
    monkeypatch.setattr(c2, "_get_or_create_client", lambda k: object())

    def wave_sibling_503(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            # Trong lúc luồng này đang chạy, luồng anh em cùng đợt đã kích hoạt outage strike=1
            c2._model_outage_set_at[m] = vclock["t"] + 1.0
            c2._model_outage_until[m] = vclock["t"] + 91.0
            c2._model_outage_strikes[m] = 1
            c2._model_recovering.add(m)
            vclock["t"] += 35.0  # 503 chậm >= 30s nhưng model đã đang trong outage!
            raise Err503("503 same wave")
        return '{"ok": "wave_fb"}', {}, "completed"

    monkeypatch.setattr(c2, "_call_once", wave_sibling_503)
    r_wave = c2.generate_json(step="abstract", system="s", prompt="p_wave", schema={})
    assert r_wave.model == "gemini-3.8-flash"
    assert c2._model_outage_strikes["gemini-4-hydrogen"] == 1

    # 2b. Luồng cũ khởi chạy TRƯỚC outage_set_at trả 503 muộn sau khi cooldown hết -> KHÔNG bị coi là probe lỗi
    # (Dùng thư mục work riêng vì BUG-070 lưu bền vững model_outages của c2 xuống đĩa)
    c3 = GeminiClient(_sub_cfg_p("work_p3"), keys)
    monkeypatch.setattr(c3, "_get_or_create_client", lambda k: object())
    stale_calls = {"n": 0}

    def stale_pre_outage_503(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            stale_calls["n"] += 1
            if stale_calls["n"] == 1:
                # Outage được đặt sau t0 (t+5) và đã hết hạn tại t+95; luồng cũ về lỗi tại t+100
                c3._model_outage_set_at[m] = vclock["t"] + 5.0
                c3._model_outage_until[m] = vclock["t"] + 95.0
                c3._model_outage_strikes[m] = 1
                c3._model_recovering.add(m)
                vclock["t"] += 100.0
                raise Err503("503 late stale sibling")
            return '{"ok": "fresh_retry_ok"}', {}, "completed"
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c3, "_call_once", stale_pre_outage_503)
    r_st503 = c3.generate_json(step="abstract", system="s", prompt="p_stale_503", schema={})
    assert r_st503.model == "gemini-4-hydrogen"
    assert stale_calls["n"] == 2
    assert c3._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0

    # 3. Routing fallback sweep: model đầu bị skip vì vừa vào outage sau _ordered_models_for_call,
    #    model sau cạn sạch key giữa chừng -> vòng quét bù routing_fallback_passes quay lại model đầu!
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys[:1])
    c4 = GeminiClient(_sub_cfg_p("work_p4"), keys[:1])
    monkeypatch.setattr(c4, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c4, "_ordered_models_for_call", lambda st=None: ["gemini-4-hydrogen", "gemini-3.8-flash"])
    c4._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 90.0
    c4._model_outage_set_at["gemini-4-hydrogen"] = vclock["t"]
    c4._model_recovering.add("gemini-4-hydrogen")
    sweep_calls: list[str] = []

    def downstream_exhausts_then_skipped_succeeds(m, st, sy, pr, sc, client=None):
        sweep_calls.append(m)
        if m == "gemini-3.8-flash":
            raise Err429Zero("429 RESOURCE_EXHAUSTED: daily quota exceeded ('quota_limit_value': '0')")
        return '{"ok": "recovered_from_skipped"}', {}, "completed"

    monkeypatch.setattr(c4, "_call_once", downstream_exhausts_then_skipped_succeeds)
    r_sw = c4.generate_json(step="abstract", system="s", prompt="p_sweep", schema={})
    assert r_sw.model == "gemini-4-hydrogen"
    assert sweep_calls == ["gemini-3.8-flash", "gemini-4-hydrogen"]

    # 4. _call_once_cancellable truyền _tls_timeout_retries -> hạ thinking_level medium -> low ở lần retry sau timeout
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys[:2])
    c5 = GeminiClient(_sub_cfg_p("work_p5"), keys[:2])
    seen_thinking: list[str | None] = []
    c5_tries = {"n": 0}

    class FakeCancellableInteractions:
        def create(self, **kw):
            gc = kw.get("generation_config") or {}
            seen_thinking.append(gc.get("thinking_level"))
            c5_tries["n"] += 1
            if c5_tries["n"] == 1:
                raise TimeoutError("Request timed out")
            return SimpleNamespace(output_text='{"ok": "lower_think"}', usage=None, status="completed")

    fake_sdk = SimpleNamespace(interactions=FakeCancellableInteractions())
    monkeypatch.setattr(c5, "_get_or_create_client", lambda k: fake_sdk)
    # Tắt global/model timeout outage để chắc chắn retry lần 2 trên cùng model 4-hydrogen
    c5.model_timeout_outage_threshold = 0
    cancel_ev = threading.Event()
    with bind_cancel_event(cancel_ev):
        r_th = c5.generate_json(step="abstract", system="s", prompt="p_cancel_think", schema={})
    assert r_th.model == "gemini-4-hydrogen"
    assert seen_thinking == ["medium", "low"]


def test_bug_061_quality_first_hydrogen_503_rotates_all_keys_before_38_36_and_never_uses_lite(tmp_path, monkeypatch):
    """BUG-061 (1):
    1) Hợp đồng config.yaml: prioritize_primary_model_rpd=True, reserve_lite_until_non_lite_exhausted=True,
       max_errors_per_call='auto', judge vẫn dùng gemini-3.5-flash-lite -> gemini-3.1-flash-lite,
       parallel_label_extract=True; max_errors_per_call='auto' tự giãn theo số key (sync_keys cập nhật nóng).
    2) Với 10 key (> model_outage_threshold=3 và > max_transient_per_model=6):
       - Nếu 9/10 key trên Hydrogen bị 503 (gồm cả 503 chậm >= 35s) và key thứ 10 trả 200 OK ->
         vẫn thành công trên gemini-4-hydrogen, không đóng băng _model_outage_until.
       - Nếu TẤT CẢ 10/10 key Hydrogen đều bị 503 -> thử đủ 10 key Hydrogen (1 vòng, không lặp vòng 2),
         rồi tạm chuyển sang gemini-3.8-flash; lượt gọi kế tiếp VẪN bắt đầu từ gemini-4-hydrogen.
       - Nếu cả Hydrogen (10/10 key) và 3.8-flash (bão 503) đều lỗi -> tạm chuyển sang gemini-3.6-flash.
       - Nếu cả 3 model non-lite (Hydrogen, 3.8, 3.6) đều bị 503 trong khi vẫn còn RPD ->
         TUYỆT ĐỐI 0 lượt gọi xuống gemini-3.5-flash-lite / gemini-3.1-flash-lite,
         ném LLMError ghi rõ lý do và được batch_service xem là lỗi tạm thời có thể tự thử lại (BUG-060).
    """
    from types import SimpleNamespace
    import pytest
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError
    from tomtat.services.batch_service import _client_has_available_quota, _is_unrecoverable_batch_error

    vclock = {"t": 1_702_000_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    # 1. Hợp đồng config.yaml (BUG-065/BUG-067: bật mạch ngắt đầu chuỗi, giữ reserve_lite_until_non_lite_exhausted=True)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["prioritize_primary_model_rpd"] is False
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["max_errors_per_call"] == 6
    assert g_raw["model_by_step"]["judge"] == "gemini-3.5-flash-lite"
    assert g_raw["fallback_models_by_step"]["judge"] == ["gemini-3.1-flash-lite"]
    assert raw_cfg["combine_label_extract"] is True

    keys_38 = [f"AIzaBug61Scale_{i:04d}" for i in range(1, 39)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_38)
    cfg_scale = load_config()
    cfg_scale["paths"] = {"work": str(tmp_path / "work_scale")}
    cfg_scale["gemini"]["prioritize_primary_model_rpd"] = True
    cfg_scale["gemini"]["max_errors_per_call"] = "auto"
    c_scale = GeminiClient(cfg_scale, keys_38)
    assert c_scale._effective_max_errors_per_call() == 53  # max(20, 38 + 15)
    assert c_scale._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label") == 600.0
    assert c_scale._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="extract") == 600.0
    assert c_scale._ordered_models_for_call("label") == [
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"
    ]
    assert c_scale._ordered_models_for_call("judge") == [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"
    ]
    # Đồng bộ nóng thêm/bớt key tự cập nhật auto max_errors_per_call
    c_scale.sync_keys(keys_38 + ["AIzaBug61Scale_0039", "AIzaBug61Scale_0040"])
    assert c_scale._effective_max_errors_per_call() == 55

    # 2. Kịch bản 503 với 10 key (> model_outage_threshold=3 và > max_transient_per_model=6)
    keys_10 = [f"AIzaBug61Key_{i:04d}" for i in range(1, 11)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_10)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work_main")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"

    client = GeminiClient(cfg, keys_10)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[tuple[str, str]] = []
    mode = {"case": "9_503_then_ok"}

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        case = mode["case"]
        if case == "9_503_then_ok":
            if model_name == "gemini-4-hydrogen":
                if len([1 for m, _ in calls if m == "gemini-4-hydrogen"]) <= 9:
                    # Kể cả 503 chậm >= 35s cũng KHÔNG được đóng băng Hydrogen
                    vclock["t"] += 35.0 if len(calls) == 1 else 2.0
                    raise Err503("503 high demand")
                return '{"ok": "hydrogen_key_10"}', {}, "completed"
            return '{"ok": "unexpected_fb"}', {}, "completed"
        if case == "all_h_503_38_ok":
            if model_name == "gemini-4-hydrogen":
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            if model_name == "gemini-3.8-flash":
                return '{"ok": "from_38"}', {}, "completed"
            return '{"ok": "unexpected"}', {}, "completed"
        if case == "h_and_38_503_36_ok":
            if model_name in ("gemini-4-hydrogen", "gemini-3.8-flash"):
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            if model_name == "gemini-3.6-flash":
                return '{"ok": "from_36"}', {}, "completed"
            return '{"ok": "unexpected"}', {}, "completed"
        if case == "all_non_lite_503":
            if model_name in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            # Nhóm *-lite cố tình trả OK nếu bị gọi nhầm
            return '{"ok": "MUST_NOT_USE_LITE"}', {}, "completed"
        return '{"ok": "hydrogen_recovered"}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 2a. 9/10 key Hydrogen bị 503 (gồm 503 chậm 35s), key #10 trả OK -> vẫn dùng Hydrogen!
    r_a = client.generate_json(step="abstract", system="s", prompt="p_61a", schema={})
    assert r_a.model == "gemini-4-hydrogen"
    assert r_a.data == {"ok": "hydrogen_key_10"}
    assert len(calls) == 10
    assert all(m == "gemini-4-hydrogen" for m, _ in calls)
    assert "gemini-4-hydrogen" not in client._model_outage_until
    assert "gemini-4-hydrogen" not in client._model_recovering

    # 2b. TẤT CẢ 10/10 key Hydrogen đều bị 503 -> quét đủ 10 key khác nhau trên Hydrogen rồi mới chuyển sang 3.8-flash
    calls.clear()
    mode["case"] = "all_h_503_38_ok"
    r_b = client.generate_json(step="label", system="s", prompt="p_61b", schema={})
    assert r_b.model == "gemini-3.8-flash"
    h_keys_tried = [k for m, k in calls if m == "gemini-4-hydrogen"]
    assert len(h_keys_tried) == 10
    assert set(h_keys_tried) == set(keys_10)
    assert [m for m, _ in calls][-1] == "gemini-3.8-flash"
    assert "gemini-4-hydrogen" not in client._model_outage_until

    # Lượt kế tiếp VẪN thử gemini-4-hydrogen đầu tiên (không bị đóng băng!)
    calls.clear()
    mode["case"] = "ok_all"
    r_b2 = client.generate_json(step="extract", system="s", prompt="p_61b2", schema={})
    assert r_b2.model == "gemini-4-hydrogen"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"]

    # 2c. Hydrogen (10/10 key) + 3.8-flash (BUG-070: 1 lỗi 503 kích hoạt mạch ngắt ngay) -> rơi êm sang 3.6-flash (chưa đụng *-lite)
    calls.clear()
    mode["case"] = "h_and_38_503_36_ok"
    r_c = client.generate_json(step="abstract", system="s", prompt="p_61c", schema={})
    assert r_c.model == "gemini-3.6-flash"
    assert sum(1 for m, _ in calls if m == "gemini-4-hydrogen") == 10
    assert sum(1 for m, _ in calls if m == "gemini-3.8-flash") == 1
    assert sum(1 for m, _ in calls if "lite" in m) == 0

    # 2d. Cả 3 model non-lite đều 503 (vẫn còn RPD!) -> TUYỆT ĐỐI 0 lượt gọi *-lite, lỗi thuộc loại có thể retry batch
    client.unlock_quota()
    calls.clear()
    mode["case"] = "all_non_lite_503"
    with pytest.raises(LLMError) as exc_nl:
        client.generate_json(step="abstract", system="s", prompt="p_61d", schema={})
    assert sum(1 for m, _ in calls if "lite" in m) == 0
    assert sum(1 for m, _ in calls if m == "gemini-4-hydrogen") == 10
    assert sum(1 for m, _ in calls if m == "gemini-3.8-flash") >= 1
    assert sum(1 for m, _ in calls if m == "gemini-3.6-flash") >= 1
    assert "không hạ xuống nhóm *-lite" in str(exc_nl.value)
    assert _is_unrecoverable_batch_error(str(exc_nl.value)) is False
    assert _client_has_available_quota(client) is True


def test_bug_061_lite_unlocks_only_when_all_non_lite_exhausted_and_judge_keeps_lite(tmp_path, monkeypatch):
    """BUG-061 (2):
    1) Khi Hydrogen và 3.8-flash cạn RPD nhưng 3.6-flash vẫn còn 1 key -> vẫn khóa nhóm *-lite.
    2) Ngay khi key cuối cùng của 3.6-flash cạn RPD (429 daily) NGAY GIỮA LƯỢT GỌI ->
       tự động mở khóa gemini-3.5-flash-lite ngay trong chính lượt generate_json đó và thành công!
    3) Khi toàn bộ 3 model non-lite đều đã cạn RPD -> label/extract/abstract chạy mượt trên *-lite.
    4) Bước judge (G-Eval) LUÔN chạy trực tiếp trên gemini-3.5-flash-lite (0 lượt gọi non-lite),
       và khi 3.5-flash-lite bão 503 vẫn trượt nhanh sang gemini-3.1-flash-lite (không quét hết mọi key).
    5) Hot-reload sync_config bật prioritize_primary_model_rpd=True xóa sạch outage/slow cũ của Hydrogen.
    """
    from types import SimpleNamespace
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError

    vclock = {"t": 1_702_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug61Gate_{i:04d}" for i in range(1, 9)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    class Err429Daily(Exception):
        status_code = 429

    # 1. Bước judge luôn dùng *-lite dù non-lite còn đầy RPD, và 503 trượt ngay sang 3.1-flash-lite sau 1 lần (BUG-070)
    judge_calls: list[str] = []

    def judge_35_503_31_ok(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        judge_calls.append(model_name)
        if model_name == "gemini-3.5-flash-lite":
            vclock["t"] += 2.0
            raise Err503("503 high demand")
        return '{"relevance": 5, "coherence": 5, "consistency": 5, "fluency": 5, "issues": [], "summary": "ok"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", judge_35_503_31_ok)
    r_judge = client.generate_json(step="judge", system="s", prompt="p_judge_61", schema={})
    assert r_judge.model == "gemini-3.1-flash-lite"
    assert judge_calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert all("lite" in m for m in judge_calls)

    # 2. Khóa cạn RPD Hydrogen & 3.8-flash và 7/8 key của 3.6-flash (chỉ còn đúng 1 key cuối keys[-1] trên 3.6-flash)
    client.unlock_quota()
    for k in keys:
        client._mark_exhausted(k, "gemini-4-hydrogen", reason="local_ok_rpd")
        client._mark_exhausted(k, "gemini-3.8-flash", reason="local_ok_rpd")
    for k in keys[:-1]:
        client._mark_exhausted(k, "gemini-3.6-flash", reason="local_ok_rpd")

    assert client._ordered_models_for_call("abstract") == [
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"
    ]

    # 2a. Key cuối của 3.6-flash bị 503 -> vẫn KHÔNG được nhảy xuống *-lite (và kích hoạt hạ nhiệt 180s cho 3.6-flash)!
    calls_last: list[str] = []

    def last_36_503(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls_last.append(model_name)
        if model_name == "gemini-3.6-flash":
            raise Err503("503 high demand")
        return '{"ok": "MUST_NOT_CALL_LITE"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", last_36_503)
    with pytest.raises(LLMError):
        client.generate_json(step="abstract", system="s", prompt="p_last36_503", schema={})
    assert calls_last == ["gemini-3.6-flash"]

    # 2b. Sau khi hết hạ nhiệt 180s (BUG-070), key cuối của 3.6-flash chạm 429 daily quota (cạn RPD NGAY GIỮA LƯỢT GỌI)
    #     -> mở khóa *-lite ngay trong cùng lượt!
    vclock["t"] += 200.0
    calls_mid: list[str] = []

    def last_36_exhausts_mid_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls_mid.append(model_name)
        if model_name == "gemini-3.6-flash":
            raise Err429Daily("429 RESOURCE_EXHAUSTED: limit: 0 requests per day ('quota_limit_value': '0')")
        return '{"ok": "unlocked_lite_mid_call"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", last_36_exhausts_mid_call)
    r_mid = client.generate_json(step="abstract", system="s", prompt="p_mid_unlock", schema={})
    assert r_mid.model == "gemini-3.5-flash-lite"
    assert r_mid.data == {"ok": "unlocked_lite_mid_call"}
    assert calls_mid == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]

    # 3. Từ giờ trở đi mọi non-lite đã cạn -> label/extract/abstract chạy mượt thẳng sang *-lite
    assert "gemini-3.5-flash-lite" in client._ordered_models_for_call("label")
    calls_after: list[str] = []
    monkeypatch.setattr(
        client,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (calls_after.append(m), ('{"ok": "lite_after"}', {}, "completed"))[1],
    )
    r_after = client.generate_json(step="label", system="s", prompt="p_after_exh", schema={})
    assert r_after.model == "gemini-3.5-flash-lite"
    assert calls_after == ["gemini-3.5-flash-lite"]

    # 4. Hot-reload sync_config chuyển prioritize_primary_model_rpd False -> True xóa sạch outage/slow cũ của Hydrogen
    cfg_hr = load_config()
    cfg_hr["paths"] = {"work": str(tmp_path / "work_hr")}
    cfg_hr["gemini"]["prioritize_primary_model_rpd"] = False
    c_hr = GeminiClient(cfg_hr, keys[:3])
    c_hr._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 300.0
    c_hr._model_recovering.add("gemini-4-hydrogen")
    c_hr._step_slow_model_until[("gemini-4-hydrogen", "label")] = vclock["t"] + 300.0
    cfg_hr["gemini"]["prioritize_primary_model_rpd"] = True
    c_hr.sync_config(cfg_hr)
    assert "gemini-4-hydrogen" not in c_hr._model_outage_until
    assert "gemini-4-hydrogen" not in c_hr._model_recovering
    assert ("gemini-4-hydrogen", "label") not in c_hr._step_slow_model_until


def test_bug_065_sticky_key_drains_first_key_and_no_hop_on_transient(tmp_path, monkeypatch):
    """BUG-065 (1):
    - Ở chế độ `key_selection_strategy='sticky'`, mọi lượt gọi OK bám chặt Key #1 (không xoay vòng sang Key #2/#3).
    - Với `hop_key_on_transient=False`, gặp 503 hoặc 429 QPS tuyệt đối KHÔNG nhảy sang Key #2:
      thử lại tối đa max_retries lần trên chính Key #1 rồi tạm hạ model dự phòng trên CÙNG Key #1.
    """
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaStickyKey_0001", "AIzaStickyKey_0002", "AIzaStickyKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_retries"] = 2
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    seen_calls: list[tuple[str, str]] = []
    mode = {"val": "ok"}

    class Err503(Exception):
        status_code = 503

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        seen_calls.append((model_name, cur_k))
        if mode["val"] == "503_h" and model_name == "gemini-4-hydrogen":
            raise Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 1. 4 lượt gọi OK liên tiếp đều phải bám duy nhất Key #1
    for i in range(4):
        r = client.generate_json(step="abstract", system="s", prompt=f"p{i}", schema={})
        assert r.model == "gemini-4-hydrogen"
    assert len(seen_calls) == 4
    assert {k for _, k in seen_calls} == {keys[0]}

    # 2. Gặp 503 trên gemini-4-hydrogen -> thử lại đúng 2 lần trên Key #1 rồi rơi sang gemini-3.8-flash CŨNG trên Key #1
    seen_calls.clear()
    mode["val"] = "503_h"
    r2 = client.generate_json(step="abstract", system="s", prompt="p_503", schema={})
    assert r2.model == "gemini-3.8-flash"
    assert {k for _, k in seen_calls} == {keys[0]}
    assert seen_calls == [
        ("gemini-4-hydrogen", keys[0]),
        ("gemini-4-hydrogen", keys[0]),
        ("gemini-3.8-flash", keys[0]),
    ]


def test_bug_065_rpd_soft_cap_stops_at_19_non_lite_and_490_lite(tmp_path, monkeypatch):
    """BUG-065 (2) (đã cập nhật bỏ ngưỡng mềm theo yêu cầu): mặc định `rpd_soft_cap_margin` = 0
    để dừng ở đúng 100% quota (`20/20` OK cho non-lite và `500/500` OK cho lite) rồi chuyển sang Key #2;
    khi người dùng cấu hình margin > 0 vẫn trừ đúng đệm an toàn."""
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaSoftCap_0001", "AIzaSoftCap_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0

    client = GeminiClient(cfg, keys)
    assert client._effective_rpd_stop_limit("gemini-4-hydrogen") == 20
    assert client._effective_rpd_stop_limit("gemini-3.8-flash") == 20
    assert client._effective_rpd_stop_limit("gemini-3.5-flash-lite") == 500
    assert client._effective_rpd_stop_limit("gemini-3.1-flash-lite") == 500

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    used_keys: list[str] = []

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        used_keys.append(getattr(c_ref, "_tls_call_key").value)
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    for i in range(21):
        client.generate_json(step="abstract", system="s", prompt=f"doc{i}", schema={})

    # Đủ 20 lượt đầu dùng Key #1 rồi khóa local_ok_rpd; lượt thứ 21 chuyển sạch sang Key #2
    assert used_keys[:20] == [keys[0]] * 20
    assert used_keys[20] == keys[1]
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "local_ok_rpd"

    # Nếu người dùng vẫn chủ động cấu hình margin > 0 trong config thì vẫn tôn trọng
    cfg_custom = load_config()
    cfg_custom["paths"] = {"work": str(tmp_path / "work_custom")}
    cfg_custom["gemini"]["rpd_soft_cap_margin"] = {"default_non_lite": 1, "default_lite": 10}
    client_custom = GeminiClient(cfg_custom, keys)
    assert client_custom._effective_rpd_stop_limit("gemini-4-hydrogen") == 19
    assert client_custom._effective_rpd_stop_limit("gemini-3.5-flash-lite") == 490


def test_bug_065_anti_sweep_trips_and_aborts_batch_on_two_keys(tmp_path, monkeypatch):
    """BUG-065 (3): Cầu dao Anti-Sweep ngắt ngay khi >= 2 key khác nhau bị 429_zero_quota trong cùng cửa sổ,
    bảo vệ tuyệt đối Key #3, dừng ngay toàn bộ BatchManager (0 auto-retry), và hỗ trợ reset qua API."""
    import shutil
    import time as _t
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAntiSweepError
    from tomtat.services.batch_service import BatchManager
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaSweep_0001", "AIzaSweep_0002", "AIzaSweep_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 2

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class ErrZeroQ(Exception):
        status_code = 429

    touched: list[str] = []

    def fake_zero_q(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        k = getattr(c_ref, "_tls_call_key").value
        touched.append(k)
        raise ErrZeroQ(
            "Quota exceeded for quota metric 'API requests' and limit 'Request limit per minute for a region' "
            "'quota_limit_value': '0'"
        )

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_zero_q)

    with pytest.raises(LLMAntiSweepError):
        client.generate_json(step="label_extract", system="s", prompt="p", schema={})

    # Key #3 tuyệt đối không bị chạm tới!
    assert touched == [keys[0], keys[1]]
    assert keys[2] not in touched
    st_as = client.get_anti_sweep_status()
    assert st_as["tripped"] is True
    assert st_as["affected_keys_count"] == 2

    # BatchManager bắt LLMAntiSweepError -> dừng ngay toàn bộ batch (không chạy file 2, không auto-retry)
    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    shutil.copy(fixture, inp_dir / "M65001.docx")
    shutil.copy(fixture, inp_dir / "M65002.docx")

    mgr = BatchManager(cfg, client_factory=lambda c, force_mock=False: client)
    mgr.start(["M65001", "M65002"], concurrency=1, use_mock=False)
    deadline = _t.monotonic() + 10.0
    while _t.monotonic() < deadline and mgr.status().get("active"):
        _t.sleep(0.05)
    assert mgr.status().get("active") is False
    assert mgr.stop_requested is True
    assert mgr.retry_round == 0
    assert "M65001" in mgr.errors
    assert "Anti-Sweep" in mgr.errors["M65001"]

    # Reset qua API /api/rpd/reset-anti-sweep
    monkeypatch.setattr("tomtat.services.batch_service._CACHED_CLIENT", client)
    monkeypatch.setattr("tomtat.services.batch_service._CACHED_KEYS", list(keys))
    app = create_app(cfg, mock=False)
    tc = app.test_client()
    r_rst = tc.post("/api/rpd/reset-anti-sweep", json={})
    assert r_rst.status_code == 200
    assert client.get_anti_sweep_status()["tripped"] is False


def test_bug_065_persistent_zero_quota_quarantines_after_two_cycles(tmp_path, monkeypatch):
    """BUG-065 (4): Key bị 429_zero_quota trên >= 2 chu kỳ ngày khác nhau tự động được đưa vào disabled_keys.json."""
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import _load_disabled_keys

    cur_day = {"d": "2026-11-22"}
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cur_day["d"])
    keys = ["AIzaPersistZQ_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["persistent_zero_quota_cycles"] = 2
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0

    client = GeminiClient(cfg, keys)
    with client._key_lock:
        client._quarantine_zero_quota_key_unlocked(keys[0], "gemini-4-hydrogen", "quota_limit_value=0 day 1")
    assert keys[0] not in _load_disabled_keys(tmp_path / "work")

    # Chu kỳ ngày thứ 2 tiếp tục bị zero_quota -> tự cách ly bền vững!
    cur_day["d"] = "2026-11-23"
    with client._key_lock:
        client._quarantine_zero_quota_key_unlocked(keys[0], "gemini-4-hydrogen", "quota_limit_value=0 day 2")
    dis = _load_disabled_keys(tmp_path / "work")
    assert keys[0] in dis
    assert dis[keys[0]]["kind"] == "persistent_zero_quota"


def test_bug_065_combined_label_extract_and_config_ui_contract(tmp_path):
    """BUG-065 (5):
    - `process_file` với `combine_label_extract=True` và `judge.enabled=False` chỉ gọi 2 lượt AI
      (`label_extract` + `abstract`) thay vì 4, giữ nguyên đầy đủ dữ liệu nhãn & trích chọn.
    - Xác nhận hợp đồng `config.yaml`, `get_key_rpd_details` và `modals.js`.
    """
    import shutil
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import MockClient, get_key_rpd_details
    from tomtat.pipeline import process_file

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert raw_cfg["combine_label_extract"] is True
    assert raw_cfg["parallel_label_extract"] is False
    assert raw_cfg["batch_auto_retries"] == 1
    assert raw_cfg["judge"]["enabled"] is False
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False
    assert g_raw["rpd_soft_cap_margin"] == {"default_non_lite": 0, "default_lite": 0}
    assert g_raw["anti_sweep_zero_quota_threshold"] == 2
    assert g_raw["persistent_zero_quota_cycles"] == 2
    assert g_raw["max_errors_per_call"] == 6

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(PROJECT_ROOT / "samples" / "M54629.docx", inp)

    mock_client = MockClient(cfg)
    out = process_file(inp, cfg, mock_client, force=True)
    assert out["state"]["status"] == "da_co_nhap"
    assert mock_client.calls == ["label_extract", "abstract"]
    assert out["state"]["label"]["value"]
    assert out["state"]["extract"]["text"]
    assert out["state"]["abstract"]["text"]
    assert out["state"]["judge"] is None

    # Cảnh báo quá nhiều key (> 3) trong get_key_rpd_details + hợp đồng modals.js
    details = get_key_rpd_details(cfg, api_keys=[f"AIzaTooMany_{i:04d}" for i in range(1, 6)])
    assert details["safety_mode"] == "sticky"
    assert details["too_many_keys_warning"] is True
    assert "anti_sweep" in details
    modals_js = read_frontend_source("modals")
    assert "/api/rpd/reset-anti-sweep" in modals_js
    assert "too_many_keys_warning" in modals_js


def test_bug_066_explicit_daily_rpd_429_exhausts_immediately_without_three_strikes(tmp_path, monkeypatch):
    """BUG-066: Lỗi 429 hết RPD ngày (vd 'limit: 20 requests per day on Free Tier') phải khóa NGAY cặp (key, model)
    ở lần đầu tiên (bỏ cơ chế chờ 3 lần), không gọi lại key đó trên model đó nữa (kể cả sau restart),
    và không đặt cooldown lây sang model fallback khác của cùng key."""
    import json
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBug66Key_0001", "AIzaBug66Key_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    client_map = {}

    def fake_get(k):
        return client_map.setdefault(k, object())

    class RateLimitError(Exception):
        status_code = 429

    calls: list[tuple[str, str]] = []
    exact_err = (
        "Error code: 429 - {'error': {'message': "
        "'Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier). "
        "Please retry in 11h51m46s or upgrade your tier at https://ai.dev/rate-limit.', "
        "'code': 'too_many_requests'}}"
    )

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        calls.append((model_name, k))
        if model_name == "gemini-4-hydrogen" and k == keys[0]:
            raise RateLimitError(exact_err)
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    log_dir = tmp_path / "work" / "S66" / "logs"
    res = client.generate_json(step="abstract", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-4-hydrogen"
    # Key #1 chỉ bị gọi ĐÚNG 1 lần trên gemini-4-hydrogen rồi chuyển sang Key #2 thành công
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-4-hydrogen", keys[1])]
    # Key #1 bị khóa NGAY LẬP TỨC trên gemini-4-hydrogen với reason=429_daily, không cần chờ 3 lần
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "429_daily"
    assert (keys[0], "gemini-4-hydrogen") not in client._idle_429_strikes
    assert (keys[0], "gemini-4-hydrogen") not in client._pair_cooldown
    # Không làm ảnh hưởng model fallback khác của Key #1 và không đặt key-wide cooldown
    assert (keys[0], "gemini-3.8-flash") not in client._exhausted
    assert client._key_cooldown.get(keys[0], 0.0) == 0.0

    # Log ghi nhận mark_exhausted_rpd ngay ở lần lỗi đầu tiên
    log_items = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    err_logs = [d for d in log_items if d.get("status") == "error"]
    assert len(err_logs) == 1
    assert err_logs[0]["action"] == "mark_exhausted_rpd"
    assert err_logs[0]["strikes_429"] == 1

    # Gọi thêm lần nữa & sau khi reload client từ đĩa -> tuyệt đối không gọi lại (key_1, gemini-4-hydrogen)
    calls.clear()
    client_reloaded = GeminiClient(cfg, keys)
    monkeypatch.setattr(client_reloaded, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client_reloaded, "_call_once", fake_call_once)
    client_reloaded._model_cursor["gemini-4-hydrogen"] = 0
    res2 = client_reloaded.generate_json(step="abstract", system="sys", prompt="p2", schema={})
    assert res2.model == "gemini-4-hydrogen"
    assert calls == [("gemini-4-hydrogen", keys[1])]


def test_bug_067_streaming_assembles_text_ignores_thoughts_uses_idle_httpx_timeout(tmp_path, monkeypatch):
    """BUG-067: Khi use_streaming=True, interactions.create được gọi với stream=True và
    httpx.Timeout(read=stream_idle_timeout_s); đọc từng chunk SSE (bỏ qua thought delta, ghép text delta,
    lấy usage/status từ interaction.completed), đóng stream sạch và tôn trọng hủy giữa chừng."""
    import threading
    import pytest
    try:
        import httpx2 as _httpx_mod
    except ImportError:
        import httpx as _httpx_mod
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMCancelledError, bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["use_streaming"] = True
    cfg["gemini"]["stream_idle_timeout_s"] = 300
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0

    keys = ["AIzaBug67_Stream_0001"]
    client = GeminiClient(cfg, keys)

    captured_kwargs = []
    closed_flags = []

    class FakeSSEStream:
        def __init__(self, events):
            self._events = list(events)

        def __iter__(self):
            return iter(self._events)

        def close(self):
            closed_flags.append(True)

    usage_obj = SimpleNamespace(
        total_input_tokens=100,
        total_output_tokens=20,
        total_thought_tokens=500,
        total_cached_tokens=0,
        total_tokens=620,
    )
    events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="i1", status="in_progress")),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="thought", thought="thinking...")),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text='{"ok": ')),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="true}")),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="i1", status="completed", usage=usage_obj),
        ),
    ]

    class FakeInteractions:
        def create(self, *, stream=False, timeout=None, **kwargs):
            captured_kwargs.append({"stream": stream, "timeout": timeout, **kwargs})
            return FakeSSEStream(events)

    fake_sdk = SimpleNamespace(interactions=FakeInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sdk)

    res = client.generate_json(step="abstract", system="sys", prompt="prompt", schema={})
    assert res.data == {"ok": True}
    assert res.usage["total_thought_tokens"] == 500
    assert res.usage["total_tokens"] == 620
    assert closed_flags == [True]
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["stream"] is True
    assert captured_kwargs[0]["store"] is False
    assert isinstance(captured_kwargs[0]["timeout"], _httpx_mod.Timeout)
    assert captured_kwargs[0]["timeout"].read == 300.0

    # Hủy giữa luồng SSE phải dừng ngay và đóng stream
    cancel_ev = threading.Event()
    cancel_ev.set()
    with bind_cancel_event(cancel_ev):
        with pytest.raises(LLMCancelledError):
            client.generate_json(step="abstract", system="sys", prompt="prompt2", schema={})


def test_bug_067_dead_stream_timeout_opens_circuit_breaker_and_config_contract(tmp_path, monkeypatch):
    """BUG-067:
    - Hợp đồng config.yaml: use_streaming=True, stream_idle_timeout_s=300,
      prioritize_primary_model_rpd=False, reserve_lite_until_non_lite_exhausted=True,
      workers=2, max_workers=3, key_selection_strategy='sticky', hop_key_on_transient=False.
    - Khi một lượt stream im bặt quá 300s (APITimeoutError thật), phải mở mạch ngắt outage
      ngay ở lần đầu (không chờ retry lần 2 trên model đang chết) và các lượt sau nhảy thẳng
      sang model non-lite khỏe kế tiếp (3.6-flash), tuyệt đối không rớt xuống *-lite.
    """
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert g_raw["use_streaming"] is True
    assert g_raw["stream_idle_timeout_s"] == 300
    assert g_raw["prioritize_primary_model_rpd"] is False
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["backoff_base_s"] = 0.1
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180

    keys = ["AIzaBug67_Dead_0001", "AIzaBug67_Dead_0002"]
    client = GeminiClient(cfg, keys)

    calls = []

    class APITimeoutError(Exception):
        pass

    class FakeSSEStream:
        def __init__(self, text):
            self._text = text

        def __iter__(self):
            yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text=self._text))
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="ok1", status="completed", usage=None),
            )

        def close(self):
            pass

    class FakeInteractions:
        def create(self, *, stream=False, timeout=None, **kwargs):
            m = kwargs["model"]
            calls.append((m, stream))
            if m == "gemini-3.8-flash":
                raise APITimeoutError("Request timed out. This is a client-side timeout.")
            return FakeSSEStream('{"style": "bao-chi", "ids": [1]}')

    fake_sdk = SimpleNamespace(interactions=FakeInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sdk)

    # Lượt 1: 3.8-flash chết stream -> trượt NGAY sau đúng 1 lần timeout sang 3.6-flash (không retry lần 2 trên 3.8-flash!)
    res1 = client.generate_json(step="label_extract", system="sys", prompt="doc 1", schema={})
    assert res1.model == "gemini-3.6-flash"
    assert calls == [("gemini-3.8-flash", True), ("gemini-3.6-flash", True)]
    assert "gemini-3.8-flash" in client._model_outage_until

    # Lượt 2: vì 3.8-flash đang trong mạch ngắt outage -> nhảy thẳng sang 3.6-flash ngay lập tức (0 lần gọi 3.8-flash)
    calls.clear()
    res2 = client.generate_json(step="label_extract", system="sys", prompt="doc 2", schema={})
    assert res2.model == "gemini-3.6-flash"
    assert calls == [("gemini-3.6-flash", True)]


def test_bug_070_503_fail_fast_single_attempt_escalating_cooldown_and_conn_error_separation(tmp_path, monkeypatch):
    """BUG-070 (1):
    - Mặc định config.yaml: model_outage_threshold=1, max_503_retries_per_model=1,
      model_outage_cooldown_s=180, model_outage_max_cooldown_s=900,
      all_outage_inline_wait_s=45, allow_lite_on_all_non_lite_outage=False.
    - 1 lần 503 trên gemini-4-hydrogen (sticky key) lập tức trượt sang gemini-3.8-flash
      (chỉ tốn ĐÚNG 1 RPD, không đốt 2-3 lần) và mở mạch ngắt 180s.
    - Các lượt tiếp theo trong thời gian hạ nhiệt bỏ qua 4-hydrogen (0 RPD thừa).
    - Chuỗi probe half-open liên tiếp dính 503 leo thang 180s -> 360s -> 720s -> 900s (mỗi lần 1 probe),
      và reset sạch strikes về 0 ngay khi 4-hydrogen trả 200 OK.
    - Lỗi kết nối cục bộ ConnectionError (0 RPD) KHÔNG mở mạch ngắt 3 phút cho model.
    """
    from types import SimpleNamespace
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert int(g_raw["max_503_retries_per_model"]) == 1
    assert int(g_raw["model_outage_threshold"]) == 1
    assert float(g_raw["model_outage_cooldown_s"]) == 180.0
    assert float(g_raw["model_outage_max_cooldown_s"]) == 900.0
    assert float(g_raw["all_outage_inline_wait_s"]) == 45.0
    assert g_raw["allow_lite_on_all_non_lite_outage"] is False
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False

    vclock = {"t": 1_702_000_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug70Key_{i:04d}" for i in range(1, 16)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[tuple[str, str]] = []
    mode = {"h": "503", "conn_once": False}

    def fake_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            if mode["conn_once"]:
                mode["conn_once"] = False
                raise ConnectionError("Local connection reset by peer")
            if mode["h"] == "503":
                vclock["t"] += 0.6
                raise Err503("Error code: 503 - {'error': {'message': 'gemini-4-hydrogen is currently experiencing high demand', 'code': 'service_unavailable'}}")
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call)

    # 1. Đợt 1: 1 lần 503 trên 4-hydrogen -> trượt NGAY sang 3.8-flash trên CÙNG Key #1 và mở mạch 180s
    r1 = client.generate_json(step="abstract", system="s", prompt="p1", schema={})
    assert r1.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 1
    cd1 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= cd1 <= 181.0

    # 2. Trong lúc 4-hydrogen đang hạ nhiệt -> bỏ qua hẳn 4-hydrogen (0 RPD thừa)
    calls.clear()
    vclock["t"] += 30.0
    r_mid = client.generate_json(step="abstract", system="s", prompt="p_mid", schema={})
    assert r_mid.model == "gemini-3.8-flash"
    assert calls == [("gemini-3.8-flash", keys[0])]

    # 3. Hết 180s -> probe 2 vẫn 503 -> chỉ tốn ĐÚNG 1 RPD -> leo thang 360s
    calls.clear()
    vclock["t"] += 155.0
    r2 = client.generate_json(step="abstract", system="s", prompt="p2", schema={})
    assert r2.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 2
    cd2 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 355.0 <= cd2 <= 361.0

    # 4. Hết 360s -> probe 3 vẫn 503 -> leo thang 720s
    calls.clear()
    vclock["t"] += 365.0
    r3 = client.generate_json(step="abstract", system="s", prompt="p3", schema={})
    assert r3.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 3
    cd3 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 715.0 <= cd3 <= 721.0

    # 5. Hết 720s -> probe 4 vẫn 503 -> chạm trần 900s (15 phút)
    calls.clear()
    vclock["t"] += 725.0
    r4 = client.generate_json(step="abstract", system="s", prompt="p4", schema={})
    assert r4.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 4
    cd4 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 895.0 <= cd4 <= 901.0

    # 6. Hết 900s -> 4-hydrogen khỏe lại (200 OK) -> reset strikes = 0 và dùng lại bình thường
    calls.clear()
    vclock["t"] += 905.0
    mode["h"] = "ok"
    r_ok = client.generate_json(step="abstract", system="s", prompt="p_ok", schema={})
    assert r_ok.model == "gemini-4-hydrogen"
    assert client._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0
    assert "gemini-4-hydrogen" not in client._model_outage_until

    # 7. Lỗi kết nối cục bộ ConnectionError (0 RPD) -> retry sạch trên 4-hydrogen, KHÔNG mở outage 3 phút
    calls.clear()
    mode["conn_once"] = True
    r_conn = client.generate_json(step="abstract", system="s", prompt="p_conn", schema={})
    assert r_conn.model == "gemini-4-hydrogen"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-4-hydrogen", keys[0])]
    assert "gemini-4-hydrogen" not in client._model_outage_until


def test_bug_070_all_models_outage_blocks_blind_calls_persists_restart_and_optional_lite(tmp_path, monkeypatch):
    """BUG-070 (2):
    - Tái hiện chính xác kịch bản log 02:58:38: cả 3 model non-lite (4-hydrogen, 3.8-flash, 3.6-flash)
      đều dính 503 khi reserve_lite_until_non_lite_exhausted=True & allow_lite_on_all_non_lite_outage=False:
      * Lượt 1 chỉ tốn đúng 1 + 1 + 1 = 3 RPD (không bao giờ thử lại lần 2 trên model đang 503, không rớt *-lite)
        và ném LLMAllModelsOutageError kèm retry_after_s ~ 180s.
      * Lượt 2 gọi ngay sau đó tốn ĐÚNG 0 request (chặn tuyệt đối bắn mù vào model đang outage).
      * Khi khởi tạo GeminiClient mới (mô phỏng restart server), trạng thái model_outages được khôi phục
        từ quota_exhausted.json -> vẫn 0 request mù; unlock_quota(model='gemini-3.6-flash') xóa đúng outage của 3.6-flash.
      * Khi còn <= all_outage_inline_wait_s (45s), hệ thống chờ gọn rồi thả đúng 1 probe.
      * Khi bật allow_lite_on_all_non_lite_outage=True, tạm mượn gemini-3.5-flash-lite trong lúc cả 3 non-lite outage.
    """
    from types import SimpleNamespace
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError

    vclock = {"t": 1_702_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBug70AllOut_0001", "AIzaBug70AllOut_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[str] = []
    healthy_models: set[str] = set()

    def fake_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls.append(model_name)
        if model_name in healthy_models:
            return '{"ok": true}', {}, "completed"
        raise Err503(f"Error code: 503 - {model_name} is currently experiencing high demand")

    monkeypatch.setattr(client, "_call_once", fake_call)

    # 1. Cả 3 non-lite cùng 503 -> chỉ tốn ĐÚNG 1+1+1=3 RPD (không retry lần 2, không rớt *-lite)
    with pytest.raises(LLMAllModelsOutageError) as exc1:
        client.generate_json(step="abstract", system="s", prompt="p_all_out_1", schema={})
    assert calls == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    assert 170.0 <= exc1.value.retry_after_s <= 185.0
    assert set(exc1.value.outage_models) == {"gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"}

    # 2. Lượt 2 sau 10s -> ĐÚNG 0 request gửi ra Google (chặn tuyệt đối bắn mù vào model đang outage)
    calls.clear()
    vclock["t"] += 10.0
    with pytest.raises(LLMAllModelsOutageError) as exc2:
        client.generate_json(step="abstract", system="s", prompt="p_all_out_2", schema={})
    assert calls == []
    assert 160.0 <= exc2.value.retry_after_s <= 175.0

    # 3. Restart server (tạo GeminiClient mới từ quota_exhausted.json) -> vẫn nhớ cả 3 model đang outage (0 request!)
    reloaded = GeminiClient(cfg, keys)
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(reloaded, "_call_once", fake_call)
    with pytest.raises(LLMAllModelsOutageError):
        reloaded.generate_json(step="abstract", system="s", prompt="p_after_restart", schema={})
    assert calls == []

    # 4. Mở khóa riêng gemini-3.6-flash qua unlock_quota(model=...) -> chạy ngay được 3.6-flash
    healthy_models.add("gemini-3.6-flash")
    assert reloaded.unlock_quota(key=None, model="gemini-3.6-flash") >= 1
    r_36 = reloaded.generate_json(step="abstract", system="s", prompt="p_unlock_36", schema={})
    assert r_36.model == "gemini-3.6-flash"
    assert calls == ["gemini-3.6-flash"]

    # 5. Khi tất cả 3 model chỉ còn <= 25s (<= all_outage_inline_wait_s=45s) -> ngủ chờ gọn rồi thả đúng 1 probe
    calls.clear()
    reloaded._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 25.0
    reloaded._model_outage_until["gemini-3.8-flash"] = vclock["t"] + 40.0
    reloaded._model_outage_until["gemini-3.6-flash"] = vclock["t"] + 40.0
    reloaded._model_recovering.add("gemini-4-hydrogen")
    healthy_models.add("gemini-4-hydrogen")
    r_inline = reloaded.generate_json(step="abstract", system="s", prompt="p_inline_wait", schema={})
    assert r_inline.model == "gemini-4-hydrogen"
    assert calls == ["gemini-4-hydrogen"]

    # 6. Tùy chọn allow_lite_on_all_non_lite_outage=True -> tạm mượn 3.5-flash-lite khi cả 3 non-lite đang outage
    calls.clear()
    healthy_models.clear()
    healthy_models.add("gemini-3.5-flash-lite")
    cfg_lite = load_config()
    cfg_lite["paths"] = {"work": str(tmp_path / "work_opt_lite")}
    cfg_lite["gemini"]["min_interval_s"] = 0.0
    cfg_lite["gemini"]["rpm_limits"] = {}
    cfg_lite["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_lite["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg_lite["gemini"]["allow_lite_on_all_non_lite_outage"] = True
    c_lite = GeminiClient(cfg_lite, keys)
    monkeypatch.setattr(c_lite, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c_lite, "_call_once", fake_call)
    r_lite = c_lite.generate_json(step="abstract", system="s", prompt="p_opt_lite", schema={})
    assert r_lite.model == "gemini-3.5-flash-lite"
    assert calls == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]


def test_bug_070_rerun_cooldown_batch_outage_pause_and_ui_contract(tmp_path, monkeypatch):
    """BUG-070 (3):
    - `api_rerun` không tự retry 0ms khi dính LLMAllModelsOutageError (tránh nhân đôi RPD 503),
      và tôn trọng `batch_retry_cooldown_s` khi retry lỗi tạm thời khác trên client có backoff_max > 0.5.
    - `BatchManager` tạm nghỉ thả file khi gặp `all_models_outage`, xuất `outage_pause_remaining_s`
      trong `status()`, và hoàn tất 100% file sau khi hết tạm nghỉ.
    - `get_key_rpd_details` trả về `model_outages` + trạng thái `in_outage` từng model; hợp đồng
      `modals.js` / `batch.js` / `app.css` hiển thị rõ trạng thái tạm nghỉ bão 503.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError, MockClient, get_key_rpd_details
    from tomtat.services.batch_service import BatchManager
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug70UI_0001", "AIzaBug70UI_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.05
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    shutil.copy(fixture, inp_dir / "M70001.docx")
    shutil.copy(fixture, inp_dir / "M70002.docx")

    # 1. api_rerun gặp LLMAllModelsOutageError -> KHÔNG auto-retry ngay lập tức (chỉ gọi đúng 1 lần!)
    rerun_calls = {"n": 0}

    class AlwaysAllOutageClient(MockClient):
        backoff_max = 10.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            rerun_calls["n"] += 1
            raise LLMAllModelsOutageError(
                "Toàn bộ model đang tạm nghỉ bão 503",
                retry_after_s=180.0,
                outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
            )

    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: AlwaysAllOutageClient(cfg))
    tc = app.test_client()
    r_err = tc.post("/api/file/M70001/rerun", json={"step": "all", "mock": False, "ignore_mismatch": True})
    assert r_err.status_code == 400
    assert rerun_calls["n"] == 1  # Không auto-retry 0ms!

    # 2. BatchManager gặp LLMAllModelsOutageError ở file 1 -> tạm nghỉ bão 503 rồi chạy tiếp hoàn tất cả 2 file
    batch_state = {"tripped": False, "saw_pause": False}

    class OneTimeOutageBatchClient(MockClient):
        backoff_max = 0.0  # để pause ngắn (<= 0.2s) trong unit test

        def generate_json(self, step, system, prompt, schema, **kwargs):
            if not batch_state["tripped"]:
                batch_state["tripped"] = True
                raise LLMAllModelsOutageError(
                    "Toàn bộ model đang tạm nghỉ bão 503",
                    retry_after_s=0.18,
                    outage_models=["gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    mgr = BatchManager(cfg, client_factory=lambda c, force_mock=False: OneTimeOutageBatchClient(cfg))
    mgr.start(["M70001", "M70002"], concurrency=1, use_mock=False)
    deadline = _t.monotonic() + 10.0
    while _t.monotonic() < deadline and mgr.status().get("active"):
        st_now = mgr.status()
        if st_now.get("outage_pause_remaining_s", 0) > 0 or mgr._outage_pause_until > _t.time():
            batch_state["saw_pause"] = True
        _t.sleep(0.02)
    final_st = mgr.status()
    assert final_st["active"] is False
    assert final_st["done_count"] == 2
    assert final_st["err_count"] == 0
    assert batch_state["saw_pause"] is True

    # 3. get_key_rpd_details & hợp đồng UI (modals.js, batch.js, app.css)
    live_cli = GeminiClient(cfg, keys)
    live_cli._model_outage_until["gemini-4-hydrogen"] = _t.time() + 150.0
    live_cli._model_outage_strikes["gemini-4-hydrogen"] = 2
    details = get_key_rpd_details(cfg, api_keys=keys, live_client=live_cli)
    assert any(mo["model"] == "gemini-4-hydrogen" and mo["strikes"] == 2 and mo["remaining_s"] > 0 for mo in details["model_outages"])
    h_row = next(m for m in details["models"] if m["model"] == "gemini-4-hydrogen")
    assert h_row["in_outage"] is True and h_row["outage_strikes"] == 2

    modals_js = read_frontend_source("modals")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    app_css = read_frontend_source("css")
    assert "rpd-outage-pill" in modals_js and "data-clear-outage-model" in modals_js
    assert "outage_pause_remaining_s" in batch_js
    assert ".rpd-outage-pill" in app_css


def test_bug_071_background_streaming_reconnects_last_event_id_past_600s_and_cleans_up(tmp_path, monkeypatch):
    """BUG-071 (1):
    - Hợp đồng config.yaml: ưu tiên 4-hydrogen -> 3.8-flash -> 3.6-flash, giữ thinking_level=medium,
      bật background_execution='auto' với background_models=['gemini-4-hydrogen', 'gemini-3.8-flash'],
      background_min_wait_s=900, background_queue_timeout_s=300, use_streaming=True.
    - gemini-3.8-flash chạy Background Streaming (background=True, store=True, stream=True,
      thinking_summaries='auto', timeout_s=900.0); khi SSE gặp proxy deadline_exceeded sau 600s
      nhưng tác vụ nền trên server vẫn in_progress, phải nối lại bằng interactions.get(stream=True,
      last_event_id=...), ghép trọn JSON không trùng lặp, ghi tiến độ vào log và gọi delete (không cancel).
    - gemini-3.6-flash và *-lite giữ tiền cảnh (store=False, không background=True, không thinking_summaries).
    - Nếu model báo HTTP 400 không hỗ trợ background -> tự lùi êm về tiền cảnh stream=True, store=False;
      nếu báo 400 không hỗ trợ thinking_summaries -> tự thử lại bỏ thinking_summaries.
    """
    import json
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["model"] == "gemini-4-hydrogen"
    assert g_raw["fallback_models"].index("gemini-3.8-flash") < g_raw["fallback_models"].index("gemini-3.6-flash")
    assert g_raw["model_by_step"]["label_extract"] == "gemini-3.8-flash"
    assert g_raw["thinking_level"]["label_extract"] == "medium"
    assert g_raw["thinking_level"]["abstract"] == "medium"
    assert g_raw["use_streaming"] is True
    assert g_raw["background_execution"] == "never"  # BUG-076: mặc định chạy tiền cảnh cho mọi model; năng lực Background Streaming vẫn giữ nguyên khi bật auto
    assert g_raw["background_models"] == []
    assert g_raw["background_min_wait_s"] == 900
    assert g_raw["background_queue_timeout_s"] == 300

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, ["AIzaBug71_BGStream_0001"])
    log_dir = tmp_path / "logs"

    create_calls = []
    get_calls = []
    cancelled_ids = []
    deleted_ids = []
    closed_streams = []

    class FakeSSEStream:
        def __init__(self, events, name):
            self._events = list(events)
            self._name = name

        def __iter__(self):
            return iter(self._events)

        def close(self):
            closed_streams.append(self._name)

    usage_obj = SimpleNamespace(
        total_input_tokens=10121,
        total_output_tokens=1864,
        total_thought_tokens=8864,
        total_cached_tokens=0,
        total_tokens=20849,
    )

    class FakeBGStreamInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            create_calls.append({
                "model": kwargs.get("model"),
                "stream": stream,
                "background": background,
                "store": store,
                "generation_config": dict(kwargs.get("generation_config") or {}),
                "timeout": timeout,
            })
            if kwargs.get("model") == "gemini-3.8-flash":
                return FakeSSEStream([
                    SimpleNamespace(
                        event_type="interaction.created",
                        event_id="ev_0",
                        interaction=SimpleNamespace(id="bg_38_1", status="in_progress"),
                    ),
                    SimpleNamespace(
                        event_type="step.start",
                        event_id="ev_1",
                        step=SimpleNamespace(type="thought"),
                    ),
                    SimpleNamespace(
                        event_type="step.delta",
                        event_id="ev_2",
                        delta=SimpleNamespace(
                            type="thought_summary",
                            content=SimpleNamespace(type="text", text="Đang phân tích cấu trúc bài..."),
                        ),
                    ),
                    SimpleNamespace(
                        event_type="step.start",
                        event_id="ev_3",
                        step=SimpleNamespace(type="model_output"),
                    ),
                    SimpleNamespace(
                        event_type="step.delta",
                        event_id="ev_4",
                        delta=SimpleNamespace(type="text", text='{"style": "khoa-hoc", '),
                    ),
                    # Giả lập proxy SSE chạm mốc 600s nhưng interaction nền vẫn đang chạy trên server
                    SimpleNamespace(
                        event_type="error",
                        error=SimpleNamespace(
                            code="deadline_exceeded",
                            message="Deadline expired before operation could complete.",
                        ),
                    ),
                ], "create_38")
            # 3.6-flash (tiền cảnh store=False)
            return FakeSSEStream([
                SimpleNamespace(
                    event_type="step.delta",
                    delta=SimpleNamespace(type="text", text='{"abstract": "ok 3.6", "note": ""}'),
                ),
                SimpleNamespace(
                    event_type="interaction.completed",
                    interaction=SimpleNamespace(id="fg_36_1", status="completed", usage=usage_obj),
                ),
            ], "create_36")

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            get_calls.append({"id": id, "stream": stream, "last_event_id": last_event_id})
            if not stream:
                return SimpleNamespace(id=id, status="in_progress")
            return FakeSSEStream([
                SimpleNamespace(
                    event_type="step.delta",
                    event_id="ev_5",
                    delta=SimpleNamespace(type="text", text='"ids": [1, 2]}'),
                ),
                SimpleNamespace(
                    event_type="interaction.completed",
                    event_id="ev_6",
                    interaction=SimpleNamespace(id=id, status="completed", usage=usage_obj),
                ),
            ], "reconn_38")

        def cancel(self, *, id, timeout=None):
            cancelled_ids.append(id)

        def delete(self, *, id, timeout=None):
            deleted_ids.append(id)

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBGStreamInteractions()))

    # 1) label_extract gọi gemini-3.8-flash -> Background Streaming + tự nối lại qua last_event_id="ev_4"
    res = client.generate_json(step="label_extract", system="sys", prompt="prompt 38", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-3.8-flash"
    assert res.data == {"style": "khoa-hoc", "ids": [1, 2]}
    assert res.usage["total_tokens"] == 20849
    assert len(create_calls) == 1
    assert create_calls[0]["background"] is True
    assert create_calls[0]["store"] is True
    assert create_calls[0]["stream"] is True
    assert create_calls[0]["generation_config"].get("thinking_summaries") == "auto"
    assert create_calls[0]["generation_config"].get("thinking_level") == "medium"
    # Probe status + reconnect stream với đúng last_event_id="ev_4"
    assert any(g["id"] == "bg_38_1" and g["stream"] is False for g in get_calls)
    assert any(g["id"] == "bg_38_1" and g["stream"] is True and g["last_event_id"] == "ev_4" for g in get_calls)
    assert deleted_ids == ["bg_38_1"]
    assert cancelled_ids == []
    assert "create_38" in closed_streams and "reconn_38" in closed_streams

    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 1
    rec = json.loads(log_files[0].read_text(encoding="utf-8"))
    assert rec["background"] is True
    assert rec["stream"] is True
    assert rec["timeout_s"] == 900.0
    assert rec["stream_reconnects"] == 1
    assert rec["stream_text_chars"] > 0
    assert rec["stream_thought_chars"] > 0

    # 2) gemini-3.6-flash không nằm trong background_models -> giữ tiền cảnh store=False, không thinking_summaries
    cfg_36 = load_config()
    cfg_36["paths"] = {"work": str(tmp_path / "work36")}
    cfg_36["gemini"]["model"] = "gemini-3.6-flash"
    cfg_36["gemini"]["fallback_models"] = ["gemini-3.5-flash-lite"]
    cfg_36["gemini"]["backoff_base_s"] = 0.0
    cfg_36["gemini"]["backoff_max_s"] = 0.0
    cfg_36["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_36["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    create_calls.clear()
    cli36 = GeminiClient(cfg_36, ["AIzaBug71_FG36_0001"])
    monkeypatch.setattr(cli36, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBGStreamInteractions()))
    res36 = cli36.generate_json(step="abstract", system="sys", prompt="prompt 36", schema={})
    assert res36.data == {"abstract": "ok 3.6", "note": ""}
    assert len(create_calls) == 1
    assert create_calls[0]["background"] is False
    assert create_calls[0]["store"] is False
    assert create_calls[0]["stream"] is True
    assert "thinking_summaries" not in create_calls[0]["generation_config"]

    # 3) HTTP 400 từ chối background -> tự lùi êm về tiền cảnh stream=True, store=False
    class Http400Error(Exception):
        status_code = 400

    fb_calls = []

    class FakeUnsupportedBGInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            fb_calls.append({"background": background, "store": store, "stream": stream, "gc": dict(kwargs.get("generation_config") or {})})
            if background and "thinking_summaries" in (kwargs.get("generation_config") or {}):
                raise Http400Error("Invalid argument: thinking_summaries is not supported")
            if background:
                raise Http400Error("Invalid argument: background execution is not supported for this model")
            return FakeSSEStream([
                SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text='{"ok": 1}')),
                SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(id="fg_fb", status="completed", usage=usage_obj)),
            ], "fg_fb")

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            return SimpleNamespace(id=id, status="completed")

    cli_fb = GeminiClient(cfg, ["AIzaBug71_FB_0001"])
    monkeypatch.setattr(cli_fb, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeUnsupportedBGInteractions()))
    res_fb = cli_fb.generate_json(step="label_extract", system="sys", prompt="prompt fb", schema={})
    assert res_fb.data == {"ok": 1}
    assert len(fb_calls) == 3
    assert fb_calls[0]["background"] is True and fb_calls[0]["gc"].get("thinking_summaries") == "auto"
    assert fb_calls[1]["background"] is True and "thinking_summaries" not in fb_calls[1]["gc"]
    assert fb_calls[2]["background"] is False and fb_calls[2]["store"] is False and fb_calls[2]["stream"] is True


def test_bug_071_background_stream_queued_watchdog_900s_cap_circuit_breaker_cancel_and_ui(tmp_path, monkeypatch):
    """BUG-071 (2):
    - Nếu tác vụ Background Streaming kẹt 'queued' quá 300s (background_queue_timeout_s) hoặc quá trần 900s
      (background_min_wait_s): phải hủy + xóa interaction trên server (cancel + delete), mở mạch hạ nhiệt
      180s cho model vừa treo và trượt NGAY sang gemini-3.6-flash (không đốt thêm lượt 900s lặp lại).
    - Hủy giữa chừng bởi người dùng (cancel_ev) phải dừng ngay, gọi cancel + delete và ném LLMCancelledError.
    - FileService.get_file_logs trả đủ stream/stream_phase/stream_text_chars/stream_thought_chars/stream_reconnects,
      và modals.js hiển thị rõ từng pha (queued / thinking / writing / reconnecting).
    """
    import json
    import threading
    import time as _t
    import pytest
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMCancelledError, bind_cancel_event
    from tomtat.llm import gemini as gemini_mod
    from tomtat.services.file_service import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180

    # 1) Queued watchdog (> 300s) -> cancel + delete + mở mạch hạ nhiệt 180s + trượt NGAY sang 3.6-flash
    fake_clock = [1000.0]
    real_monotonic = _t.monotonic
    monkeypatch.setattr(gemini_mod.time, "monotonic", lambda: fake_clock[0])

    cancelled = []
    deleted = []
    called_models = []

    class QueuedHangStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="q0",
                interaction=SimpleNamespace(id="bg_queued_1", status="queued"),
            )
            fake_clock[0] += 305.0
            yield SimpleNamespace(
                event_type="interaction.status_update",
                event_id="q1",
                status="queued",
            )

        def close(self):
            pass

    class Fast36Stream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="step.delta",
                delta=SimpleNamespace(type="text", text='{"style": "bao-chi", "ids": [1]}'),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="ok36", status="completed", usage=None),
            )

        def close(self):
            pass

    class FakeQueuedInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            called_models.append((m, background, stream))
            if m == "gemini-3.8-flash":
                return QueuedHangStream()
            return Fast36Stream()

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            return SimpleNamespace(id=id, status="queued")

        def cancel(self, *, id, timeout=None):
            cancelled.append(id)

        def delete(self, *, id, timeout=None):
            deleted.append(id)

    cli = GeminiClient(cfg, ["AIzaBug71_Queue_0001"])
    monkeypatch.setattr(cli, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeQueuedInteractions()))

    res = cli.generate_json(step="label_extract", system="sys", prompt="p1", schema={})
    assert res.model == "gemini-3.6-flash"
    assert res.data == {"style": "bao-chi", "ids": [1]}
    assert called_models == [("gemini-3.8-flash", True, True), ("gemini-3.6-flash", False, True)]
    assert "bg_queued_1" in cancelled and "bg_queued_1" in deleted
    assert cli._model_outage_until.get("gemini-3.8-flash", 0.0) > _t.time() + 100.0

    # 2) Trần tổng 900s khi đang in_progress -> cancel + delete + mở mạch 180s + trượt NGAY sang 3.6-flash
    cancelled.clear()
    deleted.clear()
    called_models.clear()
    cli._model_outage_until.clear()
    cli._model_recovering.clear()
    fake_clock[0] = 5000.0

    class Over900sStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="t0",
                interaction=SimpleNamespace(id="bg_900_1", status="in_progress"),
            )
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="t1",
                delta=SimpleNamespace(type="thought_summary", content=SimpleNamespace(type="text", text="thinking")),
            )
            fake_clock[0] += 905.0
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="t2",
                delta=SimpleNamespace(type="thought_summary", content=SimpleNamespace(type="text", text="still thinking")),
            )

        def close(self):
            pass

    class Fake900Interactions(FakeQueuedInteractions):
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            called_models.append((m, background, stream))
            if m == "gemini-3.8-flash":
                return Over900sStream()
            return Fast36Stream()

    monkeypatch.setattr(cli, "_get_or_create_client", lambda k: SimpleNamespace(interactions=Fake900Interactions()))
    res2 = cli.generate_json(step="label_extract", system="sys", prompt="p2", schema={})
    assert res2.model == "gemini-3.6-flash"
    assert called_models == [("gemini-3.8-flash", True, True), ("gemini-3.6-flash", False, True)]
    assert "bg_900_1" in cancelled and "bg_900_1" in deleted
    assert cli._model_outage_until.get("gemini-3.8-flash", 0.0) > _t.time() + 100.0

    # 3) Người dùng bấm Dừng giữa luồng Background Streaming -> hủy + xóa trên server & ném LLMCancelledError
    monkeypatch.setattr(gemini_mod.time, "monotonic", real_monotonic)
    cancelled.clear()
    deleted.clear()
    cancel_ev = threading.Event()

    class CancelMidStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="c0",
                interaction=SimpleNamespace(id="bg_cancel_1", status="in_progress"),
            )
            cancel_ev.set()
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="c1",
                delta=SimpleNamespace(type="text", text="partial"),
            )

        def close(self):
            pass

    class FakeCancelInteractions(FakeQueuedInteractions):
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            assert kwargs["model"] == "gemini-3.8-flash" and background is True and stream is True
            return CancelMidStream()

    cfg_c = load_config()
    cfg_c["paths"] = {"work": str(tmp_path / "work_cancel")}
    cfg_c["gemini"]["background_execution"] = "auto"
    cfg_c["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg_c["gemini"]["backoff_base_s"] = 0.05
    cfg_c["gemini"]["backoff_max_s"] = 2.0
    cfg_c["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_c["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cli_c = GeminiClient(cfg_c, ["AIzaBug71_Cancel_0001"])
    monkeypatch.setattr(cli_c, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeCancelInteractions()))
    with bind_cancel_event(cancel_ev):
        with pytest.raises(LLMCancelledError):
            cli_c.generate_json(step="label_extract", system="sys", prompt="p_cancel", schema={})
    assert "bg_cancel_1" in cancelled and "bg_cancel_1" in deleted

    # 4) FileService.get_file_logs & hợp đồng UI modals.js cho tiến độ trực tiếp
    ws_dir = tmp_path / "work" / "S71001"
    (ws_dir / "logs").mkdir(parents=True, exist_ok=True)
    (ws_dir / "state.json").write_text(
        json.dumps({"file": "S71001.docx", "status": "dang_xu_ly", "current_step": "abstract"}),
        encoding="utf-8",
    )
    (ws_dir / "logs" / "20261124-033000-000001_abstract_1_t1.json").write_text(
        json.dumps({
            "step": "abstract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-3.8-flash",
            "key_label": "Key #1 (...0001)",
            "started_at": "2026-11-24T03:30:00",
            "started_epoch": _t.time() - 12.0,
            "timeout_s": 900.0,
            "in_progress": True,
            "phase": "calling_api",
            "status": "running",
            "background": True,
            "stream": True,
            "stream_phase": "writing",
            "stream_text_chars": 1240,
            "stream_thought_chars": 380,
            "stream_reconnects": 1,
        }),
        encoding="utf-8",
    )
    fs = FileService(cfg)
    logs_data = fs.get_file_logs("S71001", is_running=True)
    assert len(logs_data["logs"]) == 1
    it = logs_data["logs"][0]
    assert it["background"] is True
    assert it["stream"] is True
    assert it["stream_phase"] == "writing"
    assert it["stream_text_chars"] == 1240
    assert it["stream_thought_chars"] == 380
    assert it["stream_reconnects"] == 1

    modals_js = read_frontend_source("modals")
    assert "formatRunningLogLabels" in modals_js
    assert "stream_phase" in modals_js
    assert "stream_text_chars" in modals_js
    assert "stream_reconnects" in modals_js
    assert "Đang xếp hàng trên máy chủ Google" in modals_js
    assert "Đang suy nghĩ" in modals_js
    assert "Đang viết kết quả" in modals_js
    assert "Đang nối lại luồng" in modals_js


def test_bug_076_all_non_lite_models_run_foreground_streaming_and_fail_fast_503(tmp_path, monkeypatch):
    """BUG-076:
    - config.yaml mặc định đặt background_execution='never', background_models=[], use_streaming=True
      để TẤT CẢ model non-lite (gemini-4-hydrogen, gemini-3.8-flash, gemini-3.6-flash) và *-lite
      đều chạy tiền cảnh (background=False, store=False, stream=True), tránh bị Google ngâm ~400s
      trong chế độ chạy nền trước khi trả 503.
    - Khi gemini-4-hydrogen và gemini-3.8-flash trả 503 ở tiền cảnh, hệ thống fail-fast trượt ngay
      sang gemini-3.6-flash trên luồng tiền cảnh, không gọi interactions.get/cancel/delete và
      không đánh dấu background=True trong log.
    """
    import json
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["background_execution"] == "never"
    assert g_raw["background_models"] == []
    assert g_raw["use_streaming"] is True

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    create_calls = []
    bg_ops = []

    class _Err503(Exception):
        status_code = 503

    class _FakeFgStream:
        def __init__(self, payload: str):
            self._payload = payload

        def __iter__(self):
            yield SimpleNamespace(
                event_type="step.delta",
                delta=SimpleNamespace(type="text", text=self._payload),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="fg_ok", status="completed", usage=None),
            )

        def close(self):
            pass

    class _FakeFgInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            create_calls.append({"model": m, "background": background, "store": store, "stream": stream})
            if m in ("gemini-4-hydrogen", "gemini-3.8-flash"):
                raise _Err503(f"Error code: 503 - {m} is currently experiencing high demand")
            return _FakeFgStream('{"abstract": "Bản tóm tắt sạch.", "note": "ok"}')

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            bg_ops.append(("get", id))
            raise AssertionError("Không được gọi interactions.get khi background_execution='never'")

        def cancel(self, *, id, timeout=None):
            bg_ops.append(("cancel", id))
            raise AssertionError("Không được gọi interactions.cancel khi background_execution='never'")

        def delete(self, *, id, timeout=None):
            bg_ops.append(("delete", id))
            raise AssertionError("Không được gọi interactions.delete khi background_execution='never'")

    client = GeminiClient(cfg, ["AIzaBug76_FGOnly_0001"])
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=_FakeFgInteractions()))
    log_dir = tmp_path / "logs"

    res = client.generate_json(step="abstract", system="sys", prompt="prompt", schema={}, log_dir=log_dir)
    assert res.model == "gemini-3.6-flash"
    assert res.data == {"abstract": "Bản tóm tắt sạch.", "note": "ok"}
    assert [c["model"] for c in create_calls] == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    assert all(c["background"] is False and c["store"] is False and c["stream"] is True for c in create_calls)
    assert bg_ops == []

    # Kiểm tra các file log đều ghi nhận chạy tiền cảnh (không có background=True)
    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 3
    for lf in log_files:
        rec = json.loads(lf.read_text(encoding="utf-8"))
        assert not rec.get("background"), f"Log {lf.name} không được đặt background=True"
        assert rec.get("stream") is True


def test_bug_077_sticky_cursor_advances_past_rpm_429_and_reaches_keys_7_to_11(tmp_path, monkeypatch):
    """BUG-077 (1):
    - Ở chế độ `sticky` + `max_errors_per_call=6` với 11 key: khi Key #1..#6 bị lỗi `429 RPM`
      (`limit: 5 requests per minute on Free Tier`) và dừng sớm ở lỗi thứ 6:
      1) Con trỏ `_model_cursor[model]` PHẢI tiến sang index 6 (Key #7) và lưu bền vào `quota_exhausted.json`.
      2) Thông báo lỗi KHÔNG được báo nhầm `'mọi key đều đã hết RPD'` và `_is_unrecoverable_batch_error`
         PHẢI trả `False` để batch/rerun tự thử lại được.
      3) Kể cả sau khi hết cooldown 65s và reload client từ đĩa, lượt gọi kế tiếp PHẢI đi thẳng sang
         Key #7 (không quay lại kẹt ở Key #1..#6) và bám chặt (sticky) vào Key #7 ở các lượt OK tiếp theo.
    - Tương tự khi Key #1..#6 bị `429_daily` và dừng sớm theo `max_errors_per_call=6` trong khi Key #7..#11
      vẫn còn RPD: không được báo nhầm `'mọi key đều đã hết RPD'`, và lượt kế tiếp dùng ngay Key #7.
    """
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError
    from tomtat.services.batch_service import _is_unrecoverable_batch_error

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)

    keys = [f"AIzaBug77Sticky_{i:04d}" for i in range(1, 12)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False
    cfg["gemini"]["max_errors_per_call"] = 6
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    class _Err429(Exception):
        status_code = 429

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    tried_1: list[str] = []

    def call_rpm_first_6(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        tried_1.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429(
                "Error code: 429 - {'error': {'message': 'rate_limit_exceeded: Rate limit exceeded for model "
                "gemini-4-hydrogen (limit: 5 requests per minute on Free Tier). Please retry in 31s.', 'code': '429'}}"
            )
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", call_rpm_first_6)

    with pytest.raises(LLMError) as exc1:
        client.generate_json(step="abstract", system="sys", prompt="p1", schema={})

    err1_txt = str(exc1.value)
    assert tried_1 == keys[:6]
    assert "max_errors_per_call" in err1_txt
    assert "mọi key đều đã hết RPD" not in err1_txt
    assert "KHÔNG phải hết RPD ngày" in err1_txt
    assert _is_unrecoverable_batch_error(err1_txt) is False
    # Key #1..#6 chưa bị khóa exhausted (mới 1 strike) nhưng con trỏ đã tiến sang Key #7 (index 6)
    assert all((k, "gemini-4-hydrogen") not in client._exhausted for k in keys[:6])
    assert client._model_cursor["gemini-4-hydrogen"] == 6

    # Giả lập 6 phút sau (hết cooldown 65s) + reload client từ đĩa -> phải đi thẳng sang Key #7 và sticky tại Key #7!
    reloaded = GeminiClient(cfg, keys)
    reloaded._pair_cooldown.clear()
    reloaded._key_cooldown.clear()
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: object())
    tried_2: list[str] = []

    def call_after_reload(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(reloaded, "_tls_call_key").value
        tried_2.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429("Rate limit exceeded (limit: 5 requests per minute on Free Tier).")
        return '{"ok": "from_key_7"}', {}, "completed"

    monkeypatch.setattr(reloaded, "_call_once", call_after_reload)
    r2 = reloaded.generate_json(step="abstract", system="sys", prompt="p2", schema={})
    r3 = reloaded.generate_json(step="abstract", system="sys", prompt="p3", schema={})
    assert r2.model == "gemini-4-hydrogen" and r2.data == {"ok": "from_key_7"}
    assert r3.model == "gemini-4-hydrogen"
    assert tried_2 == [keys[6], keys[6]]  # đi thẳng sang Key #7 và bám chặt Key #7!

    # Kiểm tra nhánh 429_daily đụng max_errors_per_call=6 khi vẫn còn Key #7..#11 khả dụng:
    # không báo nhầm "mọi key đều đã hết RPD" và lượt sau đi ngay sang Key #7.
    cfg_daily = load_config()
    cfg_daily["paths"] = {"work": str(tmp_path / "work_daily")}
    cfg_daily["gemini"]["key_selection_strategy"] = "sticky"
    cfg_daily["gemini"]["hop_key_on_transient"] = False
    cfg_daily["gemini"]["max_errors_per_call"] = 6
    cfg_daily["gemini"]["backoff_base_s"] = 0.0
    cfg_daily["gemini"]["backoff_max_s"] = 0.0
    cfg_daily["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_daily["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    c_daily = GeminiClient(cfg_daily, keys)
    monkeypatch.setattr(c_daily, "_get_or_create_client", lambda k: object())
    tried_daily: list[str] = []

    def call_daily_first_6(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_daily, "_tls_call_key").value
        tried_daily.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429("Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier).")
        return '{"ok": "key7_daily"}', {}, "completed"

    monkeypatch.setattr(c_daily, "_call_once", call_daily_first_6)
    with pytest.raises(LLMError) as exc_d:
        c_daily.generate_json(step="abstract", system="sys", prompt="pd1", schema={})
    assert "mọi key đều đã hết RPD" not in str(exc_d.value)
    assert _is_unrecoverable_batch_error(str(exc_d.value)) is False
    assert c_daily._model_cursor["gemini-4-hydrogen"] == 6

    tried_daily.clear()
    res_d2 = c_daily.generate_json(step="abstract", system="sys", prompt="pd2", schema={})
    assert res_d2.data == {"ok": "key7_daily"}
    assert tried_daily == [keys[6]]


def test_bug_077_sticky_skips_active_429_cooldown_while_preserving_min_interval_pacing(tmp_path, monkeypatch):
    """BUG-077 (2):
    - Ở chế độ `sticky`:
      1) Key khỏe chỉ đang chờ `min_interval_s` (không bị phạt cooldown 429) VẪN được bám chặt (không nhảy sang Key #2).
      2) Key đang bị phạt cooldown 429 (`_pair_cooldown > now`) PHẢI bị bỏ qua sang key khỏe kế tiếp (wait_s == 0)
         kể cả khi `_model_cursor` đang trỏ vào key đang cooldown.
      3) Khi TẤT CẢ key còn lại đều đang cooldown 429, chọn key hết cooldown sớm nhất.
      4) Lỗi 503 với `hop_key_on_transient=False` tuyệt đối KHÔNG đẩy con trỏ sticky sang key khác.
    """
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug77Pace_0001", "AIzaBug77Pace_0002", "AIzaBug77Pace_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False
    cfg["gemini"]["min_interval_s"] = {"gemini-4-hydrogen": 15.0}
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    H = "gemini-4-hydrogen"

    # 1. Key #1 khỏe chỉ đang chờ min_interval_s -> lượt 2 vẫn sticky trên Key #1 (wait ~15s)
    k1, _, w1, _ = client._acquire_paced_key_client_with_ts(H)
    k2, _, w2, _ = client._acquire_paced_key_client_with_ts(H)
    assert k1 == keys[0] and w1 == 0.0
    assert k2 == keys[0] and w2 >= 14.0

    # 2. Đặt Key #1 vào cooldown 429 (65s) và giữ cursor=0 -> sticky phải bỏ qua Key #1 sang Key #2 ngay (0s wait)
    with client._key_lock:
        client._model_cursor[H] = 0
        client._set_cooldown(keys[0], 65.0, model=H, reason="rpm")
    k_skip, _, w_skip, _ = client._acquire_paced_key_client_with_ts(H)
    assert k_skip == keys[1]
    assert w_skip == 0.0
    assert client._model_cursor[H] == 1

    # 3. Khi cả 3 key đều đang cooldown 429 -> chọn key hết cooldown sớm nhất (Key #3 với 20s)
    now_t = _t.time()
    with client._key_lock:
        client._model_cursor[H] = 0
        client._pair_cooldown[(keys[0], H)] = now_t + 60.0
        client._pair_cooldown[(keys[1], H)] = now_t + 45.0
        client._pair_cooldown[(keys[2], H)] = now_t + 20.0
    k_earliest, _, w_earliest, _ = client._acquire_paced_key_client_with_ts(H)
    assert k_earliest == keys[2]
    assert 15.0 <= w_earliest <= 25.0

    # 4. Gặp 503 với hop_key_on_transient=False: con trỏ sticky PHẢI giữ nguyên tại Key #1
    cfg2 = load_config()
    cfg2["paths"] = {"work": str(tmp_path / "work_503")}
    cfg2["gemini"]["key_selection_strategy"] = "sticky"
    cfg2["gemini"]["hop_key_on_transient"] = False
    cfg2["gemini"]["min_interval_s"] = 0.0
    cfg2["gemini"]["rpm_limits"] = {}
    cfg2["gemini"]["backoff_base_s"] = 0.0
    cfg2["gemini"]["backoff_max_s"] = 0.0
    cfg2["gemini"]["global_min_dispatch_interval_s"] = 0.0
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    c503 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c503, "_get_or_create_client", lambda k: object())

    class _Err503(Exception):
        status_code = 503

    seen_503: list[tuple[str, str]] = []

    def call_503_h(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c503, "_tls_call_key").value
        seen_503.append((model_name, cur_k))
        if model_name == H:
            raise _Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c503, "_call_once", call_503_h)
    r503 = c503.generate_json(step="abstract", system="sys", prompt="p503", schema={})
    assert r503.model == "gemini-3.8-flash"
    assert {k for _, k in seen_503} == {keys[0]}
    assert c503._model_cursor[H] == 0
