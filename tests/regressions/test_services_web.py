"""Kiểm thử hồi quy tầng Services (BatchManager, FileService, Rerun, Versions), Web API và Frontend UI."""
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




def test_bug_013_frontend_es_modules_syntax_and_imports():
    """BUG-013: Toàn bộ JS ES modules phải hợp lệ cú pháp và mọi import { sym } phải khớp export đích."""
    guard_path = PROJECT_ROOT / ".agents" / "verify_guard.py"
    spec = importlib.util.spec_from_file_location("verify_guard", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    errors = mod.check_frontend_js()
    assert errors == [], "\n".join(errors)


def test_bug_014_batch_runs_exactly_two_files_concurrently(tmp_path, monkeypatch):
    """BUG-014: Batch mặc định (workers=2) xử lý đúng 2 file cùng lúc, không bao giờ hơn."""
    cfg = _make_batch_cfg(tmp_path, monkeypatch, max_workers=2)
    workers, peak = _run_batch_and_measure(cfg, monkeypatch, [f"S{i}" for i in range(5)], "auto")
    assert workers == 2
    assert peak == 2


def test_bug_014_max_workers_caps_ui_api_and_scaling(tmp_path, monkeypatch):
    """BUG-014: Trần max_workers phải chặn get_pool_scaling (UI), BatchManager (API) và clamp_workers (CLI)."""
    from tomtat.config import clamp_workers, get_pool_scaling

    cfg = _make_batch_cfg(tmp_path, monkeypatch, max_workers=2)
    cfg["workers"] = "auto"  # 48 key -> công thức auto ra 5 luồng, vẫn phải bị kẹp về 2
    sc = get_pool_scaling(cfg)
    assert sc["max_workers"] == 2
    assert sc["recommended_workers"] == 2
    assert sc["concurrency_options"] and max(sc["concurrency_options"]) <= 2
    assert sc["max_concurrent_calls"] >= sc["recommended_workers"]
    assert clamp_workers(16, cfg) == 2
    assert clamp_workers(None, cfg) == 2
    assert clamp_workers(1, cfg) == 1

    # Gọi API trực tiếp với concurrency=16 vẫn chỉ chạy 2 luồng
    workers, peak = _run_batch_and_measure(cfg, monkeypatch, [f"M{i}" for i in range(6)], 16)
    assert workers == 2
    assert peak <= 2

    # Không cấu hình trần -> giữ hành vi cũ (tôn trọng số luồng người dùng chọn)
    cfg_nocap = _make_batch_cfg(tmp_path, monkeypatch, max_workers=None)
    assert get_pool_scaling(cfg_nocap)["max_workers"] is None
    assert clamp_workers(4, cfg_nocap) == 4


def test_bug_014_config_concurrency_contract():
    """BUG-014: config.yaml phải có 1 <= workers <= max_workers và min_interval_s đủ giãn để không chạm trần RPM."""
    from tomtat.llm.base import get_model_min_interval_s, get_model_rpm_per_key

    cfg = load_config()
    w, cap = cfg.get("workers"), cfg.get("max_workers")
    assert isinstance(cap, int) and not isinstance(cap, bool) and cap >= 1
    assert isinstance(w, int) and 1 <= w <= cap
    chain = [cfg["gemini"]["model"]] + list(cfg["gemini"].get("fallback_models") or [])
    for m in chain:
        iv = get_model_min_interval_s(m, cfg)
        rpm = get_model_rpm_per_key(m, cfg)
        assert iv > 0 and 60.0 / iv < rpm, f"{m}: 60/{iv} = {60.0 / iv:.2f} RPM >= trần {rpm}"

    # Giao diện không được viết cứng mức luồng vượt trần
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    sel = re.search(r'<select id="sel-concurrency".*?</select>', html, re.S)
    assert sel is not None
    vals = [int(v) for v in re.findall(r'<option value="(\d+)"', sel.group(0))]
    assert vals and max(vals) <= cap
    js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "max_workers" in js


def test_bug_014_api_batch_start_respects_reload_and_cap(tmp_path, monkeypatch):
    """BUG-014: Endpoint /api/batch/start với 'auto' phải dùng workers sau khi reload config và vẫn kẹp bởi max_workers."""
    import time as _time
    import tomtat.services.batch_service as bs
    from tomtat.web import create_app

    cfg = _make_batch_cfg(tmp_path, monkeypatch, max_workers=2)
    cfg["workers"] = 1  # giá trị cũ trước khi reload

    def fake_reload():
        cfg["workers"] = 2
        cfg["max_workers"] = 2

    monkeypatch.setattr(cfg, "reload", fake_reload)
    monkeypatch.setattr(bs, "process_file", lambda *a, **kw: _time.sleep(0.05))

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # Gửi concurrency="auto": không được chốt thành 1 trước khi reload(), phải chạy 2 luồng
    r1 = tc.post("/api/batch/start", json={"stems": ["F1", "F2", "F3"], "concurrency": "auto", "mock": True})
    assert r1.get_json()["ok"] is True
    assert mgr.executor._max_workers == 2
    deadline = _time.time() + 5
    while mgr.status()["active"] and _time.time() < deadline:
        _time.sleep(0.02)

    # Gửi concurrency=16 qua HTTP: vẫn phải bị kẹp về 2
    r2 = tc.post("/api/batch/start", json={"stems": ["F1", "F2", "F3"], "concurrency": 16, "mock": True})
    assert r2.get_json()["ok"] is True
    assert mgr.executor._max_workers == 2
    deadline = _time.time() + 5
    while mgr.status()["active"] and _time.time() < deadline:
        _time.sleep(0.02)


def test_bug_015_rerun_all_actually_reruns_llm_and_writes_logs(tmp_path, monkeypatch):
    """BUG-015: Khi file đã có nháp hợp lệ, POST /api/file/<stem>/rerun với step='all'
    phải chạy lại từ đầu (inspect -> label -> extract -> abstract), ghi log mới và xóa stale_steps cũ."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: None)

    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    inp.write_bytes((cfg.root / "samples" / "M54629.docx").read_bytes())

    # 1. Chạy lần đầu để file đạt trạng thái 'da_co_nhap' và giả lập từng có stale_steps + judge cũ
    first_client = MockClient(cfg)
    first_out = process_file(inp, cfg, first_client, force=True)
    assert first_out["state"]["status"] == "da_co_nhap"

    ws = FileWorkspace(cfg.work_dir, inp)
    st_before = ws.load_state()
    st_before["stale_steps"] = ["judge"]
    st_before["judge"] = {"average": 3.5, "relevance": 3.5, "coherence": 3.5, "consistency": 3.5, "fluency": 3.5}
    ws.save_state(st_before)

    logs_before = sorted(ws.logs_dir.glob("*.json"))
    # Khi combine_label_extract=True (mặc định BUG-065): 1 lượt label_extract + 1 lượt abstract = >= 2 log
    assert len(logs_before) >= 2

    # 2. Gọi /api/file/M54629/rerun với step='all' (kể cả khi KHÔNG truyền restart từ client cũ)
    spy_client = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_client)

    app = create_app(cfg, mock=True)
    tc = app.test_client()
    r = tc.post("/api/file/M54629/rerun", json={"step": "all", "mock": True, "ignore_mismatch": True})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True

    # Phải thực sự gọi lại các bước AI (label_extract + abstract) và sinh thêm file log mới
    assert "label_extract" in spy_client.calls
    assert "abstract" in spy_client.calls
    logs_after = sorted(ws.logs_dir.glob("*.json"))
    assert len(logs_after) >= len(logs_before) + 2

    # State sau khi chạy lại cả bài phải sạch stale_steps và judge cũ (khi judge.enabled=False)
    st_after = body["state"]
    assert st_after["status"] == "da_co_nhap"
    assert st_after["stale_steps"] == []
    assert st_after["judge"] is None

    # 3. Frontend editor.js phải gửi tường minh restart: step === "all"
    editor_js = read_frontend_source("editor")
    assert 'restart: step === "all"' in editor_js

    # 4. Nếu caller truyền tường minh restart: false thì vẫn giữ chế độ kế thừa thông minh (0 lần gọi thêm)
    resume_client = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: resume_client)
    r_resume = tc.post("/api/file/M54629/rerun", json={"step": "all", "restart": False, "mock": True})
    assert r_resume.status_code == 200
    assert resume_client.calls == []


def test_bug_015_rerun_all_failure_does_not_overwrite_saved_label(tmp_path, monkeypatch):
    """BUG-015: Nếu chạy lại cả bài (hoặc gán nhãn lại) thất bại trước khi gọi AI (vd thiếu API key),
    không được ghi đè trước dropdown style trên màn hình vào state.json."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    monkeypatch.setattr(cfg, "reload", lambda: None)

    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    inp.write_bytes((cfg.root / "samples" / "M54629.docx").read_bytes())

    process_file(inp, cfg, MockClient(cfg), force=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    orig_style = ws.load_state()["label"]["value"]
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"

    def fail_client(_c, force_mock=False):
        raise RuntimeError("Thiếu API key")

    monkeypatch.setattr("tomtat.web.routes.process.make_client", fail_client)
    app = create_app(cfg, mock=False)
    tc = app.test_client()
    r = tc.post("/api/file/M54629/rerun", json={"step": "all", "style": alt_style, "mock": False})
    assert r.status_code == 400
    assert ws.load_state()["label"]["value"] == orig_style


def test_bug_016_get_file_logs_respects_saved_net_try_one_after_previous_errors(tmp_path):
    """BUG-016: Khi lần chạy mới ghi net_try=1 sau các log lỗi cũ cùng (step, attempt),
    FileService.get_file_logs phải giữ nguyên net_try=1 (không hiển thị nhầm thành #59)."""
    import json
    from tomtat.services import FileService

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    svc = FileService(cfg)
    ws = svc.get_workspace("S95587")
    ws.logs_dir.mkdir(parents=True, exist_ok=True)

    # 58 log lỗi cũ (ví dụ còn sót trong cửa sổ limit=60)
    for i in range(1, 59):
        (ws.logs_dir / f"20261120-0300{i:02d}-000000_extract_1_t{i}.json").write_text(
            json.dumps({
                "step": "extract",
                "attempt": 1,
                "net_try": i,
                "model": "gemini-3.1-flash-lite",
                "started_at": f"2026-11-20T03:00:{i:02d}",
                "in_progress": False,
                "phase": "done",
                "error": "RateLimitError: 429",
            }),
            encoding="utf-8",
        )
    # 2 log của lần chạy mới: net_try=1 và net_try=2
    (ws.logs_dir / "20261120-032734-000000_extract_1_t1.json").write_text(
        json.dumps({
            "step": "extract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-4-hydrogen",
            "started_at": "2026-11-20T03:27:34",
            "in_progress": False,
            "phase": "done",
            "error": "InternalServerError: 503",
        }),
        encoding="utf-8",
    )
    (ws.logs_dir / "20261120-032738-000000_extract_1_t2.json").write_text(
        json.dumps({
            "step": "extract",
            "attempt": 1,
            "net_try": 2,
            "model": "gemini-4-hydrogen",
            "started_at": "2026-11-20T03:27:38",
            "in_progress": False,
            "phase": "done",
            "error": "RateLimitError: 429",
        }),
        encoding="utf-8",
    )

    logs = svc.get_file_logs("S95587", limit=60)["logs"]
    # Mới nhất lên đầu
    assert logs[0]["filename"].endswith("_t2.json")
    assert logs[0]["net_try"] == 2
    assert logs[1]["filename"].endswith("_t1.json")
    assert logs[1]["net_try"] == 1


def test_bug_017_version_save_auto_save_and_rollback_flow(tmp_path, monkeypatch):
    """BUG-017: auto_save không spam vNNN.json; lưu version & rollback (cụ thể / version trước) hoạt động an toàn, không mất dữ liệu."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)

    # 0. only_step='inspect' không được tạo bản nháp v001 rỗng
    process_file(inp, cfg, client, only_step="inspect")
    ws = FileWorkspace(cfg.work_dir, inp)
    assert ws.list_draft_versions() == []

    # 1. Chạy pipeline AI tạo v001
    out1 = process_file(inp, cfg, client, force=True)
    assert out1["state"]["current_version"] == 1
    v1_abs = out1["state"]["abstract"]["text"]
    v1_ext = out1["state"]["extract"]["text"]
    v1_style = out1["state"]["label"]["value"]

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 2. auto_save=True chỉ cập nhật state.json, KHÔNG tạo v002.json; báo has_unsaved_changes=True
    edited_abs_1 = "Bản biên soạn chỉnh sửa tạm thời lần 1."
    r_auto = tc.post(
        "/api/file/M54629/save",
        json={
            "style": v1_style,
            "extract": v1_ext,
            "abstract": edited_abs_1,
            "auto_save": True,
        },
    )
    assert r_auto.status_code == 200
    d_auto = r_auto.get_json()
    assert d_auto["saved_new_version"] is False
    assert d_auto["version"] == 1
    assert d_auto["has_unsaved_changes"] is True
    assert d_auto["previous_version"] == 1
    assert len(ws.list_draft_versions()) == 1

    # 3. Giả lập có judge và lưu version thủ công kèm ghi chú -> tạo v002 (chỉnh nhẹ v1_abs để vẫn đạt mọi check cơ học khi duyệt)
    st_now = ws.load_state()
    st_now["judge"] = {"average": 4.6, "relevance": 4.6, "coherence": 4.6, "consistency": 4.6, "fluency": 4.6}
    ws.save_state(st_now)
    v1_words = v1_abs.split()
    assert len(v1_words) > 20
    edited_abs_2 = " ".join(v1_words[:-3]).rstrip(".,;:") + "."
    assert edited_abs_2 != v1_abs
    r_save = tc.post(
        "/api/file/M54629/save",
        json={
            "style": v1_style,
            "extract": v1_ext,
            "abstract": edited_abs_2,
            "note": "Chốt bản biên soạn v2",
            "auto_save": False,
        },
    )
    assert r_save.status_code == 200
    d_save = r_save.get_json()
    assert d_save["saved_new_version"] is True
    assert d_save["version"] == 2
    assert d_save["has_unsaved_changes"] is False
    assert d_save["previous_version"] == 1
    assert d_save["versions"][0]["source"] == "user"
    assert d_save["versions"][0]["note"] == "Chốt bản biên soạn v2"

    # GET /api/file/<stem>/versions trả về danh sách mới nhất lên đầu
    r_vers = tc.get("/api/file/M54629/versions").get_json()
    assert [v["version"] for v in r_vers["versions"]] == [2, 1]
    assert r_vers["previous_version"] == 1

    # 4. Duyệt xuất ở v002 (không sửa thêm gì) -> giữ nguyên v002 (không nhảy thành v003) và gắn cờ approved=True;
    #    sau đó rollback 'previous' lùi về v001 (xóa sạch judge, đưa status về da_co_nhap, xóa output_path)
    r_app = tc.post(
        "/api/file/M54629/approve",
        json={"style": v1_style, "extract": v1_ext, "abstract": edited_abs_2, "confirm_warnings": True},
    )
    assert r_app.status_code == 200
    d_app = r_app.get_json()
    assert d_app["ok"] is True
    assert d_app["state"]["current_version"] == 2
    assert len(d_app["versions"]) == 2
    assert d_app["versions"][0]["version"] == 2
    assert d_app["versions"][0]["source"] == "user"
    assert d_app["versions"][0]["approved"] is True

    r_rb1 = tc.post("/api/file/M54629/restore", json={"version": "previous"})
    assert r_rb1.status_code == 200
    d_rb1 = r_rb1.get_json()
    assert d_rb1["ok"] is True
    assert d_rb1["restored_from"] == 1
    assert d_rb1["version"] == 3
    assert d_rb1["state"]["abstract"]["text"] == v1_abs
    assert d_rb1["state"]["judge"] is None
    assert d_rb1["state"]["status"] == "da_co_nhap"
    assert d_rb1["state"]["output_path"] is None

    # 5. Bấm rollback 'previous' lần nữa (hoàn tác rollback) -> quay lại bản trước đó (v002)
    r_rb2 = tc.post("/api/file/M54629/restore", json={})
    assert r_rb2.status_code == 200
    d_rb2 = r_rb2.get_json()
    assert d_rb2["restored_from"] == 2
    assert d_rb2["state"]["abstract"]["text"] == edited_abs_2

    # 6. Đang có chỉnh sửa chưa lưu version (truyền kèm trong /restore) -> phải tự chụp auto:before_restore trước khi khôi phục v001
    unsaved_abs = "Nội dung đang gõ dở chưa kịp bấm lưu version."
    r_rb3 = tc.post(
        "/api/file/M54629/restore",
        json={
            "version": 1,
            "style": v1_style,
            "extract": v1_ext,
            "abstract": unsaved_abs,
        },
    )
    assert r_rb3.status_code == 200
    d_rb3 = r_rb3.get_json()
    assert d_rb3["restored_from"] == 1
    assert d_rb3["state"]["abstract"]["text"] == v1_abs
    # Kiểm tra bản auto:before_restore đã lưu lại đúng unsaved_abs
    before_snaps = [v for v in d_rb3["versions"] if v.get("source") == "auto:before_restore"]
    assert before_snaps and before_snaps[0]["abstract"]["text"] == unsaved_abs


def test_bug_017_pre_ai_backup_and_no_duplicate_resume_versions(tmp_path, monkeypatch):
    """BUG-017: Trước khi AI chạy lại (kể cả khi restart=True thất bại giữa chừng) phải tự lưu bản sửa tay;
    chạy resume khi không gọi AI thì không đẻ thêm version trùng lặp."""
    from tomtat.llm import LLMError, MockClient
    from tomtat.pipeline import process_file
    from tomtat.services import FileService
    from tomtat.state import FileWorkspace

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)
    svc = FileService(cfg)

    process_file(inp, cfg, client, force=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    assert len(ws.list_draft_versions()) == 1

    # Chạy lại với restart=False khi mọi bước đã đạt chuẩn -> KHÔNG tạo thêm version trùng
    process_file(inp, cfg, client, force=True, restart=False)
    assert len(ws.list_draft_versions()) == 1

    # Sửa tay bằng auto-save (create_version=False)
    st = ws.load_state()
    manual_abs = "Bản biên soạn người dùng tự sửa trước khi bấm chạy lại AI."
    svc.save_draft(
        stem="M54629",
        style=st["label"]["value"],
        extract=st["extract"]["text"],
        abstract=manual_abs,
        create_version=False,
    )
    assert len(ws.list_draft_versions()) == 1

    # Chạy lại cả bài (restart=True) nhưng LLM lỗi giữa chừng -> bản sửa tay vẫn còn trong auto:before_ai và khôi phục được
    class FailingClient(MockClient):
        def generate_json(self, *args, **kwargs):
            raise LLMError("Simulated 503 outage")

    res_fail = process_file(inp, cfg, FailingClient(cfg), force=True, restart=True)
    assert "error" in res_fail
    versions = ws.list_draft_versions()
    assert len(versions) == 2
    assert versions[0]["source"] == "auto:before_ai"
    assert versions[0]["abstract"]["text"] == manual_abs

    rb = svc.restore_draft("M54629", version=None)
    assert rb["state"]["abstract"]["text"] == manual_abs


def test_bug_017_numeric_version_sort_legacy_snapshot_and_concurrency_guard(tmp_path, monkeypatch):
    """BUG-017: Sắp xếp số phiên bản chuẩn (> v999), tương thích snapshot cũ thiếu field, và chặn 409 khi file đang chạy AI."""
    import json
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)
    process_file(inp, cfg, client, force=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    st = ws.load_state()

    # 1. Tạo snapshot kiểu cũ (thiếu status, flags, model_used, compress) ở v002 và v1000
    legacy_snap = {
        "version": 2,
        "saved_at": "2026-11-19T10:00:00.000",
        "source": "user",
        "note": "Legacy v2",
        "label": {"value": st["label"]["value"]},
        "extract": {
            "selections": st["extract"]["selections"],
            "text": st["extract"]["text"],
            "words": st["extract"]["words"],
            "custom_edited": False,
        },
        "abstract": {
            "text": st["abstract"]["text"],
            "words": st["abstract"]["words"],
        },
        "judge": None,
        "checks_summary": {"ok": True, "n_errors": 0, "n_warnings": 0},
    }
    (ws.drafts_dir / "v002.json").write_text(json.dumps(legacy_snap, ensure_ascii=False), encoding="utf-8")
    snap_1000 = dict(legacy_snap, version=1000, note="Version 1000")
    (ws.drafts_dir / "v1000.json").write_text(json.dumps(snap_1000, ensure_ascii=False), encoding="utf-8")

    # Sắp xếp số học: 1000 phải đứng trước 2 và 1 (không bị v002 > v1000 theo chữ cái)
    vers = ws.list_draft_versions()
    assert [v["version"] for v in vers] == [1000, 2, 1]

    app = create_app(cfg, mock=True)
    tc = app.test_client()
    mgr = app.config["TOMTAT_BATCH_MGR"]

    # 2. Khi file đang chạy AI -> /save và /restore phải trả về 409
    ok, _ = mgr.try_acquire_file("M54629", "abstract")
    assert ok is True
    try:
        r_s = tc.post("/api/file/M54629/save", json={"style": st["label"]["value"], "extract": st["extract"]["text"], "abstract": "x"})
        r_r = tc.post("/api/file/M54629/restore", json={"version": 2})
        assert r_s.status_code == 409 and r_s.get_json()["already_running"] is True
        assert r_r.status_code == 409 and r_r.get_json()["already_running"] is True
    finally:
        mgr.release_file("M54629")

    # 3. Khôi phục snapshot legacy v002 thành công -> tạo v1001 và tính lại compress
    r_ok = tc.post("/api/file/M54629/restore", json={"version": 2})
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["version"] == 1001
    assert d_ok["state"]["extract"]["compress"] > 0


def test_bug_017_cli_versions_and_frontend_contract(tmp_path, monkeypatch, capsys):
    """BUG-017: CLI `versions` (--save, --rollback) và HTML/JS giao diện có đủ nút lưu/rollback version."""
    import yaml
    from tomtat.cli import main as cli_main
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg_file = tmp_path / "test_config.yaml"
    cfg_file.write_text(yaml.safe_dump(dict(cfg), allow_unicode=True), encoding="utf-8")

    process_file(inp, cfg, MockClient(cfg), force=True)

    assert cli_main(["--config", str(cfg_file), "versions", "M54629", "--save", "--note", "Mốc CLI"]) == 0
    assert "v002" in capsys.readouterr().out

    assert cli_main(["--config", str(cfg_file), "versions", "M54629"]) == 0
    out_list = capsys.readouterr().out
    assert "v002" in out_list and "v001" in out_list

    assert cli_main(["--config", str(cfg_file), "versions", "M54629.docx", "--rollback", "1"]) == 0
    assert "v001" in capsys.readouterr().out

    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    for elem_id in (
        'id="version-bar"',
        'id="cur-version-badge"',
        'id="version-dirty-badge"',
        'id="version-note"',
        'id="btn-save"',
        'id="btn-rollback-prev"',
        'id="btn-versions-modal"',
        'id="versions-card"',
        'id="versions-list"',
    ):
        assert elem_id in html, f"Thiếu phần tử UI {elem_id} trong index.html"

    editor_js = read_frontend_source("editor")
    assert "auto_save: true" in editor_js and "create_version: false" in editor_js
    assert "create_version: true" in editor_js
    assert "rollbackPreviousVersion" in editor_js


def test_bug_018_approve_keeps_current_version_when_unchanged_and_creates_new_when_edited(tmp_path, monkeypatch):
    """BUG-018: Khi bấm Duyệt trên nội dung khớp với v002 hiện tại, phải giữ nguyên v002 (gắn cờ approved=True)
    thay vì tạo thêm v003 trùng hệt; chỉ tạo version mới khi có thay đổi nội dung trước khi duyệt."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)

    # Tạo v001 và chạy lại để có v002
    process_file(inp, cfg, client, force=True)
    process_file(inp, cfg, client, force=True, restart=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    st2 = ws.load_state()
    assert st2["current_version"] == 2
    assert len(ws.list_draft_versions()) == 2

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Bấm Duyệt trực tiếp ở v002 (không đổi nội dung) -> giữ nguyên v002, KHÔNG đẻ ra v003
    r_app1 = tc.post(
        "/api/file/M54629/approve",
        json={
            "style": st2["label"]["value"],
            "extract": st2["extract"]["text"],
            "abstract": st2["abstract"]["text"],
            "confirm_warnings": True,
        },
    )
    assert r_app1.status_code == 200
    d1 = r_app1.get_json()
    assert d1["ok"] is True
    assert d1["state"]["current_version"] == 2
    assert len(d1["versions"]) == 2
    v2 = d1["versions"][0]
    assert v2["version"] == 2
    assert v2["source"] == "ai:pipeline"
    assert v2["approved"] is True
    assert v2["approved_at"]
    assert v2["status"] == "da_xuat"

    # 2. Nếu sửa nội dung trước khi bấm Duyệt (chưa bấm Lưu version) -> phải tạo v003 mới với approved=True
    words = st2["abstract"]["text"].split()
    edited_abs = " ".join(words[:-3]).rstrip(".,;:") + "."
    r_app2 = tc.post(
        "/api/file/M54629/approve",
        json={
            "style": st2["label"]["value"],
            "extract": st2["extract"]["text"],
            "abstract": edited_abs,
            "confirm_warnings": True,
        },
    )
    assert r_app2.status_code == 200
    d2 = r_app2.get_json()
    assert d2["ok"] is True
    assert d2["state"]["current_version"] == 3
    assert len(d2["versions"]) == 3
    v3 = d2["versions"][0]
    assert v3["version"] == 3
    assert v3["source"] == "approve"
    assert v3["approved"] is True

    # 3. Giao diện editor.js & modals.js phải hiển thị huy hiệu Đã duyệt cho version có v.approved
    editor_js = read_frontend_source("editor")
    modals_js = read_frontend_source("modals")
    assert "v.approved" in editor_js and "v.approved" in modals_js


def test_bug_019_relabel_marks_stale_only_when_label_differs(tmp_path, monkeypatch):
    """BUG-019: Khi chạy AI: Gán nhãn lại:
    - Nếu nhãn mới giống nhãn trước đó -> không đánh dấu stale_steps / stale_reason.
    - Nếu nhãn mới khác nhãn trước đó -> đánh dấu stale các phần sau đã có nội dung (không báo oan judge khi judge=None).
    - Chạy lại từng phần hoặc sửa tay + lưu version / duyệt xuất sẽ gỡ stale tương ứng."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)

    class SwitchableLabelClient(MockClient):
        def __init__(self, c, forced_label: str | None = None):
            super().__init__(c)
            self.forced_label = forced_label

        def _mock_label(self, ctx, attempt):
            res = super()._mock_label(ctx, attempt)
            if self.forced_label:
                res["label"] = self.forced_label
                for p in res.get("per_doc") or []:
                    p["label"] = self.forced_label
            return res

    # 0. File mới tinh chưa có nhãn/extract/abstract: chạy only_step='label' không được báo stale
    client_init = SwitchableLabelClient(cfg)
    out_fresh = process_file(inp, cfg, client_init, only_step="label")
    assert out_fresh["label_changed"] is False
    assert out_fresh["state"]["stale_steps"] == []
    assert out_fresh["state"]["stale_reason"] is None

    # Chạy đủ pipeline để file có nháp hoàn chỉnh (extract + abstract, judge=None)
    out_full = process_file(inp, cfg, client_init, force=True, restart=True)
    orig_label = out_full["state"]["label"]["value"]
    alt_label = "chính luận" if orig_label != "chính luận" else "khoa học"
    ws = FileWorkspace(cfg.work_dir, inp)
    assert ws.load_state()["stale_steps"] == []

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Chạy AI: Gán nhãn lại mà ra ĐÚNG nhãn trước đó -> KHÔNG báo stale_steps, label_changed=False
    same_client = SwitchableLabelClient(cfg, forced_label=orig_label)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: same_client)
    r_same = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_same.status_code == 200
    d_same = r_same.get_json()
    assert d_same["ok"] is True
    assert d_same["label_changed"] is False
    assert d_same["previous_label"] == orig_label
    assert d_same["new_label"] == orig_label
    assert d_same["state"]["stale_steps"] == []
    assert d_same["state"]["stale_reason"] is None

    # 2. Chạy AI: Gán nhãn lại ra nhãn KHÁC trước đó -> chỉ báo cần chỉnh sửa abstract
    #    (KHÔNG đánh dấu oan extract theo BUG-083 vì extract độc lập với phong cách, và KHÔNG báo judge vì judge=None)
    diff_client = SwitchableLabelClient(cfg, forced_label=alt_label)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: diff_client)
    r_diff = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_diff.status_code == 200
    d_diff = r_diff.get_json()
    assert d_diff["ok"] is True
    assert d_diff["label_changed"] is True
    assert d_diff["previous_label"] == orig_label
    assert d_diff["new_label"] == alt_label
    assert d_diff["state"]["label"]["value"] == alt_label
    assert d_diff["state"]["stale_steps"] == ["abstract"]
    assert orig_label in d_diff["state"]["stale_reason"]
    assert alt_label in d_diff["state"]["stale_reason"]

    # 3. Nếu đang có stale ['abstract'] (do chạy extract) mà chạy lại AI: Gán nhãn lại cùng nhãn -> KHÔNG làm mất stale ['abstract']
    r_ext = tc.post("/api/file/M54629/rerun", json={"step": "extract", "mock": True})
    assert r_ext.status_code == 200
    assert r_ext.get_json()["state"]["stale_steps"] == ["abstract"]
    r_same_after_ext = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_same_after_ext.status_code == 200
    assert r_same_after_ext.get_json()["label_changed"] is False
    assert r_same_after_ext.get_json()["state"]["stale_steps"] == ["abstract"]

    # 4. Nếu sửa tay abstract và Lưu version (create_version=True) -> gỡ 'abstract' khỏi stale_steps
    st_now = ws.load_state()
    abs_words = st_now["abstract"]["text"].split()
    edited_abs = " ".join(abs_words[:-2]).rstrip(".,;:") + "."
    r_save = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_label,
            "extract": st_now["extract"]["text"],
            "abstract": edited_abs,
            "auto_save": False,
        },
    )
    assert r_save.status_code == 200
    assert r_save.get_json()["state"]["stale_steps"] == []
    assert r_save.get_json()["state"]["stale_reason"] is None

    # 5. Nếu có judge sẵn và gán nhãn lại đổi nhãn sang orig_label -> stale_steps phải gồm abstract & judge (không gồm extract theo BUG-083)
    st_j = ws.load_state()
    st_j["judge"] = {"average": 4.5, "relevance": 4.5, "coherence": 4.5, "consistency": 4.5, "fluency": 4.5}
    ws.save_state(st_j)
    back_client = SwitchableLabelClient(cfg, forced_label=orig_label)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: back_client)
    r_back = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_back.status_code == 200
    assert r_back.get_json()["label_changed"] is True
    assert r_back.get_json()["state"]["stale_steps"] == ["abstract", "judge"]

    # Duyệt & xuất phải xóa sạch stale_steps và stale_reason
    st_fin = ws.load_state()
    r_app = tc.post(
        "/api/file/M54629/approve",
        json={
            "style": orig_label,
            "extract": st_fin["extract"]["text"],
            "abstract": st_fin["abstract"]["text"],
            "confirm_warnings": True,
        },
    )
    assert r_app.status_code == 200
    assert r_app.get_json()["state"]["stale_steps"] == []
    assert r_app.get_json()["state"]["stale_reason"] is None


def test_bug_019_frontend_relabel_stale_contract():
    """BUG-019: Giao diện HTML/JS/CSS có đầy đủ cảnh báo đổi nhãn, câu hỏi và nút chạy lại Bản trích chọn & Bản biên soạn."""
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    for elem_id in (
        'id="label-stale-prompt"',
        'id="card-extract"',
        'id="card-abstract"',
        'id="stale-badge-extract"',
        'id="stale-badge-abstract"',
        'id="stale-badge-judge"',
    ):
        assert elem_id in html, f"Thiếu {elem_id} trong index.html"

    editor_js = read_frontend_source("editor")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "label_changed" in editor_js
    assert "STALE_PART_NAMES_VI" in editor_js
    assert "card-stale" in editor_js
    assert "stale_reason" in editor_js
    assert "extract_abstract" in editor_js and "extract_abstract" in sidebar_js
    assert "data-stale-rerun" in editor_js and "data-stale-dismiss" in editor_js
    assert "onStyleChange" in editor_js and "onStyleChange" in app_js


def test_bug_019_style_change_prompts_and_extract_abstract_action(tmp_path, monkeypatch):
    """BUG-019: Đổi phong cách thủ công (auto-save) tự đánh dấu stale; nút 'extract_abstract' chạy lại cả Trích chọn + Biên soạn và gỡ stale."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    init_client = MockClient(cfg)
    out_full = process_file(inp, cfg, init_client, force=True, restart=True)
    orig_style = out_full["state"]["label"]["value"]
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"

    ws = FileWorkspace(cfg.work_dir, inp)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Đổi phong cách thủ công qua /save (auto_save=True) -> chỉ đánh dấu abstract cần sửa (không đánh dấu oan extract theo BUG-083)
    st0 = ws.load_state()
    r_chg = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": st0["extract"]["text"],
            "abstract": st0["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_chg.status_code == 200
    d_chg = r_chg.get_json()
    assert d_chg["saved_new_version"] is False
    assert d_chg["state"]["stale_steps"] == ["abstract"]
    assert orig_style in d_chg["state"]["stale_reason"]
    assert alt_style in d_chg["state"]["stale_reason"]

    # 2. Đổi ngược về phong cách gốc của snapshot sạch (v001) -> tự bỏ stale_steps
    r_rev = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": st0["extract"]["text"],
            "abstract": st0["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_rev.status_code == 200
    assert r_rev.get_json()["state"]["stale_steps"] == []
    assert r_rev.get_json()["state"]["stale_reason"] is None

    # 3. Đổi sang phong cách mới rồi bấm nút chạy lại cả Bản trích chọn & Bản biên soạn (step='extract_abstract')
    tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": st0["extract"]["text"],
            "abstract": st0["abstract"]["text"],
            "auto_save": True,
        },
    )
    spy_client = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_client)
    r_both = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "extract_abstract",
            "style": alt_style,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_both.status_code == 200
    d_both = r_both.get_json()
    assert d_both["ok"] is True
    assert "label" not in spy_client.calls
    assert "extract" in spy_client.calls and "abstract" in spy_client.calls
    assert d_both["state"]["label"]["value"] == alt_style
    assert d_both["state"]["stale_steps"] == []
    assert d_both["state"]["stale_reason"] is None
    assert d_both["versions"][0]["source"] == "ai:extract_abstract"

    # 4. Kiểm tra nút "Giữ nguyên (không sửa)" (dismiss_stale=True) xóa được stale_steps
    r_chg2 = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": d_both["state"]["extract"]["text"],
            "abstract": d_both["state"]["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_chg2.get_json()["state"]["stale_steps"] == ["abstract"]
    r_dis = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": d_both["state"]["extract"]["text"],
            "abstract": d_both["state"]["abstract"]["text"],
            "auto_save": True,
            "dismiss_stale": True,
        },
    )
    assert r_dis.status_code == 200
    assert r_dis.get_json()["state"]["stale_steps"] == []
    assert r_dis.get_json()["state"]["stale_reason"] is None


def test_bug_020_ai_rerun_note_removed_cleanly(tmp_path, monkeypatch):
    """BUG-020 -> BUG-074: Bảo đảm #ai-note / user_note hoạt động sạch sau khi khôi phục có chủ đích,
    tách biệt hoàn toàn với #version-note, giữ nguyên 4 nút AI chạy lại và tương thích API /rerun."""
    import inspect
    from tomtat.pipeline import process_file, step_abstract, step_extract, step_judge, step_label, step_label_and_extract
    from tomtat.services.file_service import FileService
    from tomtat.web import create_app

    # 1. Hợp đồng frontend (HTML / CSS / JS): có #ai-note, tách biệt hoàn toàn với #version-note, giữ 4 nút data-rerun
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="ai-note"' in html
    assert 'id="sel-rerun-model"' in html
    assert 'id="version-note"' in html
    for step in ("all", "from_extract", "from_abstract", "judge"):
        assert f'data-rerun="{step}"' in html

    css = read_frontend_source("css")
    assert ".ai-note-input" in css and ".ai-model-select" in css

    # 2. Hợp đồng prompt và chữ ký backend
    for pname in ("label.md", "label_extract.md", "extract.md", "abstract.md", "judge.md"):
        ptxt = (PROJECT_ROOT / "prompts" / pname).read_text(encoding="utf-8")
        assert "user_note" in ptxt, f"prompts/{pname} thiếu khối user_note (BUG-074)"

    for fn in (
        process_file,
        step_label,
        step_label_and_extract,
        step_extract,
        step_abstract,
        step_judge,
        FileService.process,
        FileService.process_async,
    ):
        assert "user_note" in inspect.signature(fn).parameters

    # 3. API /rerun chạy thành công: không gửi note -> note == ""; có gửi note -> lưu vào version note
    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r1 = tc.post("/api/file/M54629/rerun", json={"step": "abstract", "mock": True, "ignore_mismatch": True})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["ok"] is True
    assert d1["versions"][0]["source"] == "ai:abstract"
    assert d1["versions"][0]["note"] == ""

    r2 = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "abstract", "note": "rút gọn câu mở đầu", "mock": True, "ignore_mismatch": True},
    )
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["ok"] is True
    assert "[Ghi chú AI] rút gọn câu mở đầu" in d2["versions"][0]["note"]


def test_bug_021_stop_single_file_rerun_via_file_stop_and_batch_stop(tmp_path, monkeypatch):
    """BUG-021: Khi bấm chạy lại AI đơn lẻ (/rerun), người dùng phải dừng được ngay qua
    /api/file/<stem>/stop hoặc /api/batch/stop mà không bị biến thành trạng thái lỗi."""
    import json
    import threading
    import time as _time
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    # 1. Tạo sẵn bản nháp hợp lệ v001 (da_co_nhap)
    process_file(inp, cfg, MockClient(cfg), force=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    assert ws.load_state()["status"] == "da_co_nhap"

    entered = threading.Event()
    unblock = threading.Event()

    class BlockingMockClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            from tomtat.llm import LLMCancelledError, get_active_cancel_event, write_log

            ev = get_active_cancel_event()
            rec = {
                "step": step,
                "attempt": attempt,
                "net_try": 1,
                "model": "mock",
                "key_label": "Mock",
                "started_at": "2026-11-20T06:30:00",
                "started_epoch": _time.time(),
                "in_progress": True,
                "phase": "calling_api",
                "status": "running",
            }
            lp = write_log(log_dir, rec)
            entered.set()
            while not unblock.is_set():
                if ev is not None and ev.wait(timeout=0.05):
                    rec.update(in_progress=False, phase="done", status="cancelled", error="Đã dừng theo yêu cầu của người dùng.")
                    write_log(log_dir, rec, log_path=lp)
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: BlockingMockClient(cfg))
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # Case A: Bấm "AI: Gán nhãn lại" rồi dừng bằng /api/file/M54629/stop
    res_box: dict = {}

    def _run_rerun(payload):
        t0 = _time.time()
        resp = tc.post("/api/file/M54629/rerun", json=payload)
        res_box["elapsed"] = _time.time() - t0
        res_box["status_code"] = resp.status_code
        res_box["body"] = resp.get_json()

    th = threading.Thread(target=_run_rerun, args=({"step": "label", "mock": True},), daemon=True)
    th.start()
    assert entered.wait(timeout=2.0), "Rerun không bắt đầu kịp thời"

    # Khi đang chạy, /api/files, /api/batch/status và /api/file/<stem>/logs đều phải thấy M54629 đang chạy
    files_info = tc.get("/api/files").get_json()
    assert "M54629" in files_info["running_stems"]
    bst_info = tc.get("/api/batch/status").get_json()
    assert "M54629" in bst_info["rerun_running"]
    logs_live = tc.get("/api/file/M54629/logs").get_json()
    assert "M54629" in logs_live["running_stems"]

    r_stop = tc.post("/api/file/M54629/stop")
    assert r_stop.status_code == 200
    assert r_stop.get_json()["stopped"] is True

    th.join(timeout=2.0)
    assert not th.is_alive(), "Luồng rerun phải dừng ngay lập tức khi bấm Dừng"
    assert res_box["status_code"] == 200
    assert res_box["elapsed"] < 1.5
    body = res_box["body"]
    assert body["cancelled"] is True
    assert body["ok"] is False
    # Không được rơi vào trạng thái 'loi', giữ nguyên trạng thái nháp hợp lệ trước đó
    assert body["state"]["status"] == "da_co_nhap"
    assert body["state"]["current_step"] is None
    assert body["state"]["error_message"] is None

    # Log phải được đóng thành status='cancelled', không bị kẹt in_progress=True
    latest_log = json.loads(sorted(ws.logs_dir.glob("*.json"))[-1].read_text(encoding="utf-8"))
    assert latest_log["in_progress"] is False
    assert latest_log["status"] == "cancelled"

    # Case B: Bấm "AI: Chạy lại cả bài" (restart=True) rồi dừng bằng nút Dừng chung (/api/batch/stop)
    entered.clear()
    res_box.clear()
    th2 = threading.Thread(target=_run_rerun, args=({"step": "all", "restart": True, "mock": True},), daemon=True)
    th2.start()
    assert entered.wait(timeout=2.0)

    r_bstop = tc.post("/api/batch/stop")
    assert r_bstop.status_code == 200
    assert "M54629" in r_bstop.get_json()["stopped_stems"]

    th2.join(timeout=2.0)
    assert not th2.is_alive()
    assert res_box["status_code"] == 200
    body2 = res_box["body"]
    assert body2["cancelled"] is True
    assert body2["state"]["status"] == "chua_xu_ly"
    assert body2["state"]["current_step"] is None
    assert body2["state"]["error_message"] is None
    # Version v001 trước đó vẫn còn nguyên để rollback nếu cần
    assert any(v["version"] == 1 for v in body2["versions"])

    # Khóa stem phải được giải phóng hoàn toàn -> có thể chạy lại ngay sau khi dừng
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: MockClient(cfg))
    r_next = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_next.status_code == 200
    assert r_next.get_json()["ok"] is True


def test_bug_021_batch_stop_cancels_inflight_file_cleanly(tmp_path, monkeypatch):
    """BUG-021: Khi đang chạy batch và bấm /api/batch/stop, file đang chạy dở phải dừng ngay,
    không bị tính vào done_count hay errors."""
    import threading
    import time as _time
    from tomtat.llm import LLMCancelledError, MockClient, get_active_cancel_event
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()

    class BlockingBatchClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            ev = get_active_cancel_event()
            entered.set()
            while not unblock.is_set():
                if ev is not None and ev.wait(timeout=0.05):
                    raise LLMCancelledError("Đã dừng.")
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: BlockingBatchClient(cfg)
    tc = app.test_client()

    r_start = tc.post("/api/batch/start", json={"stems": ["M54629"], "concurrency": 1, "mock": True})
    assert r_start.get_json()["ok"] is True
    assert entered.wait(timeout=2.0)

    r_stop = tc.post("/api/batch/stop")
    assert r_stop.status_code == 200
    assert "M54629" in r_stop.get_json()["stopped_stems"]

    deadline = _time.time() + 2.0
    st = {}
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["active"]:
            break
        _time.sleep(0.03)
    unblock.set()

    assert st["active"] is False
    assert st["stopped"] is True
    assert st["done_count"] == 0
    assert st["err_count"] == 0
    assert "M54629" in st["cancelled"]


def test_bug_021_frontend_stop_buttons_contract():
    """BUG-021: Giao diện HTML/CSS/JS phải hiển thị nút Dừng cả ở thanh AI chạy lại (#btn-stop-file-ai),
    cột trái (#btn-stop-batch + #batch-progress) và trên dòng file đang chạy (.btn-stop-item)."""
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-stop-file-ai"' in html
    assert 'id="btn-stop-batch"' in html
    assert 'id="batch-progress"' in html

    css = read_frontend_source("css")
    assert ".btn-stop-ai" in css
    assert ".btn-stop-item" in css

    state_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").read_text(encoding="utf-8")
    assert "STOPPING_STEMS" in state_js
    assert "BATCH_ACTIVE" in state_js

    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "registerStopFileHandler" in sidebar_js
    assert "syncRunningProgressBar" in sidebar_js
    assert "btn-stop-item" in sidebar_js and "data-stop-stem" in sidebar_js

    editor_js = read_frontend_source("editor")
    assert "stopFileAI" in editor_js
    assert "btn-stop-file-ai" in editor_js
    assert "/stop" in editor_js
    assert "data.cancelled" in editor_js
    assert "registerStopFileHandler(stopFileAI)" in editor_js

    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    assert "syncRunningProgressBar" in batch_js
    assert "STOPPING_STEMS" in batch_js

    modals_js = read_frontend_source("modals")
    assert 'lg.status === "cancelled"' in modals_js

    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "btn-stop-file-ai" in app_js
    assert "stopFileAI" in app_js
    assert "startBatchPollingFallback" in app_js


def test_bug_025_rollback_clears_stale_steps_and_stale_reason(tmp_path, monkeypatch):
    """BUG-025: Khi rollback về bất kỳ version cũ nào (kể cả version từng được tạo sau ai:extract / ai:label
    có stale_steps + stale_reason), state sau rollback và version restore mới tuyệt đối không được hiện
    cảnh báo stale ('Bản trích chọn vừa được AI tạo lại...')."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)

    # 1. Tạo v001 sạch, sau đó chạy lại chỉ bước extract -> tạo v002 có stale_steps=['abstract']
    process_file(inp, cfg, client, force=True, restart=True)
    process_file(inp, cfg, client, only_step="extract")
    ws = FileWorkspace(cfg.work_dir, inp)
    v2 = ws.get_draft_version(2)
    assert v2 is not None
    assert v2["source"] == "ai:extract"
    assert v2["stale_steps"] == ["abstract"]
    assert "Bản trích chọn" in (v2.get("stale_reason") or "")

    # 2. Chạy tiếp bước abstract -> tạo v003 sạch stale_steps
    process_file(inp, cfg, client, only_step="abstract")
    assert ws.load_state()["stale_steps"] == []

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 3. Rollback về v002 (từng có stale_steps=['abstract']) -> stale_steps & stale_reason phải trống hoàn toàn
    r_rb1 = tc.post("/api/file/M54629/restore", json={"version": 2})
    assert r_rb1.status_code == 200
    d_rb1 = r_rb1.get_json()
    assert d_rb1["ok"] is True
    assert d_rb1["restored_from"] == 2
    assert d_rb1["state"]["stale_steps"] == []
    assert d_rb1["state"]["stale_reason"] is None
    v4 = d_rb1["versions"][0]
    assert v4["source"] == "restore"
    assert v4["stale_steps"] == []
    assert v4["stale_reason"] is None

    # 4. Nếu state hiện tại đang có stale_steps (do đổi phong cách) rồi rollback về v001 -> cũng phải sạch stale
    st_now = ws.load_state()
    r_chg = tc.post(
        "/api/file/M54629/save",
        json={
            "style": "chính luận" if st_now["label"]["value"] != "chính luận" else "khoa học",
            "extract": st_now["extract"]["text"],
            "abstract": st_now["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_chg.status_code == 200
    assert r_chg.get_json()["state"]["stale_steps"]

    r_rb2 = tc.post("/api/file/M54629/restore", json={"version": 1})
    assert r_rb2.status_code == 200
    d_rb2 = r_rb2.get_json()
    assert d_rb2["state"]["stale_steps"] == []
    assert d_rb2["state"]["stale_reason"] is None


def test_bug_026_manual_style_edit_updates_label_reason_and_preserves_through_rerun(tmp_path, monkeypatch):
    """BUG-026: Khi người duyệt chỉnh sửa phong cách thủ công (và chạy lại Trích chọn & Biên soạn),
    phần ghi chú giải thích (`label.reason`), `confidence`, `per_doc`, `model_used` và cờ cảnh báo AI
    phải cập nhật đồng bộ theo phong cách mới, không giữ nguyên giải thích của phong cách cũ;
    đồng thời vẫn bảo toàn `model_label`/`ai_confidence` cho `learned_memory.json` và khôi phục được khi quay lại nhãn AI."""
    from tomtat.llm import MockClient
    from tomtat.memory import load_memory
    from tomtat.pipeline import LABEL_REVIEW_FLAG, process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    orig_style = "báo chí - công luận"
    alt_style = "khoa học"
    old_ai_reason = "Văn bản thuộc phong cách báo chí - công luận do mang hình thức bài tường thuật sự kiện."

    class CustomLabelClient(MockClient):
        def _mock_label(self, ctx, attempt):
            data = ctx["data"]
            per = [
                {"doc": d["n"], "label": orig_style, "reason": f"VB {d['n']} là bài báo tường thuật."}
                for d in data["docs"]
            ]
            return {
                "label": orig_style,
                "per_doc": per,
                "confidence": "trung_binh",
                "reason": old_ai_reason,
            }

    ai_client = CustomLabelClient(cfg)
    out1 = process_file(inp, cfg, ai_client, force=True, restart=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    st1 = out1["state"]
    assert st1["label"]["value"] == orig_style
    assert st1["label"]["reason"] == old_ai_reason
    assert st1["label"]["confidence"] == "trung_binh"
    assert st1["label"]["model_used"] == "mock"
    assert LABEL_REVIEW_FLAG in st1["flags"]

    app = create_app(cfg, mock=True)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: CustomLabelClient(c))
    tc = app.test_client()

    # 1. Đổi phong cách thủ công qua /save (auto_save=True) -> reason/confidence/model_used/per_doc/flags phải cập nhật ngay
    r_save = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": st1["extract"]["text"],
            "abstract": st1["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_save.status_code == 200
    lb_manual = r_save.get_json()["state"]["label"]
    assert lb_manual["value"] == alt_style
    assert lb_manual["manual_edited"] is True
    assert lb_manual["confidence"] == "thu_cong"
    assert lb_manual["model_used"] is None
    assert lb_manual["per_doc"] == []
    assert old_ai_reason not in lb_manual["reason"]
    assert alt_style in lb_manual["reason"]
    assert orig_style in lb_manual["reason"]
    assert lb_manual["model_label"] == orig_style
    assert lb_manual["ai_confidence"] == "trung_binh"
    assert LABEL_REVIEW_FLAG not in r_save.get_json()["state"]["flags"]

    # 2. Chạy lại cả 2 bản trích chọn & biên soạn (extract_abstract) -> tạo version mới và KHÔNG khôi phục reason/model cũ
    r_rerun = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "extract_abstract",
            "style": alt_style,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_rerun.status_code == 200
    d_rerun = r_rerun.get_json()
    assert d_rerun["versions"][0]["source"] == "ai:extract_abstract"
    lb_after = d_rerun["state"]["label"]
    assert lb_after["value"] == alt_style
    assert lb_after["manual_edited"] is True
    assert lb_after["confidence"] == "thu_cong"
    assert lb_after["model_used"] is None
    assert lb_after["per_doc"] == []
    assert old_ai_reason not in lb_after["reason"]
    assert alt_style in lb_after["reason"]
    assert LABEL_REVIEW_FLAG not in d_rerun["state"]["flags"]

    # 3. GET /api/file/<stem> không được backfill nhầm model_used='mock' từ log cũ lên label khi đã manual_edited
    d_detail = tc.get("/api/file/M54629").get_json()
    assert d_detail["state"]["label"]["model_used"] is None
    assert d_detail["state"]["label"]["reason"] == lb_after["reason"]

    # 4. Đổi ngược về phong cách ban đầu của AI -> khôi phục đúng reason, confidence, per_doc, model_used & flag AI gốc
    r_revert = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": d_rerun["state"]["extract"]["text"],
            "abstract": d_rerun["state"]["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_revert.status_code == 200
    d_rev = r_revert.get_json()
    assert d_rev["state"]["label"]["value"] == orig_style
    assert d_rev["state"]["label"]["manual_edited"] is False
    assert d_rev["state"]["label"]["reason"] == old_ai_reason
    assert d_rev["state"]["label"]["confidence"] == "trung_binh"
    assert d_rev["state"]["label"]["model_used"] == "mock"
    assert len(d_rev["state"]["label"]["per_doc"]) == len(st1["label"]["per_doc"])
    assert LABEL_REVIEW_FLAG in d_rev["state"]["flags"]

    # 5. Gửi trực tiếp /rerun extract_abstract với style mới (không qua /save trước) -> cũng phải đồng bộ label
    r_direct = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "extract_abstract",
            "style": alt_style,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_direct.status_code == 200
    lb_dir = r_direct.get_json()["state"]["label"]
    assert lb_dir["value"] == alt_style
    assert lb_dir["manual_edited"] is True
    assert old_ai_reason not in lb_dir["reason"]
    assert alt_style in lb_dir["reason"]

    # 6. process_file(..., restart=False) phải tôn trọng nhãn thủ công (confidence='thu_cong'), không chạy đè step_label
    spy_resume = CustomLabelClient(cfg)
    out_resume = process_file(inp, cfg, spy_resume, force=True, restart=False)
    assert "label" not in spy_resume.calls
    assert out_resume["state"]["label"]["value"] == alt_style
    assert out_resume["state"]["label"]["manual_edited"] is True

    # 7. Duyệt & xuất vẫn ghi nhận được vào learned_memory (AI đoán orig_style -> người duyệt chốt alt_style)
    d_cur = tc.get("/api/file/M54629").get_json()["state"]
    r_app = tc.post(
        "/api/file/M54629/approve",
        json={
            "style": alt_style,
            "extract": d_cur["extract"]["text"],
            "abstract": d_cur["abstract"]["text"],
            "confirm_warnings": True,
        },
    )
    assert r_app.status_code == 200
    mem = load_memory(cfg.work_dir)
    assert any(
        c["stem"] == "M54629" and c["ai_guessed"] == orig_style and c["human_approved"] == alt_style
        for c in mem["label_corrections"]
    )

    # 8. State cũ trên đĩa từng bị lệch (value != model_label nhưng thiếu manual_edited) khi GET /api/file/<stem> phải tự sửa hiển thị
    st_legacy = ws.load_state()
    st_legacy["label"] = {
        "value": alt_style,
        "model_label": orig_style,
        "computed_majority": orig_style,
        "per_doc": st1["label"]["per_doc"],
        "confidence": "trung_binh",
        "reason": old_ai_reason,
        "model_used": "gemini-4-hydrogen",
    }
    st_legacy["flags"] = [LABEL_REVIEW_FLAG]
    ws.save_state(st_legacy)
    d_healed = tc.get("/api/file/M54629").get_json()["state"]
    assert d_healed["label"]["manual_edited"] is True
    assert d_healed["label"]["confidence"] == "thu_cong"
    assert d_healed["label"]["model_used"] is None
    assert old_ai_reason not in d_healed["label"]["reason"]
    assert alt_style in d_healed["label"]["reason"]
    assert LABEL_REVIEW_FLAG not in d_healed["flags"]

    # 9. Chạy AI: Gán nhãn lại (only_step='label') phải khôi phục chế độ AI (manual_edited=False) và cập nhật reason mới từ AI
    r_relabel = tc.post("/api/file/M54629/rerun", json={"step": "label", "mock": True})
    assert r_relabel.status_code == 200
    lb_rel = r_relabel.get_json()["state"]["label"]
    assert lb_rel["value"] == orig_style
    assert lb_rel["manual_edited"] is False
    assert lb_rel["reason"] == old_ai_reason
    assert lb_rel["confidence"] == "trung_binh"


def test_bug_026_frontend_label_sync_contract():
    """BUG-026: Frontend phải cập nhật ngay phần giải thích, độ chắc chắn, model badge và flags khi autoSaveSilent sau khi đổi phong cách."""
    editor_js = read_frontend_source("editor")
    assert "renderLabelSection" in editor_js
    assert "renderSummaryMeta" in editor_js
    assert "thu_cong" in editor_js
    assert "refreshLabel" in editor_js
    assert "store.CURRENT_STATE.flags = data.state.flags || []" in editor_js


def test_bug_029_single_file_rerun_waits_when_batch_full_and_never_creates_extra_thread(tmp_path, monkeypatch):
    """BUG-029: Khi batch đang chạy đủ 3/3 luồng, bấm 1 trong 5 nút AI (async hoặc sync) ở file đang xem
    không được tạo luồng thứ 4 mà phải xếp hàng chờ; ngay khi 1 trong 3 luồng kia xong thì đến lượt ngay
    (trước các file chưa chạy của batch)."""
    import threading
    import time as _time
    from pathlib import Path
    import tomtat.services.batch_service as bs
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 3
    cfg["max_workers"] = 3
    monkeypatch.setattr(cfg, "reload", lambda: None)
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [f"k{i}" for i in range(10)])

    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    all_stems = ["F1", "F2", "F3", "F4", "R1", "R2"]
    for s in all_stems:
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)

    state_lock = threading.Lock()
    active_stems: set[str] = set()
    start_order: list[str] = []
    peak_active = {"n": 0}
    gates: dict[str, threading.Event] = {s: threading.Event() for s in all_stems}
    entered: dict[str, threading.Event] = {s: threading.Event() for s in all_stems}
    # Cho R1, R2, F4 chạy nhanh sau khi được cấp slot; giữ F1, F2, F3 bằng gate
    for fast_s in ("F4", "R1", "R2"):
        gates[fast_s].set()

    def fake_process_file(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        with state_lock:
            active_stems.add(stem)
            start_order.append(stem)
            peak_active["n"] = max(peak_active["n"], len(active_stems))
        entered[stem].set()
        gates[stem].wait(timeout=5.0)
        ws = FileWorkspace(cfg_.work_dir, Path(docx_path))
        st = ws.load_state()
        st["status"] = "da_co_nhap"
        st["label"] = {"value": "khoa học", "confidence": "cao"}
        st["extract"] = {"text": "Câu 1.", "words": 2, "selections": {"1": [1]}}
        st["abstract"] = {"text": "Tóm tắt.", "words": 2}
        ws.save_state(st)
        with state_lock:
            active_stems.discard(stem)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_process_file)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: object())

    # FileService.process gọi thẳng pipeline.process_file -> patch cả tomtat.pipeline.process_file
    import tomtat.pipeline as pl_mod
    monkeypatch.setattr(pl_mod, "process_file", fake_process_file)

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # 1. Khởi động batch 4 file (3 luồng chạy song song: F1, F2, F3; F4 chờ trong batch)
    r_start = tc.post("/api/batch/start", json={"stems": ["F1", "F2", "F3", "F4"], "concurrency": "auto", "mock": True})
    assert r_start.status_code == 200 and r_start.get_json()["ok"] is True
    for s in ("F1", "F2", "F3"):
        assert entered[s].wait(timeout=3.0), f"{s} không chạy"

    with state_lock:
        assert len(active_stems) == 3

    # 2. Đang chạy đủ 3/3 luồng -> bấm nút AI ở R1 (async=True) và R2 (sync trong thread)
    r_q1 = tc.post("/api/file/R1/rerun", json={"step": "abstract", "async": True, "mock": True})
    assert r_q1.status_code == 202
    d_q1 = r_q1.get_json()
    assert d_q1["ok"] is True
    assert d_q1["accepted"] is True
    assert d_q1["queued"] is True
    assert d_q1["queue_position"] == 1
    assert d_q1["active_workers"] == 3
    assert d_q1["allowed_workers"] == 3

    sync_res: dict = {}

    def _run_sync_r2():
        resp = tc.post("/api/file/R2/rerun", json={"step": "label", "mock": True})
        sync_res["status_code"] = resp.status_code
        sync_res["body"] = resp.get_json()

    th_r2 = threading.Thread(target=_run_sync_r2, daemon=True)
    th_r2.start()

    # Đợi R2 vào hàng chờ
    deadline = _time.time() + 3.0
    bst = {}
    while _time.time() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if bst.get("queued_rerun_stems") == ["R1", "R2"]:
            break
        _time.sleep(0.02)

    assert bst["queued_rerun_stems"] == ["R1", "R2"]
    assert bst["queued_rerun_positions"] == {"R1": 1, "R2": 2}
    assert bst["active_worker_count"] == 3
    assert bst["allowed_workers"] == 3

    # Tuyệt đối không tạo luồng thứ 4 -> R1, R2, F4 chưa được phép chạy
    _time.sleep(0.15)
    assert not entered["R1"].is_set()
    assert not entered["R2"].is_set()
    assert not entered["F4"].is_set()
    assert peak_active["n"] == 3

    # /api/files, /api/file/R1/logs và khóa sửa/lưu/rollback/duyệt (409) đều phản ánh trạng thái chờ lượt
    files_info = tc.get("/api/files").get_json()
    assert files_info["queued_rerun_stems"] == ["R1", "R2"]
    assert files_info["queued_rerun_positions"] == {"R1": 1, "R2": 2}
    logs_r1 = tc.get("/api/file/R1/logs").get_json()
    assert "R1" in logs_r1["queued_rerun_stems"]
    assert tc.post("/api/file/R1/save", json={"style": "khoa học", "extract": "x", "abstract": "y"}).status_code == 409
    assert tc.post("/api/file/R1/restore", json={"version": 1}).status_code == 409
    assert tc.post("/api/file/R1/approve", json={"style": "khoa học", "extract": "x", "abstract": "y"}).status_code == 409
    # Bấm trùng lại nút AI trên chính file R1 đang chờ cũng phải bị chặn 409
    assert tc.post("/api/file/R1/rerun", json={"step": "abstract", "async": True, "mock": True}).status_code == 409

    # 3. Khi F1 xong -> R1 phải lập tức lấy slot vừa trống (trước F4 của batch), tổng luồng vẫn <= 3
    gates["F1"].set()
    assert entered["R1"].wait(timeout=3.0), "R1 không chạy ngay khi F1 hoàn thành"
    assert not entered["F4"].is_set(), "F4 không được chen trước R1 đang đợi"
    assert peak_active["n"] == 3

    # 4. Khi F2 xong -> R2 lấy slot tiếp theo, hoàn tất thread sync
    gates["F2"].set()
    assert entered["R2"].wait(timeout=3.0), "R2 không chạy ngay khi F2 hoàn thành"
    th_r2.join(timeout=3.0)
    assert not th_r2.is_alive()
    assert sync_res["status_code"] == 200
    assert sync_res["body"]["ok"] is True
    assert peak_active["n"] == 3

    # 5. Mở F3 -> F4 chạy và toàn bộ batch + rerun hoàn tất sạch sẽ, đỉnh luồng luôn == 3
    gates["F3"].set()
    assert entered["F4"].wait(timeout=3.0)
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if not bst["active"] and not bst["all_running"] and not bst["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    assert not bst["active"]
    assert bst["done_count"] == 4
    assert bst["err_count"] == 0
    assert peak_active["n"] == 3
    assert bst["recent_rerun_results"]["R1"]["ok"] is True
    assert bst["recent_rerun_results"]["R2"]["ok"] is True
    assert start_order.index("R1") < start_order.index("F4")
    assert start_order.index("R2") < start_order.index("F4")


def test_bug_029_multiple_single_reruns_and_explicit_batch_concurrency_respected(tmp_path, monkeypatch):
    """BUG-029:
    1) Không có batch: bấm AI trên 5 file cùng lúc vẫn chỉ chạy tối đa 3 luồng (workers=3), file 4-5 phải chờ.
    2) Batch chạy với concurrency=2 (dù config cho phép 3): rerun file đơn lẻ cũng chỉ tối đa 2 luồng và chờ lượt.
    3) Bấm nút AI trên file vốn đang nằm trong hàng đợi batch (_batch_pending) không gây lỗi đụng độ batch.
    4) 2 rerun đang chạy sẵn rồi mới bấm Chạy batch -> tổng luồng batch + rerun vẫn <= 3.
    """
    import threading
    import time as _time
    from pathlib import Path
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 3
    cfg["max_workers"] = 3
    monkeypatch.setattr(cfg, "reload", lambda: None)
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: [f"k{i}" for i in range(10)])

    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    for s in ("S1", "S2", "S3", "S4", "S5", "B1", "B2", "B3", "B4"):
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)

    lock = threading.Lock()
    tracker = {"cur": 0, "peak": 0}
    b_gates: dict[str, threading.Event] = {}
    b_entered: dict[str, threading.Event] = {}

    def slow_process(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        with lock:
            tracker["cur"] += 1
            tracker["peak"] = max(tracker["peak"], tracker["cur"])
        if stem in b_entered:
            b_entered[stem].set()
        if stem in b_gates:
            b_gates[stem].wait(timeout=5.0)
        else:
            _time.sleep(0.12)
        ws = FileWorkspace(cfg_.work_dir, Path(docx_path))
        st = ws.load_state()
        st["status"] = "da_co_nhap"
        st["label"] = {"value": "khoa học", "confidence": "cao"}
        st["extract"] = {"text": "Câu 1.", "words": 2, "selections": {"1": [1]}}
        st["abstract"] = {"text": "Tóm tắt.", "words": 2}
        ws.save_state(st)
        with lock:
            tracker["cur"] -= 1
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", slow_process)
    monkeypatch.setattr(pl_mod, "process_file", slow_process)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: object())

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # 1. Không chạy batch, gửi 5 rerun đồng thời -> peak <= 3 (đạt đúng 3, không bao giờ 4-5)
    for s in ("S1", "S2", "S3", "S4", "S5"):
        r = tc.post(f"/api/file/{s}/rerun", json={"step": "abstract", "async": True, "mock": True})
        assert r.status_code == 202
        if s in ("S4", "S5"):
            assert r.get_json()["queued"] is True

    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.03)
    assert tracker["peak"] == 3
    for s in ("S1", "S2", "S3", "S4", "S5"):
        assert st["recent_rerun_results"][s]["ok"] is True

    # 2. Batch chạy với concurrency=2 (khi max_workers=3) + rerun file B4 vốn đang nằm trong hàng đợi batch
    tracker["cur"] = 0
    tracker["peak"] = 0
    b_gates.clear()
    b_entered.clear()
    for s in ("B1", "B2", "B3", "B4", "S1"):
        b_gates[s] = threading.Event()
        b_entered[s] = threading.Event()
    b_gates["B3"].set()
    b_gates["B4"].set()
    b_gates["S1"].set()

    r_b = tc.post("/api/batch/start", json={"stems": ["B1", "B2", "B3", "B4"], "concurrency": 2, "mock": True})
    assert r_b.get_json()["ok"] is True
    assert b_entered["B1"].wait(timeout=3.0)
    assert b_entered["B2"].wait(timeout=3.0)

    # S1 và B4 (đang chờ trong batch) bấm rerun -> cả 2 phải vào hàng chờ với allowed_workers=2
    r_s1 = tc.post("/api/file/S1/rerun", json={"step": "label", "async": True, "mock": True}).get_json()
    r_b4 = tc.post("/api/file/B4/rerun", json={"step": "all", "async": True, "mock": True}).get_json()
    assert r_s1["queued"] is True and r_s1["allowed_workers"] == 2
    assert r_b4["queued"] is True and r_b4["allowed_workers"] == 2
    _time.sleep(0.1)
    assert tracker["peak"] == 2, f"Batch concurrency=2 nhưng lại chạy {tracker['peak']} luồng!"

    b_gates["B1"].set()
    b_gates["B2"].set()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st2 = tc.get("/api/batch/status").get_json()
        if not st2["active"] and not st2["all_running"] and not st2["queued_rerun_stems"]:
            break
        _time.sleep(0.03)
    assert tracker["peak"] == 2
    assert st2["done_count"] == 4
    assert st2["err_count"] == 0

    # 3. 2 rerun đang chạy sẵn -> bấm batch 3 file -> tổng luồng đồng thời <= 3
    tracker["cur"] = 0
    tracker["peak"] = 0
    b_gates.clear()
    b_entered.clear()
    for s in ("S1", "S2", "B1"):
        b_gates[s] = threading.Event()
        b_entered[s] = threading.Event()
    for s in ("B2", "B3"):
        b_gates[s] = threading.Event()
        b_entered[s] = threading.Event()
        b_gates[s].set()

    assert tc.post("/api/file/S1/rerun", json={"step": "abstract", "async": True, "mock": True}).get_json()["queued"] is False
    assert tc.post("/api/file/S2/rerun", json={"step": "abstract", "async": True, "mock": True}).get_json()["queued"] is False
    assert b_entered["S1"].wait(timeout=3.0)
    assert b_entered["S2"].wait(timeout=3.0)

    tc.post("/api/batch/start", json={"stems": ["B1", "B2", "B3"], "concurrency": 3, "mock": True})
    assert b_entered["B1"].wait(timeout=3.0)
    _time.sleep(0.12)
    assert not b_entered["B2"].is_set(), "B2 không được chạy khi S1, S2, B1 đã đủ 3 luồng"
    assert tracker["peak"] == 3

    b_gates["B1"].set()
    b_gates["S1"].set()
    b_gates["S2"].set()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st3 = tc.get("/api/batch/status").get_json()
        if not st3["active"] and not st3["all_running"] and not st3["queued_rerun_stems"]:
            break
        _time.sleep(0.03)
    assert tracker["peak"] == 3
    assert st3["done_count"] == 3 and st3["err_count"] == 0


def test_bug_029_cancel_queued_rerun_and_frontend_queue_contract(tmp_path, monkeypatch):
    """BUG-029: Bấm Dừng AI khi file đang chờ lượt trong hàng chờ phải hủy ngay không gọi AI,
    và frontend HTML/CSS/JS có đầy đủ trạng thái hàng chờ & xử lý bất đồng bộ."""
    import threading
    import time as _time
    from pathlib import Path
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 1
    cfg["max_workers"] = 1
    monkeypatch.setattr(cfg, "reload", lambda: None)

    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    for s in ("F1", "Q1", "Q2"):
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)

    f1_entered = threading.Event()
    f1_release = threading.Event()
    called_stems: list[str] = []

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        called_stems.append(stem)
        if stem == "F1":
            f1_entered.set()
            f1_release.wait(timeout=5.0)
        return {"skipped": False, "state": {"status": "da_co_nhap"}}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: object())

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # 1. F1 chiếm trọn 1/1 slot -> Q1 (#1), Q2 (#2) vào hàng chờ
    tc.post("/api/batch/start", json={"stems": ["F1"], "concurrency": 1, "mock": True})
    assert f1_entered.wait(timeout=3.0)
    r_q1 = tc.post("/api/file/Q1/rerun", json={"step": "abstract", "async": True, "mock": True}).get_json()
    r_q2 = tc.post("/api/file/Q2/rerun", json={"step": "label", "async": True, "mock": True}).get_json()
    assert r_q1["queued"] is True and r_q1["queue_position"] == 1
    assert r_q2["queued"] is True and r_q2["queue_position"] == 2

    # 2. Hủy Q1 khi đang chờ -> Q1 thoát hàng chờ ngay, Q2 lên #1, không gọi AI cho Q1
    r_stop_q1 = tc.post("/api/file/Q1/stop").get_json()
    assert r_stop_q1["stopped"] is True
    assert r_stop_q1["was_queued"] is True

    bst = tc.get("/api/batch/status").get_json()
    assert bst["queued_rerun_stems"] == ["Q2"]
    assert bst["queued_rerun_positions"] == {"Q2": 1}

    # 3. Hủy toàn bộ bằng /api/batch/stop -> Q2 cũng được hủy khỏi hàng chờ, giải phóng F1
    r_stop_all = tc.post("/api/batch/stop").get_json()
    assert "Q2" in r_stop_all["stopped_stems"]
    f1_release.set()

    deadline = _time.time() + 4.0
    while _time.time() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if not bst["active"] and not bst["all_running"] and not bst["queued_rerun_stems"]:
            break
        _time.sleep(0.02)
    assert called_stems == ["F1"], f"Không được gọi AI cho file đã hủy trong hàng chờ: {called_stems}"

    # 4. Hợp đồng frontend
    state_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").read_text(encoding="utf-8")
    assert "QUEUED_STEMS" in state_js and "isStemBusy" in state_js
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "st-queued" in sidebar_js and "Chờ lượt" in sidebar_js
    editor_js = read_frontend_source("editor")
    assert "async: true" in editor_js and "Hủy chờ AI" in editor_js and "st-queued" in editor_js
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    assert "recent_rerun_results" in batch_js and "queued_rerun_stems" in batch_js
    modals_js = read_frontend_source("modals")
    assert "logs-queue-banner" in modals_js
    css = read_frontend_source("css")
    assert ".st-queued" in css


def test_bug_030_sidebar_click_preserves_scroll_contract_and_behavior():
    """BUG-030: Ấn chọn file ở cột bên trái (đặc biệt khi zoom trình duyệt < 100%) không được
    phá hủy DOM danh sách hay làm nhảy vị trí cuộn; renderFileList/renderDoneList/renderDocsUnits
    phải giữ nguyên vị trí cuộn và app.css tắt overflow-anchor ở các vùng cuộn động."""
    import shutil
    import subprocess

    css = read_frontend_source("css")
    for cls_name in (".file-list", ".docs-container", ".versions-list"):
        block = re.search(rf"{re.escape(cls_name)}\s*\{{[^}}]*\}}", css, re.S)
        assert block is not None, f"Thiếu block CSS {cls_name}"
        assert "overflow-anchor: none" in block.group(0), (
            f"{cls_name} phải có 'overflow-anchor: none' để tránh Chromium scroll jump khi zoom != 100%"
        )

    utils_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "utils.js").read_text(encoding="utf-8")
    assert "export function withPreservedScroll" in utils_js

    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "export function syncActiveFileItem" in sidebar_js
    assert "withPreservedScroll(ul" in sidebar_js
    assert "withPreservedScroll(doneUl" in sidebar_js

    editor_js = read_frontend_source("editor")
    assert "syncActiveFileItem" in editor_js
    assert "withPreservedScroll" in editor_js
    assert "if (!syncActiveFileItem())" in editor_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

function makeClassList(el) {{
  const set = new Set();
  return {{
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    toggle: (c, force) => {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    }},
    contains: (c) => set.has(c),
    _syncFromStr: (s) => {{
      set.clear();
      String(s || "").split(/\\s+/).filter(Boolean).forEach((c) => set.add(c));
    }},
  }};
}}

function makeEl(id = "") {{
  let _innerHTML = "";
  let _className = "";
  const el = {{
    id,
    dataset: {{}},
    style: {{}},
    children: [],
    value: "",
    textContent: "",
    disabled: false,
    scrollTop: 0,
    scrollLeft: 0,
    innerHTMLClears: 0,
    classList: null,
    get className() {{ return _className; }},
    set className(v) {{ _className = String(v || ""); el.classList._syncFromStr(_className); }},
    get innerHTML() {{ return _innerHTML; }},
    set innerHTML(v) {{
      _innerHTML = String(v || "");
      if (_innerHTML === "") {{
        el.innerHTMLClears += 1;
        el.children = [];
        // Mô phỏng trình duyệt reset scrollTop về 0 khi container bị xóa rỗng
        el.scrollTop = 0;
        el.scrollLeft = 0;
      }}
    }},
    appendChild(child) {{ el.children.push(child); return child; }},
    addEventListener() {{}},
    querySelector(sel) {{
      if (sel === ".btn-stop-item") return null;
      if (sel === ".btn-del-item") return makeEl();
      if (sel === "input") return makeEl();
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === ".file-item[data-stem]") {{
        return el.children.filter((c) => c.dataset && c.dataset.stem);
      }}
      return [];
    }},
  }};
  el.classList = makeClassList(el);
  return el;
}}

const els = new Map();
for (const id of [
  "file-list", "done-list", "filter-status", "cnt-total", "cnt-draft", "cnt-unprocessed",
  "cnt-approved", "badge-pending", "done-count", "cnt-unprocessed-wrap", "btn-clear-pending",
  "btn-clear-approved", "empty-state", "editor-pane", "cur-filename", "cur-meta", "cur-status",
  "flags-box", "label-stale-prompt", "query-box", "budget-hint", "ai-extract-ref",
  "ai-abstract-ref", "model-badge-label", "model-badge-extract", "model-badge-abstract",
  "sel-style", "label-conf", "label-reason", "label-per-doc", "txt-extract", "txt-abstract",
  "version-note", "docs-container", "m-total", "m-ext", "ext-word-inline", "m-compress",
  "m-abs", "abs-word-inline", "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio",
  "m-edit-cov", "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve",
  "judge-card", "judge-content", "versions-list", "cur-version-badge", "version-dirty-badge",
  "versions-count", "versions-count-btn", "btn-save", "btn-rollback-prev", "btn-stop-file-ai",
  "batch-progress", "btn-stop-batch", "btn-run-pending"
]) {{
  els.set(id, makeEl(id));
}}

globalThis.document = {{
  getElementById: (id) => els.get(id) || null,
  createElement: () => makeEl(),
  querySelectorAll: () => [],
  activeElement: null,
}};

const filePayloads = {{}};
for (let i = 1; i <= 30; i++) {{
  const stem = `S895${{String(i).padStart(2, "0")}}`;
  filePayloads[stem] = {{
    state: {{
      stem, file: `${{stem}}.docx`, status: "chua_xu_ly", status_vi: "Chưa xử lý",
      label: {{ value: "", reason: "" }}, extract: {{ text: "", words: 0, selections: {{}} }},
      abstract: {{ text: "", words: 0 }}, checks: {{ n_errors: 0, n_warnings: 0, metrics: {{}}, issues: [] }},
      flags: [], stale_steps: [],
    }},
    units: {{
      query: "q",
      budget: {{ total_words: 100, extract_min: 10, extract_max: 50, extract_target_low: 20, extract_target_high: 40, extract_target_mid: 30 }},
      docs: [{{ n: 1, row: 1, words: 100, units: [{{ id: 1, para: 1, words: 10, text: "Câu 1." }}] }}],
      ai_extract: "", ai_abstract: "",
    }},
    versions: [],
  }};
}}

globalThis.fetch = async (url) => {{
  const m = String(url).match(/\\/api\\/file\\/([^/]+)$/);
  const payload = m ? filePayloads[decodeURIComponent(m[1])] : null;
  return {{ ok: Boolean(payload), status: payload ? 200 : 404, json: async () => payload || {{}} }};
}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ renderFileList }} = await import("{modules_dir}/sidebar.js");
const {{ selectFile, renderDocsUnits }} = await import("{modules_dir}/editor.js");

store.FILES = Object.keys(filePayloads).map((s) => ({{
  file: `${{s}}.docx`, status: "chua_xu_ly", status_vi: "Chưa xử lý", label: "", n_errors: 0, n_warnings: 0,
}}));
store.CURRENT_STEM = "S89520";
renderFileList();

const ul = els.get("file-list");
const origNode19 = ul.children.find((li) => li.dataset.stem === "S89519");
assert.ok(origNode19);
ul.scrollTop = 1850;
ul.scrollLeft = 12;
const clearsBeforeSelect = ul.innerHTMLClears;

await selectFile("S89519");
assert.equal(ul.innerHTMLClears, clearsBeforeSelect, "selectFile không được xóa/tạo lại DOM #file-list");
assert.equal(ul.scrollTop, 1850);
assert.equal(ul.scrollLeft, 12);
assert.equal(ul.children.find((li) => li.dataset.stem === "S89519"), origNode19);
assert.equal(origNode19.classList.contains("active"), true);
assert.equal(ul.children.find((li) => li.dataset.stem === "S89520").classList.contains("active"), false);

// Ngay cả khi renderFileList() chạy lại từ SSE/loadFileList và innerHTML='' reset scrollTop=0 -> phải khôi phục lại 1850
renderFileList();
assert.equal(ul.scrollTop, 1850);
assert.equal(ul.scrollLeft, 12);

// renderDocsUnits với preserveScroll=true giữ cuộn trên cùng file, nhưng chuyển file mới phải reset về 0
const docsBox = els.get("docs-container");
docsBox.scrollTop = 420;
renderDocsUnits({{ preserveScroll: true }});
assert.equal(docsBox.scrollTop, 420);
await selectFile("S89518");
assert.equal(docsBox.scrollTop, 0);
"""
    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, f"Node test thất bại:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_bug_034_rebuild_extract_button_removed_cleanly(tmp_path, monkeypatch):
    """BUG-034: Bỏ nút #btn-rebuild-extract khỏi HTML và listener khỏi app.js,
    nhưng vẫn giữ nguyên tự động ghép qua onToggleUnit / Chọn hết / Bỏ hết và API /assemble."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.web import create_app

    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "btn-rebuild-extract" not in html
    assert "Ghép lại từ các câu đã tick" not in html
    assert 'id="txt-extract"' in html
    assert 'id="docs-container"' in html
    assert 'id="verbatim-bar"' in html

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    for js_file in static_dir.rglob("*.js"):
        assert "btn-rebuild-extract" not in js_file.read_text(encoding="utf-8"), (
            f"{js_file.name} vẫn còn tham chiếu tới #btn-rebuild-extract"
        )

    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert "assembleFromSelections" not in app_js

    editor_js = read_frontend_source("editor")
    assert "export async function onToggleUnit" in editor_js
    assert "await assembleFromSelections()" in editor_js
    assert "export async function assembleFromSelections" in editor_js

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    process_file(inp, cfg, MockClient(cfg), force=True)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_asm = tc.post(
        "/api/file/M54629/assemble",
        json={"selections": {"1": [1, 2]}, "style": "", "abstract": ""},
    )
    assert r_asm.status_code == 200
    d_asm = r_asm.get_json()
    assert d_asm["extract"].strip() != ""
    assert d_asm["selections"]["1"] == [1, 2]


def test_bug_038_no_automatic_baocao_files_generated_in_output(tmp_path):
    """BUG-038: Toàn bộ luồng Web/Batch/FileService/CLI (process, export) tuyệt đối không
    tự động tạo baocao.xlsx hay baocao.csv trong thư mục output/; chỉ lệnh `tomtat report`
    chạy thủ công mới xuất báo cáo khi được yêu cầu tường minh."""
    import argparse
    import io
    import time as _time
    from tomtat.cli import cmd_export, cmd_process, cmd_report
    from tomtat.llm import MockClient
    from tomtat.services import FileService
    from tomtat.web import create_app

    cfg = load_config()
    out_dir = tmp_path / "output"
    inp_dir = tmp_path / "input"
    cfg["paths"] = {
        "input": str(inp_dir),
        "output": str(out_dir),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(out_dir / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    inp_dir.mkdir(parents=True, exist_ok=True)
    inp_path = inp_dir / "M54629.docx"
    inp_path.write_bytes(sample_bytes)

    def _assert_no_baocao():
        assert not (out_dir / "baocao.xlsx").exists()
        assert not (out_dir / "baocao.csv").exists()

    # 1. FileService: process, save_draft, approve_and_export, restore_draft, export_batch, delete_files
    svc = FileService(cfg)
    client = MockClient(cfg)
    res = svc.process(inp_path, client, force=True)
    assert res["state"]["status"] == "da_co_nhap"
    _assert_no_baocao()

    svc.save_draft(
        stem="M54629",
        style=res["state"]["label"]["value"],
        extract=res["state"]["extract"]["text"],
        abstract=res["state"]["abstract"]["text"],
        note="Mốc 1",
        create_version=True,
    )
    _assert_no_baocao()

    appr = svc.approve_and_export(
        stem="M54629",
        style=res["state"]["label"]["value"],
        extract=res["state"]["extract"]["text"],
        abstract=res["state"]["abstract"]["text"] + " (sửa thêm)",
        confirmed_warnings=True,
    )
    assert appr["ok"] is True
    assert (out_dir / "M54629.docx").exists()
    _assert_no_baocao()

    svc.restore_draft("M54629", version=1)
    _assert_no_baocao()

    svc.export_batch(["M54629"], include_drafts=True)
    assert (out_dir / "M54629.docx").exists()
    _assert_no_baocao()

    svc.delete_files(["M54629"])
    _assert_no_baocao()

    # 2. Web API: /api/upload, /api/batch/start, /api/process-batch, /api/file/<stem>/rerun
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_up = tc.post(
        "/api/upload",
        data={"files": (io.BytesIO(sample_bytes), "M54629.docx"), "run_now": "true", "mock": "true"},
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200 and r_up.get_json()["ok"] is True
    _assert_no_baocao()

    r_batch = tc.post("/api/batch/start", json={"stems": ["M54629"], "concurrency": 1, "mock": True})
    assert r_batch.status_code == 200 and r_batch.get_json()["ok"] is True
    deadline = _time.time() + 10.0
    while _time.time() < deadline:
        if not tc.get("/api/batch/status").get_json()["active"]:
            break
        _time.sleep(0.05)
    _assert_no_baocao()

    r_pb = tc.post("/api/process-batch", json={"stems": ["M54629"], "force": True, "mock": True})
    assert r_pb.status_code == 200 and r_pb.get_json()["ok"] is True
    _assert_no_baocao()

    r_rr = tc.post("/api/file/M54629/rerun", json={"step": "abstract", "mock": True})
    assert r_rr.status_code == 200 and r_rr.get_json()["ok"] is True
    _assert_no_baocao()

    # 3. CLI process & export cũng không tự động tạo baocao.*
    rc_proc = cmd_process(
        argparse.Namespace(
            target=str(inp_dir),
            only=None,
            force=True,
            mock=True,
            workers=1,
            ignore_mismatch=False,
        ),
        cfg,
    )
    assert rc_proc == 0
    _assert_no_baocao()

    rc_exp = cmd_export(argparse.Namespace(targets=None, include_drafts=True), cfg)
    assert rc_exp == 0
    assert (out_dir / "M54629.docx").exists()
    _assert_no_baocao()

    # 4. Chỉ khi chạy thủ công `tomtat report` mới xuất báo cáo (kể cả khi bỏ paths.report)
    cfg["paths"].pop("report", None)
    rc_rep = cmd_report(argparse.Namespace(out=None), cfg)
    assert rc_rep == 0
    assert (out_dir / "baocao.xlsx").exists()
    assert (out_dir / "baocao.csv").exists()


def test_bug_042_restart_server_cleans_orphaned_running_logs_and_current_step(tmp_path):
    """BUG-042: Khi chạy lại `khoi_dong.bat` mở web server mới trong lúc web cũ đang chạy dở AI
    trên một số file (ví dụ `S87550`), sau đó bấm Chạy AI cho các file khác (`S87469`, `S87471`, `S87501`):
    1) Các file từng chạy ở web cũ nhưng hiện KHÔNG nằm trong `running_stems` của server mới tuyệt đối không được
       hiển thị là `in_progress=True` hoặc còn `current_step` ("Đang chạy trực tiếp") trong `/api/file/<stem>/logs`,
       `/api/files`, và `/api/file/<stem>`, kể cả khi `elapsed` (vd 462s) vẫn nhỏ hơn `timeout_s` (567s/900s).
    2) Bản ghi log mồ côi và `state["current_step"]` trên ổ đĩa phải được tự động đóng (`in_progress=False`,
       `status="error"`, `current_step=None`), trong khi các luồng đang chạy thật ở server mới vẫn giữ nguyên
       `in_progress=True` và `current_step`.
    3) Frontend `modals.js` chỉ hiển thị trạng thái `isThisRunning` ("Đang chạy trực tiếp") và log `in_progress`
       khi file đang xem thực sự nằm trong `runningSet` của server hiện tại.
    """
    import json
    from pathlib import Path
    import time
    from tomtat.services import FileService
    from tomtat.state import read_json
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    for s in ("S87550", "S87453", "S87469"):
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)

    svc = FileService(cfg)
    now = time.time()
    server_boot_ts = now - 55.0  # Server mới khởi động 55s trước

    # 1. Giả lập S87550 đang chạy dở bước extract ở web cũ (462s trước, timeout_s=567s -> chưa vượt stale_after_s)
    ws_old = svc.get_workspace("S87550")
    st_old = ws_old.load_state()
    st_old["status"] = "da_co_nhap"
    st_old["current_step"] = "extract"
    ws_old.save_state(st_old)
    ws_old.logs_dir.mkdir(parents=True, exist_ok=True)
    old_log_path = ws_old.logs_dir / "20261121-175910-239661_extract_3_t13.json"
    old_log_path.write_text(
        json.dumps({
            "step": "extract",
            "attempt": 3,
            "net_try": 13,
            "model": "gemini-3.8-flash",
            "key_label": "Key #11 (...SHvw)",
            "timeout_s": 567.0,
            "background": True,
            "started_at": "2026-11-21T17:59:14",
            "started_epoch": now - 462.1,
            "in_progress": True,
            "phase": "calling_api",
            "wait_s": 4.1,
            "status": "running",
        }),
        encoding="utf-8",
    )

    # 2. Giả lập S87453 cũng bị kẹt từ web cũ (còn chưa tới lượt chạy ở server mới)
    ws_old2 = svc.get_workspace("S87453")
    st_old2 = ws_old2.load_state()
    st_old2["status"] = "chua_xu_ly"
    st_old2["current_step"] = "extract"
    ws_old2.save_state(st_old2)
    ws_old2.logs_dir.mkdir(parents=True, exist_ok=True)
    old_log2_path = ws_old2.logs_dir / "20261121-180017-826194_extract_1_t1.json"
    old_log2_path.write_text(
        json.dumps({
            "step": "extract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-4-hydrogen",
            "key_label": "Key #5 (...abcd)",
            "timeout_s": 900.0,
            "background": True,
            "started_at": "2026-11-21T18:00:17",
            "started_epoch": now - 390.0,
            "in_progress": True,
            "phase": "calling_api",
            "wait_s": 0,
            "status": "running",
        }),
        encoding="utf-8",
    )

    # 3. Giả lập S87469 đang chạy thật trong server mới (started_epoch > server_boot_ts và nằm trong running_stems)
    ws_live = svc.get_workspace("S87469")
    st_live = ws_live.load_state()
    st_live["status"] = "chua_xu_ly"
    st_live["current_step"] = "abstract"
    ws_live.save_state(st_live)
    ws_live.logs_dir.mkdir(parents=True, exist_ok=True)
    live_log_path = ws_live.logs_dir / "20261121-180615-000001_abstract_1_t1.json"
    live_log_path.write_text(
        json.dumps({
            "step": "abstract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-4-hydrogen",
            "key_label": "Key #2 (...live)",
            "timeout_s": 900.0,
            "background": True,
            "started_at": "2026-11-21T18:06:15",
            "started_epoch": now - 25.0,
            "in_progress": True,
            "phase": "calling_api",
            "wait_s": 0,
            "status": "running",
        }),
        encoding="utf-8",
    )

    app = create_app(cfg, mock=True)
    app.config["TOMTAT_STARTED_EPOCH"] = server_boot_ts
    app.config["TOMTAT_BATCH_MGR"].running_stems.add("S87469")
    tc = app.test_client()

    # Gọi /api/file/S87550/logs: tuyệt đối không được báo đang chạy dù elapsed (462.1s) < timeout (567s)
    r_old_logs = tc.get("/api/file/S87550/logs").get_json()
    assert "S87550" not in r_old_logs["running_stems"]
    assert "S87469" in r_old_logs["running_stems"]
    assert r_old_logs["current_step"] == ""
    assert len(r_old_logs["logs"]) == 1
    assert r_old_logs["logs"][0]["in_progress"] is False
    assert "Quá thời gian chờ hoặc tiến trình cũ đã kết thúc" in r_old_logs["logs"][0]["error"]

    # Trên ổ đĩa, cả S87550 và S87453 đều đã được tự động dọn sạch in_progress=False và current_step=None
    assert read_json(old_log_path)["in_progress"] is False
    assert read_json(old_log2_path)["in_progress"] is False
    assert ws_old.load_state().get("current_step") is None
    assert ws_old2.load_state().get("current_step") is None

    # /api/files và /api/file/S87550 không còn trả về current_step cũ
    r_files = tc.get("/api/files").get_json()
    by_file = {row["file"]: row for row in r_files["files"]}
    assert by_file["S87550.docx"]["current_step"] == ""
    assert by_file["S87453.docx"]["current_step"] == ""
    assert by_file["S87469.docx"]["current_step"] == "abstract"

    r_detail = tc.get("/api/file/S87550").get_json()
    assert r_detail["state"].get("current_step") is None

    # Trong khi đó, S87469 đang chạy thật trong server mới vẫn giữ nguyên in_progress=True và current_step="abstract"
    r_live_logs = tc.get("/api/file/S87469/logs").get_json()
    assert r_live_logs["current_step"] == "abstract"
    assert r_live_logs["logs"][0]["in_progress"] is True
    assert r_live_logs["logs"][0]["error"] == ""
    assert read_json(live_log_path)["in_progress"] is True

    # Kiểm tra hợp đồng frontend modals.js: chỉ gắn current_step / isThisRunning khi file nằm trong runningSet
    modals_js = read_frontend_source("modals")
    assert "if (data.current_step && LOG_VIEW_STEM && runningSet.has(LOG_VIEW_STEM))" in modals_js
    assert "const isThisRunning = hasServerRunningList" in modals_js
    assert "if (lg && lg.in_progress && !isThisRunning)" in modals_js


def test_bug_044_file_selection_fast_without_redundant_log_scans(tmp_path, monkeypatch):
    """BUG-044: Khi ấn chọn một file (/api/file/<stem>) trong lúc work/*/logs/*.json có nhiều bản ghi
    và quota_exhausted.json có mục exhausted/strikes_429:
    1. _heal_regional_rpm_exhausted_items và _reconcile_rpd_details_from_logs phải dùng chung cache
       _get_cached_cycle_log_records (không đọc/parse lại hàng trăm file log JSON trên mỗi lần bấm file).
    2. api_get_file dùng mgr.get_active_stems() (không gọi mgr.status() gây trùng lặp get_rpd_status 2 lần).
    3. infer_step_models_from_logs không quét 30 file log khi judge=None và các bước đã có model_used.
    4. Thời gian phản hồi GET /api/file/<stem> khi cache đã ấm phải < 150ms ngay cả khi có hàng trăm log.
    """
    import json
    import time as _time
    from tomtat.llm import get_rpd_status
    from tomtat.report import _infer_model_from_logs, infer_step_models_from_logs
    from tomtat.state import FileWorkspace, write_json_atomic
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-21")
    keys = [f"AIzaFastSelectKey_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    sample_bytes = inp.read_bytes()
    for idx in range(1, 6):
        (tmp_path / "input" / f"S8750{idx}.docx").write_bytes(sample_bytes)

    # Tạo 300 file log đã hoàn tất trong chu kỳ hiện tại + quota_exhausted.json có exhausted & strikes_429
    for idx in range(300):
        stem_dir = tmp_path / "work" / f"S8750{(idx % 5) + 1}"
        ws_i = FileWorkspace(cfg.work_dir, tmp_path / "input" / f"{stem_dir.name}.docx")
        ws_i.ensure_dirs()
        lp = ws_i.logs_dir / f"20261121-160000-{idx:04d}_abstract_try1.json"
        lp.write_text(
            json.dumps({
                "started_at": "2026-11-21T16:00:00",
                "started_epoch": 1763715600.0 + idx,
                "step": "abstract",
                "attempt": 1,
                "net_try": 1,
                "model": "gemini-4-hydrogen",
                "key_label": f"Key #{(idx % len(keys)) + 1} (...{keys[idx % len(keys)][-4:]})",
                "in_progress": False,
                "phase": "done",
                "status": "completed",
                "parsed_ok": True,
                "duration_s": 12.3,
            }),
            encoding="utf-8",
        )

    for idx in range(1, 6):
        stem = f"S8750{idx}"
        ws_s = FileWorkspace(cfg.work_dir, tmp_path / "input" / f"{stem}.docx")
        st_s = ws_s.load_state()
        st_s["status"] = "da_co_nhap"
        st_s["model_used"] = "gemini-4-hydrogen"
        st_s["label"] = {"value": "khoa học", "confidence": "cao", "model_used": "gemini-4-hydrogen"}
        st_s["extract"] = {"text": "Câu 1.", "words": 2, "selections": {"1": [1]}, "model_used": "gemini-4-hydrogen"}
        st_s["abstract"] = {"text": "Tóm tắt.", "words": 2, "model_used": "gemini-4-hydrogen"}
        st_s["judge"] = None
        ws_s.save_state(st_s)

    quota_path = cfg.work_dir / "quota_exhausted.json"
    write_json_atomic(
        quota_path,
        {
            "date": "2026-11-21",
            "schema_version": 2,
            "exhausted": [{"key": keys[0], "model": "gemini-4-hydrogen"}],
            "exhausted_meta": [
                {
                    "key": keys[0],
                    "model": "gemini-4-hydrogen",
                    "reason": "429_daily",
                    "error": "Quota exceeded for GenerateRequestsPerDayPerProjectPerModel",
                    "at": "2026-11-21T16:10:00",
                }
            ],
            "strikes_429": [{"key": keys[1], "model": "gemini-4-hydrogen", "count": 1}],
            "rpd_counts": {"gemini-4-hydrogen": 300},
        },
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # Lần gọi đầu tiên làm ấm cache log và inspect_file
    for idx in range(1, 6):
        r_warm = tc.get(f"/api/file/S8750{idx}")
        assert r_warm.status_code == 200
    _ = get_rpd_status(cfg, api_keys=keys)

    # Kiểm tra infer_step_models_from_logs không đọc lại file log khi judge=None và 3 bước đã có model_used
    ws_1 = FileWorkspace(cfg.work_dir, tmp_path / "input" / "S87501.docx")
    st_1 = ws_1.load_state()
    assert infer_step_models_from_logs(ws_1, st_1) == {
        "label": "gemini-4-hydrogen",
        "extract": "gemini-4-hydrogen",
        "abstract": "gemini-4-hydrogen",
    }
    assert _infer_model_from_logs(ws_1, st_1) == "gemini-4-hydrogen"

    # Khi cache đã ấm: cấm json.load mở lại bất kỳ file log nào trong work/*/logs/*.json khi bấm chuyển file
    import builtins
    real_open = builtins.open
    log_reads: list[str] = []

    def tracking_open(file, *args, **kwargs):
        p_str = str(file).replace("\\", "/")
        if "/logs/" in p_str and p_str.endswith(".json"):
            log_reads.append(p_str)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)

    t0 = _time.perf_counter()
    for idx in range(1, 6):
        resp = tc.get(f"/api/file/S8750{idx}")
        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["state"]["stem"] == f"S8750{idx}"
        assert payload["rpd_status"][0]["used"] == 300
    elapsed_ms = (_time.perf_counter() - t0) * 1000.0 / 5.0

    assert log_reads == [], f"Ấn chuyển file không được đọc lại file log đã cache: {log_reads[:5]}"
    assert elapsed_ms < 150.0, f"GET /api/file/<stem> quá chậm ({elapsed_ms:.1f}ms > 150ms)"


def test_manual_extract_edit_suggests_abstract_update_and_preserves_through_workflow(tmp_path, monkeypatch):
    """Khi người dùng tự chỉnh sửa (thêm/bớt/đổi nội dung) bản trích chọn:
    - Tự đánh dấu stale_steps=['abstract'] (hoặc ['abstract', 'judge'] nếu đã chấm G-Eval) với lý do nêu rõ thay đổi số từ.
    - Cập nhật cộng dồn số từ theo mốc trước đợt sửa; hoàn tác về bản sạch gốc tự xóa stale.
    - Lưu version chỉ sửa trích chọn vẫn giữ nhắc nhở cho biên soạn; sửa tay biên soạn + lưu version hoặc dismiss_stale hoặc rerun step='abstract' (dùng cả phong cách lẫn trích chọn mới) sẽ gỡ stale.
    - Chỉ sửa biên soạn (không đổi chữ trích chọn) hoặc sửa trích chọn khi chưa có biên soạn thì không báo stale oan."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.textutil import count_words
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    client = MockClient(cfg)

    # 0. File chưa có bản biên soạn -> sửa trích chọn không được đánh dấu stale oan
    process_file(inp, cfg, client, only_step="inspect")
    app = create_app(cfg, mock=True)
    tc = app.test_client()
    r_no_abs = tc.post(
        "/api/file/M54629/save",
        json={
            "style": "khoa học",
            "extract": "Văn bản nghiên cứu thử nghiệm ban đầu.",
            "abstract": "",
            "auto_save": True,
        },
    )
    assert r_no_abs.status_code == 200
    assert r_no_abs.get_json()["state"]["stale_steps"] == []

    # 1. Chạy đủ pipeline để có bản sạch hoàn chỉnh (v002)
    out_full = process_file(inp, cfg, client, force=True, restart=True)
    ws = FileWorkspace(cfg.work_dir, inp)
    st0 = ws.load_state()
    orig_style = st0["label"]["value"]
    orig_ext = st0["extract"]["text"]
    orig_ext_words = count_words(orig_ext)
    orig_abs = st0["abstract"]["text"]
    assert st0["stale_steps"] == []

    # 2. Chỉ sửa bản biên soạn (kể cả gửi kèm selections khác) khi extract không đổi -> KHÔNG báo stale trích chọn
    r_only_abs = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": orig_ext,
            "abstract": orig_abs,
            "selections": {"1": [1]},
            "auto_save": True,
        },
    )
    assert r_only_abs.status_code == 200
    assert r_only_abs.get_json()["state"]["stale_steps"] == []

    # 3. Thêm nội dung vào bản trích chọn (auto_save=True) -> báo stale ['abstract'] + nêu rõ thêm từ
    added_ext = f"{orig_ext} Bổ sung thêm năm từ mới."
    added_words = count_words(added_ext)
    diff_add = added_words - orig_ext_words
    assert diff_add > 0
    r_add = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": added_ext,
            "abstract": orig_abs,
            "auto_save": True,
        },
    )
    assert r_add.status_code == 200
    d_add = r_add.get_json()
    assert d_add["state"]["stale_steps"] == ["abstract"]
    assert f"thêm {diff_add} từ" in (d_add["state"]["stale_reason"] or "")
    assert f"{orig_ext_words} → {added_words} từ" in (d_add["state"]["stale_reason"] or "")

    # 4. Sửa bớt nội dung xuống ít hơn bản gốc -> vẫn neo theo mốc orig_ext_words và đổi sang 'bớt ... từ'
    ext_tokens = orig_ext.split()
    assert len(ext_tokens) > 8
    short_ext = " ".join(ext_tokens[:-5])
    short_words = count_words(short_ext)
    diff_cut = orig_ext_words - short_words
    assert diff_cut > 0
    r_cut = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": short_ext,
            "abstract": orig_abs,
            "auto_save": True,
        },
    )
    assert r_cut.status_code == 200
    d_cut = r_cut.get_json()
    assert d_cut["state"]["stale_steps"] == ["abstract"]
    assert f"bớt {diff_cut} từ" in (d_cut["state"]["stale_reason"] or "")
    assert f"{orig_ext_words} → {short_words} từ" in (d_cut["state"]["stale_reason"] or "")

    # 5. Đổi chữ nhưng giữ nguyên số từ so với orig_ext -> vẫn báo stale ['abstract']
    same_len_tokens = list(ext_tokens)
    same_len_tokens[0] = "Thayđổi" if same_len_tokens[0] != "Thayđổi" else "Khácbiệt"
    same_len_ext = " ".join(same_len_tokens)
    assert count_words(same_len_ext) == orig_ext_words
    r_same_w = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": same_len_ext,
            "abstract": orig_abs,
            "auto_save": True,
        },
    )
    assert r_same_w.status_code == 200
    d_same_w = r_same_w.get_json()
    assert d_same_w["state"]["stale_steps"] == ["abstract"]
    assert "giữ nguyên" in (d_same_w["state"]["stale_reason"] or "")

    # 6. Hoàn tác trích chọn về đúng bản sạch gốc -> tự xóa stale_steps & stale_reason
    r_rev = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": orig_ext,
            "abstract": orig_abs,
            "auto_save": True,
        },
    )
    assert r_rev.status_code == 200
    assert r_rev.get_json()["state"]["stale_steps"] == []
    assert r_rev.get_json()["state"]["stale_reason"] is None

    # 7. Khi có sẵn judge + lưu version ngay sau khi sửa trích chọn (không sửa biên soạn) -> giữ stale ['abstract', 'judge']
    st_j = ws.load_state()
    st_j["judge"] = {"average": 4.5, "relevance": 4.5, "coherence": 4.5, "consistency": 4.5, "fluency": 4.5}
    ws.save_state(st_j)
    ws.save_draft_version(st_j, source="user", note="Mốc có judge")

    r_save_ext = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": added_ext,
            "abstract": orig_abs,
            "auto_save": False,
        },
    )
    assert r_save_ext.status_code == 200
    assert r_save_ext.get_json()["state"]["stale_steps"] == ["abstract", "judge"]

    # 8. Bấm 'Giữ nguyên (không sửa)' -> xóa sạch stale
    r_dismiss = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": added_ext,
            "abstract": orig_abs,
            "auto_save": True,
            "dismiss_stale": True,
        },
    )
    assert r_dismiss.status_code == 200
    assert r_dismiss.get_json()["state"]["stale_steps"] == []
    assert r_dismiss.get_json()["state"]["stale_reason"] is None

    # 9. Sửa trích chọn lại rồi tự sửa tay biên soạn + Lưu version -> gỡ 'abstract', giữ 'judge' với lý do mới
    r_reedit = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": short_ext,
            "abstract": orig_abs,
            "auto_save": True,
        },
    )
    assert r_reedit.get_json()["state"]["stale_steps"] == ["abstract", "judge"]

    edited_abs = " ".join(orig_abs.split()[:-2]).rstrip(".,;:") + "."
    r_save_abs = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": short_ext,
            "abstract": edited_abs,
            "auto_save": False,
        },
    )
    assert r_save_abs.status_code == 200
    d_save_abs = r_save_abs.get_json()
    assert d_save_abs["state"]["stale_steps"] == ["judge"]
    assert "Bản biên soạn" in (d_save_abs["state"]["stale_reason"] or "")

    # 10. Đổi phong cách + sửa trích chọn, sau đó hoàn tác phong cách về gốc -> vẫn giữ gợi ý sửa biên soạn vì trích chọn đã đổi
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"
    ws.save_draft_version(ws.load_state(), source="user", note="Clean before style+ext")
    st_clean = ws.load_state()
    st_clean["stale_steps"] = []
    st_clean["stale_reason"] = None
    st_clean["judge"] = None
    ws.save_state(st_clean)
    ws.save_draft_version(st_clean, source="user", note="Clean v_base")

    r_sc = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": short_ext,
            "abstract": edited_abs,
            "auto_save": True,
        },
    )
    assert r_sc.get_json()["state"]["stale_steps"] == ["abstract"]
    assert "Nhãn phong cách đã thay đổi" in (r_sc.get_json()["state"]["stale_reason"] or "")
    r_ec = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": orig_ext,
            "abstract": edited_abs,
            "auto_save": True,
        },
    )
    assert r_ec.get_json()["state"]["stale_steps"] == ["abstract"]
    assert "Nhãn phong cách đã thay đổi" in (r_ec.get_json()["state"]["stale_reason"] or "")
    r_srev = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": orig_ext,
            "abstract": edited_abs,
            "auto_save": True,
        },
    )
    assert r_srev.get_json()["state"]["stale_steps"] == ["abstract"]
    assert "Bản trích chọn vừa được chỉnh sửa" in (r_srev.get_json()["state"]["stale_reason"] or "")

    # 11. Bấm AI chỉnh lại Bản biên soạn (step='abstract') -> dùng cả phong cách hiện tại & trích chọn mới, đồng bộ selections và xóa stale
    import copy

    captured_contexts = []

    class SpyAbstractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            captured_contexts.append((step, copy.deepcopy(kwargs.get("context") or {})))
            return super().generate_json(step, system, prompt, schema, **kwargs)

    spy = SpyAbstractClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy)
    r_rerun = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "abstract",
            "style": alt_style,
            "extract": added_ext,
            "selections": {"1": [1, 2]},
            "custom_edited": True,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_rerun.status_code == 200
    d_rerun = r_rerun.get_json()
    assert d_rerun["ok"] is True
    assert d_rerun["state"]["stale_steps"] == []
    assert d_rerun["state"]["stale_reason"] is None
    assert d_rerun["state"]["extract"]["text"] == added_ext
    assert d_rerun["state"]["extract"]["selections"] == {"1": [1, 2]}
    assert d_rerun["state"]["extract"]["custom_edited"] is True
    assert any(
        step == "abstract" and ctx.get("style") == alt_style and ctx.get("extract") == added_ext
        for step, ctx in captured_contexts
    )


def test_manual_extract_edit_frontend_abstract_suggestion_contract():
    """Kiểm tra hợp đồng HTML/CSS/JS và hành vi DOM khi tự chỉnh sửa bản trích chọn gợi ý sửa bản biên soạn."""
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = read_frontend_source("css")
    editor_js = read_frontend_source("editor")

    assert 'id="abstract-stale-prompt"' in html
    assert "#abstract-stale-prompt.stale-inline-prompt" in css
    assert "abstract-stale-prompt" in editor_js
    assert "await autoSaveSilent();" in editor_js
    assert "Phong cách chức năng" in editor_js and "Bản trích chọn" in editor_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (web_dir / "static" / "modules").resolve().as_uri()
    script = textwrap.dedent(f"""\
    import assert from "node:assert/strict";

    function makeClassList(el) {{
      return {{
        _set: new Set(),
        add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
        remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
        toggle(x, force) {{
          if (force === undefined) {{
            if (this._set.has(x)) this._set.delete(x);
            else this._set.add(x);
          }} else if (force) this._set.add(x);
          else this._set.delete(x);
        }},
        contains(x) {{ return this._set.has(x); }},
      }};
    }}

    function makeEl(id = "") {{
      const el = {{
        id, value: "", textContent: "", innerHTML: "", disabled: false,
        dataset: {{}}, style: {{}},
        addEventListener() {{}},
        removeAttribute() {{}},
        querySelectorAll() {{ return []; }},
      }};
      el.classList = makeClassList(el);
      return el;
    }}

    const els = new Map();
    for (const id of [
      "suspicious-review-banner", "card-extract", "stale-badge-extract",
      "card-abstract", "stale-badge-abstract", "judge-card", "stale-badge-judge",
      "flags-box", "label-stale-prompt", "abstract-stale-prompt", "sel-style",
      "txt-extract", "txt-abstract", "btn-approve", "btn-save", "btn-rollback-prev",
      "cur-version-badge", "version-dirty-badge", "versions-count", "versions-count-btn",
      "btn-stop-file-ai", "cur-status", "batch-progress", "btn-stop-batch", "btn-run-pending"
    ]) {{
      els.set(id, makeEl(id));
    }}
    els.get("label-stale-prompt").classList.add("hidden");
    els.get("abstract-stale-prompt").classList.add("hidden");

    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: () => [],
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderFlagsAndStale }} = await import("{modules_dir}/editor.js");

    // 1. Khi chỉnh sửa bản trích chọn -> hiện gợi ý ngay trên #abstract-stale-prompt & #flags-box, ẩn #label-stale-prompt
    els.get("sel-style").value = "khoa học";
    store.CURRENT_STEM = "M54629";
    store.CURRENT_STATE = {{
      stem: "M54629",
      label: {{ value: "khoa học" }},
      flags: [],
      stale_steps: ["abstract"],
      stale_reason: "Bản trích chọn vừa được chỉnh sửa (thêm 12 từ: 100 → 112 từ)",
    }};
    renderFlagsAndStale();

    assert.equal(els.get("card-abstract").classList.contains("card-stale"), true);
    assert.equal(els.get("card-extract").classList.contains("card-stale"), false);
    assert.equal(els.get("stale-badge-abstract").classList.contains("hidden"), false);
    assert.equal(els.get("label-stale-prompt").classList.contains("hidden"), true);
    assert.equal(els.get("abstract-stale-prompt").classList.contains("hidden"), false);
    assert.equal(els.get("flags-box").classList.contains("hidden"), false);
    const absHtml = els.get("abstract-stale-prompt").innerHTML;
    assert.ok(absHtml.includes('data-stale-rerun="from_abstract"'));
    assert.ok(absHtml.includes('data-stale-dismiss="1"'));
    assert.ok(absHtml.includes("khoa học"));
    assert.ok(absHtml.includes("Bản trích chọn"));

    // 2. Khi đổi nhãn phong cách (BUG-083: chỉ stale ['abstract']) -> hiện #label-stale-prompt với nút from_abstract (không ép from_extract), ẩn #abstract-stale-prompt và KHÔNG đánh dấu card-extract
    els.get("sel-style").value = "chính luận";
    store.CURRENT_STATE.label = {{ value: "chính luận" }};
    store.CURRENT_STATE.stale_steps = ["abstract"];
    store.CURRENT_STATE.stale_reason = "Nhãn phong cách đã thay đổi từ 'khoa học' sang 'chính luận'";
    renderFlagsAndStale();
    assert.equal(els.get("card-extract").classList.contains("card-stale"), false);
    assert.equal(els.get("stale-badge-extract").classList.contains("hidden"), true);
    assert.equal(els.get("card-abstract").classList.contains("card-stale"), true);
    assert.equal(els.get("label-stale-prompt").classList.contains("hidden"), false);
    assert.equal(els.get("abstract-stale-prompt").classList.contains("hidden"), true);
    const lbHtml = els.get("label-stale-prompt").innerHTML;
    assert.ok(!lbHtml.includes('data-stale-rerun="from_extract"'));
    assert.ok(lbHtml.includes('data-stale-rerun="from_abstract"'));
    assert.ok(lbHtml.includes('data-stale-dismiss="1"'));

    // 3. Khi cả extract và abstract cùng stale (vd sau bước inspect) -> vẫn hiện đủ 2 nút from_extract & from_abstract
    store.CURRENT_STATE.stale_steps = ["extract", "abstract"];
    store.CURRENT_STATE.stale_reason = "Đã tách lại đơn vị câu từ văn bản gốc";
    renderFlagsAndStale();
    assert.equal(els.get("card-extract").classList.contains("card-stale"), true);
    const bothHtml = els.get("label-stale-prompt").innerHTML;
    assert.ok(bothHtml.includes('data-stale-rerun="from_extract"'));
    assert.ok(bothHtml.includes('data-stale-rerun="from_abstract"'));
    """)

    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert res.returncode == 0, f"Node test failed:\n{res.stderr}\n{res.stdout}"


def test_bug_056_single_rerun_poll_does_not_spam_get_file():
    """BUG-056: Khi chạy lại AI đơn lẻ trên file đang xem (st.active === false),
    handleBatchStatus không được spam GET /api/file/<stem> mỗi 600ms khi bước chưa đổi,
    nhưng vẫn phải tải lại file khi đổi bước hoặc vừa chạy xong."""
    import shutil
    import subprocess

    batch_js = PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js"
    src = batch_js.read_text(encoding="utf-8")

    # Hợp đồng tĩnh: không dùng `wasCurrentRunning ||` trần trong nhánh !st.active
    assert "currentRerunFinished ||\n      wasCurrentRunning ||" not in src
    assert "currentRerunFinished ||\r\n      wasCurrentRunning ||" not in src
    assert "(wasCurrentRunning && !isCurrentRunning) || (wasCurrentBusy && !isCurrentBusy)" in src

    node_exe = shutil.which("node")
    if not node_exe:
        return

    batch_url = batch_js.resolve().as_uri()
    state_url = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").resolve().as_uri()

    script = f"""
import assert from "node:assert/strict";

// Mock tối thiểu DOM & fetch để chạy thật handleBatchStatus
const fileGetCalls = [];
const listGetCalls = [];
let currentStatusPayload = null;

globalThis.document = {{
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => ({{
    className: "",
    style: {{}},
    dataset: {{}},
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
    appendChild() {{}},
    addEventListener() {{}},
    setAttribute() {{}},
  }}),
}};
globalThis.window = globalThis;
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => {{}};
globalThis.fetch = async (url) => {{
  const u = String(url);
  if (u.startsWith("/api/batch/status")) {{
    return {{ ok: true, status: 200, json: async () => currentStatusPayload || {{}} }};
  }}
  if (u.startsWith("/api/file/")) {{
    fileGetCalls.push(u);
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        state: {{ stem: "S87115", extract: {{ selections: {{}} }}, checks: {{ issues: [] }} }},
        units: {{ docs: [] }},
        versions: [],
      }}),
    }};
  }}
  if (u.startsWith("/api/files")) {{
    listGetCalls.push(u);
    return {{ ok: true, status: 200, json: async () => ({{ files: [] }}) }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

const {{ store }} = await import({state_url!r});
const {{ handleBatchStatus, stopBatchTracking }} = await import({batch_url!r});

store.CURRENT_STEM = "S87115";
store.RUNNING_STEMS = new Set(["S87115"]);
store.RUNNING_STEPS = {{ S87115: "abstract" }};

const runningPayload = (updatedAt, step = "abstract") => ({{
  active: false,
  total: 0,
  done_count: 0,
  err_count: 0,
  stems: [],
  running: [],
  running_steps: {{}},
  running_updated: {{ S87115: updatedAt }},
  rerun_running: ["S87115"],
  rerun_steps: {{ S87115: step }},
  all_running: ["S87115"],
  all_running_steps: {{ S87115: step }},
  queued_reruns: [],
  queued_rerun_stems: [],
  queued_rerun_steps: {{}},
  queued_rerun_positions: {{}},
  stopping_stems: [],
  recent_rerun_results: {{}},
  completed: [],
  cancelled: [],
  skipped_suspicious: [],
  errors: {{}},
  stopped: false,
}});

// Poll 1: nhận mốc updated_at đầu tiên -> cho phép tải 1 lần
currentStatusPayload = runningPayload("2026-11-22T05:43:10", "abstract");
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 1, "Poll đầu khi đổi updated_at phải tải file 1 lần");

// Poll 2, 3, 4: vẫn đang chạy ở cùng mốc updated_at -> TUYỆT ĐỐI KHÔNG spam GET /api/file/S87115
await handleBatchStatus(currentStatusPayload);
await handleBatchStatus(currentStatusPayload);
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 1, "Không được gọi lặp GET /api/file/S87115 khi chưa đổi bước");

// Poll 5: chuyển sang bước judge với updated_at mới -> tải lại đúng 1 lần
currentStatusPayload = runningPayload("2026-11-22T05:43:25", "judge");
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 2, "Khi đổi bước/updated_at phải tải lại file đúng 1 lần");

// Poll 6: giữ nguyên ở judge -> không tải thêm
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 2);

// Poll 7: chạy xong -> phải tải lại đúng 1 lần để cập nhật kết quả cuối
currentStatusPayload = {{
  ...runningPayload("2026-11-22T05:43:30", "judge"),
  running_updated: {{}},
  rerun_running: [],
  rerun_steps: {{}},
  all_running: [],
  all_running_steps: {{}},
}};
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 3, "Khi file chạy xong phải tải lại kết quả cuối");

stopBatchTracking();
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"Node test BUG-056 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_057_rerun_from_extract_and_from_abstract_chains_to_judge_and_saves_one_version(
    tmp_path, monkeypatch
):
    """BUG-057: Chạy lại từ Trích chọn hoặc Biên soạn giữ nguyên bước trước (kể cả phần sửa tay trên màn hình),
    nối tiếp tới G-Eval, chặn khi thiếu bước tiên quyết và chỉ lưu 1 mốc version sau cả chuỗi."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    ws = FileWorkspace(cfg.work_dir, inp)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Thiếu bước tiên quyết (chưa có nhãn / trích chọn) -> bị chặn 400 và không gọi LLM nào
    spy_empty = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_empty)

    r_no_lb = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_extract", "style": "", "mock": True, "ignore_mismatch": True},
    )
    assert r_no_lb.status_code == 400
    assert "nhãn phong cách" in r_no_lb.get_json()["error"].lower()
    assert spy_empty.calls == []

    r_no_ext = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_abstract", "style": "khoa học", "extract": "", "mock": True, "ignore_mismatch": True},
    )
    assert r_no_ext.status_code == 400
    assert "trích chọn" in r_no_ext.get_json()["error"].lower()
    assert spy_empty.calls == []

    # Cả khi gọi trực tiếp process_file thiếu đầu vào -> trả validation_error, không làm status thành loi
    res_direct_no_lb = process_file(inp, cfg, spy_empty, only_step="from_extract")
    assert res_direct_no_lb["skipped"] is True and res_direct_no_lb.get("validation_error") is True
    assert res_direct_no_lb["state"]["status"] != "loi"
    assert spy_empty.calls == []

    # 2. Chạy đầy đủ lần đầu để có baseline v001 (đã có label + extract + abstract + judge)
    init_client = MockClient(cfg)
    out_init = process_file(inp, cfg, init_client, force=True, restart=True)
    assert out_init["state"]["checks"]["ok"] is True
    assert out_init["state"]["judge"] is not None
    orig_style = out_init["state"]["label"]["value"]
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"
    vers_before = ws.list_draft_versions()
    assert len(vers_before) == 1

    # 3. Chạy từ bước Trích chọn (from_extract) với phong cách mới ngay trên màn hình (chưa bấm Lưu version)
    #    -> giữ nguyên phong cách mới (không gọi label), chạy extract -> abstract -> judge,
    #    -> tự lưu auto:before_ai + đúng 1 mốc ai:from_extract, stale_steps sạch!
    spy_from_ext = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_from_ext)
    r_fext = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "from_extract",
            "style": alt_style,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_fext.status_code == 200
    d_fext = r_fext.get_json()
    assert d_fext["ok"] is True
    assert spy_from_ext.calls[0] == "extract"
    assert "label" not in spy_from_ext.calls
    assert "abstract" in spy_from_ext.calls
    assert "judge" in spy_from_ext.calls
    assert d_fext["state"]["label"]["value"] == alt_style
    assert d_fext["state"]["label"]["manual_edited"] is True
    assert d_fext["state"]["judge"] is not None
    assert d_fext["state"]["stale_steps"] == []
    assert d_fext["versions"][0]["source"] == "ai:from_extract"
    assert d_fext["versions"][1]["source"] == "auto:before_ai"
    assert len(d_fext["versions"]) == 3  # v001(pipeline), v002(auto:before_ai), v003(ai:from_extract)

    # 4. Chạy từ bước Biên soạn (from_abstract) với bản trích chọn giữ nguyên từ màn hình (kèm sửa tay nhẹ vẫn hợp lệ)
    #    -> KHÔNG gọi label, KHÔNG gọi extract; chỉ chạy abstract -> judge; ghi đúng 1 mốc ai:from_abstract
    units = ws.load_units()
    base_sels = {str(k): list(v) for k, v in (d_fext["state"]["extract"].get("selections") or {}).items()}
    first_doc = units["docs"][0]
    chosen_set = set(base_sels.get(str(first_doc["n"]), []))
    extra_uid = next((u["id"] for u in first_doc["units"] if u["id"] not in chosen_set), None)
    if extra_uid is not None:
        base_sels[str(first_doc["n"])] = sorted(chosen_set | {extra_uid})
    custom_sels = base_sels
    from tomtat.units import assemble_extract
    custom_ext_text, _ = assemble_extract(units, {int(k): v for k, v in custom_sels.items()})
    spy_from_abs = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_from_abs)
    r_fabs = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "from_abstract",
            "style": alt_style,
            "extract": custom_ext_text,
            "selections": custom_sels,
            "custom_edited": False,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_fabs.status_code == 200
    d_fabs = r_fabs.get_json()
    assert d_fabs["ok"] is True
    assert "label" not in spy_from_abs.calls
    assert "extract" not in spy_from_abs.calls
    assert spy_from_abs.calls[0] == "abstract"
    assert "judge" in spy_from_abs.calls
    assert d_fabs["state"]["extract"]["text"] == custom_ext_text
    assert d_fabs["state"]["judge"] is not None
    assert d_fabs["state"]["stale_steps"] == []
    assert d_fabs["versions"][0]["source"] == "ai:from_abstract"


def test_bug_057_from_extract_safe_incremental_overwrite_on_failure_and_cancel(tmp_path, monkeypatch):
    """BUG-057: Ghi đè an toàn từng bước:
    - Nếu bước đầu (extract) lỗi -> giữ nguyên extract, abstract, judge cũ (không xóa trắng).
    - Nếu extract xong nhưng abstract bị lỗi hoặc bấm Dừng AI -> giữ extract mới, giữ abstract cũ kèm stale_steps=['abstract'],
      xóa judge & cờ G-Eval cũ và không tạo version ai:from_extract dở dang."""
    import threading
    from tomtat.llm import LLMCancelledError, LLMError, MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    ws = FileWorkspace(cfg.work_dir, inp)
    base_client = MockClient(cfg)
    out0 = process_file(inp, cfg, base_client, force=True, restart=True)
    orig_ext = out0["state"]["extract"]["text"]
    orig_abs = out0["state"]["abstract"]["text"]
    orig_judge = out0["state"]["judge"]
    assert orig_ext and orig_abs and orig_judge is not None
    # Gắn giả một cờ G-Eval thấp cũ để kiểm tra dọn sạch khi abstract thay đổi/dừng sau extract
    st_seed = ws.load_state()
    st_seed["flags"].append("Điểm G-Eval tự chấm (3.8) thấp hơn ngưỡng 4.25.")
    ws.save_state(st_seed)
    ver_count_0 = len(ws.list_draft_versions())

    # 1. Lỗi ngay ở bước extract -> bài cũ hoàn toàn nguyên vẹn (không bị xóa trắng)
    class FailOnExtractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "extract":
                raise LLMError("503 simulated on extract")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out_fail_ext = process_file(inp, cfg, FailOnExtractClient(cfg), only_step="from_extract")
    assert "503 simulated on extract" in out_fail_ext.get("error", "")
    st_after_fail_ext = ws.load_state()
    assert st_after_fail_ext["extract"]["text"] == orig_ext
    assert st_after_fail_ext["abstract"]["text"] == orig_abs
    assert st_after_fail_ext["judge"] == orig_judge
    assert len(ws.list_draft_versions()) == ver_count_0

    # 2. Extract xong nhưng người dùng bấm Dừng AI ở bước abstract -> giữ extract mới, giữ abstract cũ + stale=['abstract'],
    #    xóa judge cũ + cờ điểm G-Eval cũ, và chưa ghi version ai:from_extract
    cancel_ev = threading.Event()

    class CancelOnAbstractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                cancel_ev.set()
                raise LLMCancelledError("Người dùng đã dừng AI")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out_cancel_abs = process_file(
        inp, cfg, CancelOnAbstractClient(cfg), only_step="from_extract", cancel_event=cancel_ev
    )
    assert out_cancel_abs.get("cancelled") is True
    st_after_cancel = ws.load_state()
    assert st_after_cancel["abstract"]["text"] == orig_abs
    assert st_after_cancel["stale_steps"] == ["abstract"]
    assert st_after_cancel["judge"] is None
    assert not any(f.startswith("Điểm G-Eval tự chấm (") for f in (st_after_cancel.get("flags") or []))
    assert all(v.get("source") != "ai:from_extract" for v in ws.list_draft_versions())


def test_bug_057_judge_gatekeeper_records_clear_skip_flag_and_toast_for_all_and_from_steps(
    tmp_path, monkeypatch
):
    """BUG-057: Khi judge.only_if_checks_ok=True chặn G-Eval do bài còn lỗi cơ học, cả 'Chạy lại cả bài'
    lẫn 'from_extract' / 'from_abstract' đều giữ nguyên gatekeeper (không gọi judge), xóa judge cũ,
    ghi cờ giải thích rõ + trả judge_skipped_reason, và tự dọn cờ khi chạy lại đạt chuẩn."""
    from tomtat.llm import MockClient
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import process_file
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    class ControllableClient(MockClient):
        def __init__(self, cfg_obj, bad_abstract: bool):
            super().__init__(cfg_obj)
            self.bad_abstract = bad_abstract

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "abstract" and self.bad_abstract:
                self.calls.append(step)
                return LLMResult(
                    data={"abstract": " ".join(["từ"] * 450), "note": "too long"},
                    text="{}",
                    model="gemini-3.8-flash",
                )
            return super().generate_json(
                step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context
            )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Chạy lại cả bài (restart=True) nhưng abstract lỗi độ dài (> 70%) -> bỏ qua judge + gắn cờ rõ + trả judge_skipped_reason
    bad_cli = ControllableClient(cfg, bad_abstract=True)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: bad_cli)
    r_all = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "all", "restart": True, "mock": True, "ignore_mismatch": True},
    )
    assert r_all.status_code == 200
    d_all = r_all.get_json()
    assert "judge" not in bad_cli.calls
    assert d_all["state"]["judge"] is None
    assert "Bỏ qua bước tự chấm G-Eval" in d_all.get("judge_skipped_reason", "")
    assert "only_if_checks_ok" in d_all.get("judge_skipped_reason", "")
    assert any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (d_all["state"].get("flags") or []))

    # 2. Chạy lại từ Biên soạn đạt chuẩn -> tự dọn cờ bỏ qua G-Eval cũ và gọi judge thành công
    good_cli = ControllableClient(cfg, bad_abstract=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: good_cli)
    r_good = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_abstract", "mock": True, "ignore_mismatch": True},
    )
    assert r_good.status_code == 200
    d_good = r_good.get_json()
    assert good_cli.calls == ["abstract", "judge"]
    assert d_good["state"]["judge"] is not None
    assert not d_good.get("judge_skipped_reason")
    assert not any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (d_good["state"].get("flags") or []))

    # 3. Nếu chạy from_abstract lần nữa và lần này abstract bị lỗi cơ học -> xóa judge cũ + báo skip rõ
    bad_cli2 = ControllableClient(cfg, bad_abstract=True)
    out_bad2 = process_file(inp, cfg, bad_cli2, only_step="from_abstract")
    assert bad_cli2.calls == ["abstract"] * int(cfg["abstract"].get("max_attempts", 2))
    assert out_bad2["state"]["judge"] is None
    assert "Bỏ qua bước tự chấm G-Eval" in out_bad2.get("judge_skipped_reason", "")
    assert any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (out_bad2["state"].get("flags") or []))


def test_bug_057_frontend_rerun_from_controls_and_dom_contract():
    """BUG-057: Kiểm tra hợp đồng HTML/CSS/JS cho thanh AI 4 nút 1-click không trùng lặp
    (all, from_extract, from_abstract, judge), bảo toàn tooltip và chặn thiếu đầu vào."""
    import re
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = read_frontend_source("css")
    editor_js = read_frontend_source("editor")
    sidebar_js = (web_dir / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")

    # Thanh AI chỉ gồm đúng 4 nút 1-click không trùng lặp theo thứ tự pipeline, không còn dropdown hay nút đơn lẻ thừa
    found_steps = re.findall(r'data-rerun="([^"]+)"', html)
    assert found_steps == ["all", "from_extract", "from_abstract", "judge"]
    assert 'id="sel-rerun-from"' not in html
    assert 'id="btn-rerun-from"' not in html

    # CSS & JS wiring (ô ghi chú AI mới ở BUG-074 nằm trong .ai-rerun-controls, giữ nguyên .ai-rerun-bar chỉ gồm các nút)
    assert ".ai-rerun-bar input" not in css
    assert "from_extract" in editor_js and "from_abstract" in editor_js
    assert "from_extract" in sidebar_js and "from_abstract" in sidebar_js
    assert "judge_skipped_reason" in editor_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (web_dir / "static" / "modules").resolve().as_uri()
    script = textwrap.dedent(f"""\
    import assert from "node:assert/strict";

    function makeClassList() {{
      return {{
        _set: new Set(),
        add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
        remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
        toggle(x, force) {{
          if (force === undefined) {{
            if (this._set.has(x)) this._set.delete(x);
            else this._set.add(x);
          }} else if (force) this._set.add(x);
          else this._set.delete(x);
        }},
        contains(x) {{ return this._set.has(x); }},
      }};
    }}

    function makeEl(id = "", title = "") {{
      const el = {{
        id, value: "", textContent: "", innerHTML: "", disabled: false, title,
        dataset: {{}}, style: {{}},
        addEventListener() {{}},
        removeAttribute(attr) {{ if (attr === "title") this.title = ""; }},
        querySelectorAll() {{ return []; }},
      }};
      el.classList = makeClassList();
      return el;
    }}

    const els = new Map();
    for (const id of [
      "sel-style", "txt-extract", "txt-abstract",
      "btn-stop-file-ai", "btn-approve", "btn-save", "btn-rollback-prev",
      "cur-version-badge", "version-dirty-badge", "versions-count", "versions-count-btn",
      "cur-status", "batch-progress", "btn-stop-batch", "btn-run-pending", "toast"
    ]) {{
      els.set(id, makeEl(id));
    }}
    const rerunButtons = [
      makeEl("btn-all", "Chạy lại từ đầu"),
      makeEl("btn-from-ext", "Giữ nguyên nhãn và chạy từ Trích chọn"),
      makeEl("btn-from-abs", "Giữ nguyên trích chọn và chạy từ Biên soạn"),
      makeEl("btn-judge", "Chỉ chấm G-Eval"),
    ];
    let fetchCount = 0;
    globalThis.fetch = async () => {{ fetchCount += 1; return {{ ok: true, status: 200, json: async () => ({{}}) }}; }};
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: (sel) => (sel === "button[data-rerun]" ? rerunButtons : []),
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ applyRerunOutcome, rerunStep, syncRerunButtonsState }} = await import("{modules_dir}/editor.js");

    store.CURRENT_STEM = "S87115";
    store.CURRENT_STATE = {{ stem: "S87115", status: "da_co_nhap", status_vi: "đã có nháp", is_suspicious: false }};

    // 1. Khi file đang chạy hoặc bị nghi hủy -> khóa cả 4 nút; khi mở lại -> khôi phục nguyên tooltip gốc
    store.RUNNING_STEMS.add("S87115");
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === true));
    store.RUNNING_STEMS.clear();

    store.CURRENT_STATE.is_suspicious = true;
    store.CURRENT_STATE.suspicious_decision = "";
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === true && b.title.includes("Nghi hủy")));

    store.CURRENT_STATE.is_suspicious = false;
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === false));
    assert.equal(rerunButtons[1].title, "Giữ nguyên nhãn và chạy từ Trích chọn");

    // 2. Thiếu nhãn -> chặn from_extract ở frontend, không gọi fetch
    els.get("sel-style").value = "";
    await rerunStep("from_extract");
    assert.equal(fetchCount, 0);
    assert.ok(els.get("toast").textContent.includes("nhãn phong cách"));

    // 3. Có nhãn nhưng thiếu bản trích chọn -> chặn from_abstract ở frontend, không gọi fetch
    els.get("sel-style").value = "khoa học";
    els.get("txt-extract").value = "   ";
    await rerunStep("from_abstract");
    assert.equal(fetchCount, 0);
    assert.ok(els.get("toast").textContent.includes("Bản trích chọn"));

    // 4. applyRerunOutcome hiển thị cảnh báo khi G-Eval bị gatekeeper bỏ qua
    applyRerunOutcome("S87115", "from_abstract", "Từ Biên soạn → hết", {{
      ok: true,
      judge_skipped_reason: "Bỏ qua bước tự chấm G-Eval vì bản nháp còn 2 lỗi cơ học",
    }});
    assert.ok(els.get("toast").textContent.includes("Bỏ qua bước tự chấm G-Eval"));
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node test BUG-057 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_060_batch_auto_retries_transient_llm_and_mechanical_errors_until_all_complete(
    tmp_path, monkeypatch
):
    """BUG-060 (1): BatchManager tự động phát hiện file trả về res['error'] (status='loi') hoặc còn lỗi cơ học
    sau lượt đầu, giữ nguyên các bước đã xong (label/extract) và tự chạy lại ở các vòng hồi phục cuối batch
    cho tới khi 100% file đạt 'da_co_nhap'; đồng thời dừng ngay không retry vô ích khi cạn sạch RPD hoặc lỗi cấu trúc."""
    from pathlib import Path
    import shutil
    import time as _real_time

    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient
    from tomtat.services.batch_service import BatchManager
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    stems = ["M60001", "M60002", "M60003"]
    for s in stems:
        shutil.copy(fixture, inp_dir / f"{s}.docx")

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 3
    cfg["batch_retry_cooldown_s"] = 0.01
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    abstract_attempts: dict[str, int] = {}
    label_calls: dict[str, int] = {}

    class TransientFlakyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_key = "UNKNOWN"
            if log_dir is not None:
                stem_key = Path(log_dir).parent.name
            if step == "label":
                label_calls[stem_key] = label_calls.get(stem_key, 0) + 1
            if step == "abstract":
                cnt = abstract_attempts.get(stem_key, 0) + 1
                abstract_attempts[stem_key] = cnt
                if stem_key == "M60002" and cnt == 1:
                    raise LLMError(
                        "Đã dừng sớm sau 8 lỗi API liên tiếp trong 1 bước. Lỗi cuối: "
                        "429 The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded."
                    )
                if stem_key == "M60003" and cnt <= 2:
                    raise LLMError("503 Service Unavailable: Model overloaded")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    svc = FileService(cfg)
    mgr = BatchManager(
        cfg,
        files_resolver=lambda _c: svc.resolve_files(),
        client_factory=lambda c, force_mock=False: TransientFlakyClient(c),
    )

    res_start = mgr.start(stems, concurrency=2, use_mock=True)
    assert res_start["ok"] is True

    deadline = _real_time.monotonic() + 25.0
    while _real_time.monotonic() < deadline:
        st = mgr.status()
        if not st["active"]:
            break
        _real_time.sleep(0.05)

    st_final = mgr.status()
    assert st_final["active"] is False
    assert st_final["total"] == 3
    assert st_final["done_count"] == 3
    assert st_final["err_count"] == 0
    assert st_final["errors"] == {}
    assert st_final["retry_round"] >= 2
    assert set(st_final["completed"]) == set(stems)

    # Cả 3 file đều phải đạt trạng thái 'da_co_nhap' và bảo toàn bước label từ lần chạy đầu (không gọi lại label ở vòng retry!)
    for s in stems:
        ws = FileWorkspace(work_dir, inp_dir / f"{s}.docx")
        f_state = ws.load_state()
        assert f_state["status"] == "da_co_nhap", f"File {s} chưa đạt da_co_nhap: {f_state['status']}"
        assert f_state["checks"]["ok"] is True
        assert label_calls.get(s) == 1, f"Bước label của {s} đã xong ở vòng 1 thì vòng retry không được gọi lại!"

    # Kiểm tra nhánh dừng ngay khi lỗi không thể hồi phục (hết sạch RPD toàn bộ key)
    shutil.copy(fixture, inp_dir / "M60009.docx")
    exhausted_calls = {"n": 0}

    class ExhaustedClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            exhausted_calls["n"] += 1
            raise LLMError("Toàn bộ API key đã hết hạn mức RPD trong ngày.")

    mgr_exh = BatchManager(
        cfg,
        files_resolver=lambda _c: svc.resolve_files(),
        client_factory=lambda c, force_mock=False: ExhaustedClient(c),
    )
    mgr_exh.start(["M60009"], concurrency=1, use_mock=True)
    deadline = _real_time.monotonic() + 10.0
    while _real_time.monotonic() < deadline and mgr_exh.status()["active"]:
        _real_time.sleep(0.03)

    st_exh = mgr_exh.status()
    assert st_exh["done_count"] == 0
    assert st_exh["err_count"] == 1
    assert "M60009" in st_exh["errors"]
    assert st_exh["retry_round"] == 0
    assert exhausted_calls["n"] == 1


def test_bug_060_suspicious_confirmed_valid_auto_enqueued_in_active_batch_and_merged_start(
    tmp_path, monkeypatch, make_docx
):
    """BUG-060 (2): Khi batch đang chạy mà người dùng duyệt file nghi hủy thành 'Hợp lệ'
    (qua POST /api/file/<stem>/suspicious-decision hoặc gọi thêm /api/batch/start),
    file đó phải tự động được xếp vào hàng đợi batch đang chạy và xử lý xong tới 'da_co_nhap'
    trước khi batch kết thúc."""
    from pathlib import Path
    import shutil
    import threading
    import time as _real_time

    from tomtat.config import load_config
    from tomtat.llm import MockClient
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    shutil.copy(fixture, inp_dir / "M60101.docx")
    susp_sents = [
        f"Tài liệu tham khảo trực tuyến số {i} phục vụ kiểm tra dữ liệu tại đường dẫn https://example.com/item/{i} trong hệ thống lưu trữ."
        for i in range(1, 9)
    ]
    make_docx(inp_dir / "S60102.docx", ["", " ".join(susp_sents), "AI ext", "AI abs"])
    make_docx(inp_dir / "S60103.docx", ["", " ".join(susp_sents), "AI ext", "AI abs"])

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    svc = FileService(cfg)
    # Khởi tạo 2 file nghi hủy chưa quyết định
    for s in ("S60102", "S60103"):
        svc.process(inp_dir / f"{s}.docx", MockClient(cfg), only_step="inspect")

    gate_ev = threading.Event()
    norm_started_ev = threading.Event()

    class GatedMockClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_key = Path(log_dir).parent.name if log_dir is not None else ""
            if stem_key == "M60101" and step == "label":
                norm_started_ev.set()
                gate_ev.wait(timeout=5.0)
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda c, force_mock=False: GatedMockClient(c)
    tc = app.test_client()

    # Bắt đầu batch với cả 3 file (1 file thường + 2 file nghi hủy)
    r_start = tc.post(
        "/api/batch/start",
        json={"stems": ["M60101", "S60102", "S60103"], "concurrency": 2, "mock": True},
    )
    assert r_start.status_code == 200
    d_start = r_start.get_json()
    assert d_start["ok"] is True
    assert set(d_start["skipped_suspicious"]) == {"S60102", "S60103"}

    assert norm_started_ev.wait(timeout=5.0), "M60101 phải bắt đầu chạy"

    # Trong lúc batch đang chạy M60101, người dùng bấm "✓ Xác nhận hợp lệ" cho S60102
    r_dec_a = tc.post("/api/file/S60102/suspicious-decision", json={"decision": "valid"})
    assert r_dec_a.status_code == 200
    d_dec_a = r_dec_a.get_json()
    assert d_dec_a["ok"] is True
    assert d_dec_a["enqueued_in_batch"] is True
    assert d_dec_a["batch_active"] is True

    # Với S60103, giả lập người dùng xác nhận hợp lệ trên đĩa (hoặc qua tiến trình khác) trước khi batch kết thúc
    svc.set_suspicious_decision("S60103", "valid")

    # Mở cổng cho M60101 chạy tiếp
    gate_ev.set()

    deadline = _real_time.monotonic() + 25.0
    while _real_time.monotonic() < deadline:
        st_b = tc.get("/api/batch/status").get_json()
        if not st_b["active"]:
            break
        _real_time.sleep(0.05)

    st_end = tc.get("/api/batch/status").get_json()
    assert st_end["active"] is False
    assert st_end["done_count"] == 3
    assert st_end["total"] == 3
    assert st_end["err_count"] == 0
    assert st_end["skipped_suspicious"] == []
    assert set(st_end["completed"]) == {"M60101", "S60102", "S60103"}

    for s in ("M60101", "S60102", "S60103"):
        ws = FileWorkspace(work_dir, inp_dir / f"{s}.docx")
        assert ws.load_state()["status"] == "da_co_nhap"


def test_bug_060_rerun_process_batch_cli_auto_retry_and_frontend_valid_suspicious_contract(
    tmp_path, monkeypatch
):
    """BUG-060 (3):
    - /api/file/<stem>/rerun, /api/process-batch và CLI cmd_process tự động thử lại khi gặp lỗi API tạm thời (status='loi'),
      giữ nguyên các bước đã xong từ lần thử trước (restart=False ở lượt retry).
    - Frontend batch.js (runPendingFiles, uploadFiles) lấy toàn bộ file chưa duyệt (không bị kẹt bởi bộ lọc #filter-status)
      và gửi kèm cả danh sách file nghi hủy lên /api/batch/start.
    - Frontend editor.js (submitSuspiciousDecision('valid'), rerunStep(step, targetStem)) tự động chạy AI ngay cho file nghi hủy
      vừa được xác nhận hợp lệ khi không có batch đang chạy, và truyền targetStem cố định tránh lệch file khi người dùng chuyển dòng."""
    import argparse
    from pathlib import Path
    import shutil

    from tomtat.cli import cmd_process
    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()
    shutil.copy(fixture, inp_dir / "M60201.docx")

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["batch_auto_retries"] = 2
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    calls = {"label": 0, "abstract": 0}

    class FailOnceAbstractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            calls[step] = calls.get(step, 0) + 1
            if step == "abstract" and calls["abstract"] == 1:
                raise LLMError("429 The query-per-second (QPS) limit has been exceeded.")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    monkeypatch.setattr(
        "tomtat.web.routes.process.make_client",
        lambda c, force_mock=False: FailOnceAbstractClient(c),
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_rerun = tc.post("/api/file/M60201/rerun", json={"step": "all", "mock": True})
    assert r_rerun.status_code == 200
    d_rerun = r_rerun.get_json()
    assert d_rerun["ok"] is True
    assert d_rerun["state"]["status"] == "da_co_nhap"
    assert calls["label"] == 1, "Lượt tự retry trong api_rerun phải dùng restart=False để không chạy lại bước label đã xong"
    assert calls["abstract"] >= 2

    # Kiểm tra CLI cmd_process tự phục hồi file lỗi tạm thời
    shutil.copy(fixture, inp_dir / "M60202.docx")
    cli_abs_calls = {"n": 0}

    class CliFlakyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_k = Path(log_dir).parent.name if log_dir is not None else ""
            if stem_k == "M60202" and step == "abstract":
                cli_abs_calls["n"] += 1
                if cli_abs_calls["n"] == 1:
                    raise LLMError("503 Service Unavailable")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    monkeypatch.setattr("tomtat.cli._build_client", lambda c, mock=False: CliFlakyClient(c))
    rc = cmd_process(
        argparse.Namespace(
            target=str(inp_dir / "M60202.docx"),
            workers=1,
            force=True,
            only=None,
            mock=True,
            ignore_mismatch=False,
            allow_suspicious=False,
        ),
        cfg,
    )
    assert rc == 0
    ws_cli = FileWorkspace(work_dir, inp_dir / "M60202.docx")
    assert ws_cli.load_state()["status"] == "da_co_nhap"

    # Kiểm tra hợp đồng mã nguồn JS trong batch.js và editor.js
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")

    assert "const allUnapproved = sortFiles((store.FILES || []).filter((r) => !isApprovedStatus(r.status)));" in batch_js
    assert "const batchTargets = [...todo, ...suspBlockedStems.filter((s) => !todo.includes(s))];" in batch_js
    assert "export async function rerunStep(step, targetStem = null)" in editor_js
    assert "if (data.enqueued_in_batch)" in editor_js
    assert 'await rerunStep("all", stem);' in editor_js


def test_bug_064_skipped_log_display_not_shown_as_success():
    """BUG-064: Bản ghi log có status='skipped' (chưa từng gửi request tới Gemini API do key vừa cạn/khóa
    hoặc model vào outage/slow/QPS trong lúc chờ) tuyệt đối không được hiển thị nhầm là '✓ Thành công'
    với phản hồi '(trống)' trên hộp thoại Nhật ký gọi Gemini."""
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    modals_js = read_frontend_source("modals")

    assert 'lg.status === "skipped"' in modals_js
    assert "formatSkippedLogLabels" in modals_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

globalThis.document = {{
  getElementById: () => null,
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ buildLogSummaryHtml, buildLogBodyHtml }} = await import("{modules_dir}/modals.js");

const skippedRequeue = {{
  step: "extract",
  attempt: 1,
  net_try: 24,
  model: "gemini-4-hydrogen",
  key_label: "Key #25 (...EPgA)",
  started_at: "2026-11-23T00:41:11",
  in_progress: false,
  phase: "done",
  wait_s: 5.9,
  wait_reason: "dispatch_stagger",
  status: "skipped",
  action: "requeue_after_wait",
  prompt: "Nội dung prompt mẫu",
}};
const s1 = buildLogSummaryHtml(skippedRequeue);
const b1 = buildLogBodyHtml(skippedRequeue);
assert.ok(!s1.includes("Thành công"), "Không được báo Thành công cho log skipped");
assert.ok(s1.includes("Đã bỏ qua"), "Phải hiển thị nhãn Đã bỏ qua");
assert.ok(s1.includes("chờ 5.9s, chưa gửi API"), "Phải thể hiện thời gian chờ và chưa gửi API");
assert.ok(!b1.includes("(trống)"), "Không được hiển thị (trống) cho log skipped");
assert.ok(b1.includes("0 RPD"), "Phải nêu rõ không tốn request / 0 RPD");
assert.ok(b1.includes("Lý do bỏ qua (chưa gửi tới Gemini):"));

for (const [act, expectToken] of [
  ["fallback_model_outage", "tạm hạ nhiệt"],
  ["fallback_slow_model", "quá chậm"],
  ["fallback_qps_wait", "429 QPS"],
  ["unknown_skip_action", "bỏ qua"],
]) {{
  const lg = {{ ...skippedRequeue, action: act, wait_s: 0 }};
  const sh = buildLogSummaryHtml(lg);
  const bh = buildLogBodyHtml(lg);
  assert.ok(!sh.includes("Thành công"), `Không báo Thành công với action=${{act}}`);
  assert.ok(sh.includes("Đã bỏ qua"));
  assert.ok(bh.includes(expectToken), `Thiếu mô tả '${{expectToken}}' với action=${{act}}`);
}}

const okLog = {{
  step: "extract",
  attempt: 1,
  net_try: 34,
  model: "gemini-4-hydrogen",
  key_label: "Key #36 (...KTMA)",
  started_at: "2026-11-23T00:42:21",
  in_progress: false,
  phase: "done",
  duration_s: 32.46,
  status: "completed",
  response_text: '{{"selections": []}}',
}};
const sOk = buildLogSummaryHtml(okLog);
const bOk = buildLogBodyHtml(okLog);
assert.ok(sOk.includes("✓ Thành công"));
assert.ok(sOk.includes("32.46s"));
assert.ok(bOk.includes("selections"));
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test BUG-064 thất bại:\n{proc.stderr}\n{proc.stdout}"


def test_bug_072_async_rerun_from_abstract_requeues_on_503_outage_and_auto_probes_to_completion(
    tmp_path, monkeypatch
):
    """BUG-072 (1):
    - Khi bấm 'AI: Từ Biên soạn' (async=True) và lượt chạy đầu gặp LLMAllModelsOutageError (bão 503),
      job KHÔNG được dừng chết ở trạng thái lỗi mà phải tự động lùi về hàng chờ bão 503
      (xuất `queued_rerun_outage_stems`, `queued_rerun_outage_s`, `outage_pause_remaining_s`),
      đợi hết hạ nhiệt rồi tự động thăm dò chạy lại đúng bước `from_abstract` tới khi hoàn tất.
    - Khi thành công, cờ cũ 'Gọi Gemini tạm nghỉ...' phải được dọn sạch khỏi `state.flags`.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import LLMAllModelsOutageError, MockClient
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: ["AIzaBug72_0001"])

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
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    docx_p = inp_dir / "M72001.docx"
    shutil.copy(fixture, docx_p)

    # Chuẩn bị file đã có nhãn + bản trích chọn hợp lệ sẵn (giống S86366 trước khi bấm 'AI: Từ Biên soạn')
    from tomtat.pipeline import step_extract, step_inspect
    from tomtat.prompts import PromptRenderer
    ws = FileWorkspace(cfg.work_dir, docx_p)
    st0 = ws.load_state()
    units0 = step_inspect(ws, cfg, st0)
    st0["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
    step_extract(ws, units0, MockClient(cfg), PromptRenderer(cfg.prompts_dir), cfg, st0)
    sample_ext = st0["extract"]["text"]
    st0["status"] = "da_co_nhap"
    ws.save_state(st0)

    calls: list[str] = []
    saw = {"outage_queued": False, "outage_files_api": False}

    class OneTimeOutageAbstractClient(MockClient):
        backoff_max = 0.0  # để pause <= 0.2s trong test

        def generate_json(self, step, system, prompt, schema, **kwargs):
            calls.append(step)
            if len(calls) == 1:
                raise LLMAllModelsOutageError(
                    "Gọi Gemini tạm nghỉ ở bước abstract: Toàn bộ model khả dụng đều đang hạ nhiệt sau bão 503.",
                    retry_after_s=0.18,
                    outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    client_inst = OneTimeOutageAbstractClient(cfg)
    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: client_inst)
    tc = app.test_client()

    r = tc.post(
        "/api/file/M72001/rerun",
        json={
            "step": "from_abstract",
            "async": True,
            "mock": False,
            "ignore_mismatch": True,
            "style": "khoa học",
            "extract": sample_ext,
        },
    )
    assert r.status_code == 202
    body = r.get_json()
    assert body["accepted"] is True
    job_id = body["job_id"]

    deadline = _t.monotonic() + 10.0
    final_bst = {}
    while _t.monotonic() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if "M72001" in (bst.get("queued_rerun_outage_stems") or []):
            saw["outage_queued"] = True
            files_resp = tc.get("/api/files").get_json()
            if "M72001" in (files_resp.get("queued_rerun_outage_stems") or []):
                saw["outage_files_api"] = True
        rec = (bst.get("recent_rerun_results") or {}).get("M72001")
        if rec and rec.get("job_id") == job_id and not bst.get("all_running") and not bst.get("queued_rerun_stems"):
            final_bst = bst
            break
        _t.sleep(0.02)

    assert final_bst, "Job chạy lại từ biên soạn không hoàn tất trong thời gian chờ"
    rec_final = final_bst["recent_rerun_results"]["M72001"]
    assert rec_final["ok"] is True
    assert not rec_final.get("error")
    assert saw["outage_queued"] is True
    assert saw["outage_files_api"] is True
    assert calls == ["abstract", "abstract"]  # Chỉ chạy đúng bước abstract, không chạy thừa label/extract

    st_after = ws.load_state()
    assert st_after["status"] == "da_co_nhap"
    assert (st_after.get("abstract") or {}).get("text", "").strip()
    assert not any("Gọi Gemini tạm nghỉ" in f for f in (st_after.get("flags") or []))


def test_bug_072_async_rerun_queues_immediately_during_503_outage_allows_judge_cancel_and_unlock(
    tmp_path, monkeypatch
):
    """BUG-072 (2):
    - Khi toàn bộ model non-lite đang hạ nhiệt bão 503 trên GeminiClient (hoặc batch đang nghỉ bão 503),
      bấm 'AI: Từ Biên soạn' (async=True) PHẢI vào hàng chờ ngay (queued=True, outage_paused=True,
      outage_pause_remaining_s > 0) và bắn 0 lượt API trong lúc đang hạ nhiệt.
    - Bước 'judge' (chạy trên *-lite khỏe mạnh) KHÔNG bị chặn oan bởi bão 503 của non-lite.
    - Bấm /stop khi đang chờ bão 503 hủy ngay lập tức (was_queued=True, 0 lượt gọi API).
    - Bấm /api/rpd/unlock mở hạ nhiệt model lập tức đánh thức rerun đang chờ 300s để chạy ngay.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMResult, MockClient
    from tomtat.pipeline import step_inspect
    from tomtat.services import batch_service as bs
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug72U_0001"]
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
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    for stem in ("M72010", "M72011", "M72012"):
        p = inp_dir / f"{stem}.docx"
        shutil.copy(fixture, p)
        ws = FileWorkspace(cfg.work_dir, p)
        st = ws.load_state()
        u = step_inspect(ws, cfg, st)
        ext_txt = " ".join(x["text"] for x in u["docs"][0]["units"][:4])
        st["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
        st["extract"] = {"text": ext_txt, "words": len(ext_txt.split()), "selections": {"1": [1, 2, 3, 4]}}
        st["abstract"] = {"text": "Bản biên soạn ngắn gọn mẫu.", "words": 6}
        st["status"] = "da_co_nhap"
        ws.save_state(st)

    real_cli = GeminiClient(cfg, keys)
    now_t = _t.time()
    for m in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        real_cli._model_outage_until[m] = now_t + 300.0
        real_cli._model_outage_strikes[m] = 1

    mock_helper = MockClient(cfg)
    gen_calls: list[tuple[str, str]] = []

    def fake_gen_json(step, system, prompt, schema, **kwargs):
        gen_calls.append((step, str(kwargs.get("log_dir") or "")))
        return mock_helper.generate_json(step, system, prompt, schema, **kwargs)

    monkeypatch.setattr(real_cli, "generate_json", fake_gen_json)
    monkeypatch.setattr(bs, "_CACHED_CLIENT", real_cli)
    monkeypatch.setattr(bs, "_CACHED_KEYS", list(keys))

    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: real_cli)
    tc = app.test_client()

    # 1. Bấm AI: Từ Biên soạn khi cả 3 non-lite đang outage 300s -> xếp hàng chờ ngay, 0 lượt gọi API!
    r1 = tc.post(
        "/api/file/M72010/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r1.status_code == 202
    d1 = r1.get_json()
    assert d1["queued"] is True
    assert d1["outage_paused"] is True
    assert d1["outage_pause_remaining_s"] >= 200
    _t.sleep(0.15)
    assert len(gen_calls) == 0

    # 2. Trong lúc M72010 đang chờ bão 503 non-lite, bấm AI: Chấm G-Eval (dùng *-lite khỏe mạnh) cho M72011 -> chạy ngay!
    r_judge = tc.post(
        "/api/file/M72011/rerun",
        json={"step": "judge", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_judge.status_code == 202
    dj = r_judge.get_json()
    assert dj["queued"] is False
    assert dj["outage_paused"] is False
    deadline = _t.monotonic() + 5.0
    while _t.monotonic() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        rec_j = (bst.get("recent_rerun_results") or {}).get("M72011")
        if rec_j and rec_j.get("job_id") == dj["job_id"]:
            assert rec_j["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("Bước judge (*-lite) bị kẹt oan sau rerun đang chờ bão 503 non-lite")
    assert [s for s, _ in gen_calls] == ["judge"]

    # 3. Bấm /stop cho M72010 khi đang chờ bão 503 -> hủy ngay lập tức (was_queued=True, vẫn 0 lần gọi abstract)
    r_stop = tc.post("/api/file/M72010/stop")
    assert r_stop.status_code == 200
    assert r_stop.get_json()["was_queued"] is True
    _t.sleep(0.1)
    assert "M72010" not in tc.get("/api/batch/status").get_json()["queued_rerun_stems"]
    assert all(s != "abstract" for s, _ in gen_calls)

    # 4. Đưa M72012 vào hàng chờ bão 503 (300s), rồi gọi /api/rpd/unlock cho gemini-4-hydrogen -> thức dậy chạy ngay!
    r2 = tc.post(
        "/api/file/M72012/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r2.status_code == 202
    d2 = r2.get_json()
    assert d2["queued"] is True and d2["outage_paused"] is True

    r_unlock = tc.post("/api/rpd/unlock", json={"model": "gemini-4-hydrogen"})
    assert r_unlock.status_code == 200
    assert r_unlock.get_json()["ok"] is True

    deadline2 = _t.monotonic() + 5.0
    while _t.monotonic() < deadline2:
        bst = tc.get("/api/batch/status").get_json()
        rec2 = (bst.get("recent_rerun_results") or {}).get("M72012")
        if rec2 and rec2.get("job_id") == d2["job_id"] and not bst.get("all_running"):
            assert rec2["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("M72012 không được đánh thức sau khi người dùng mở hạ nhiệt 503 qua /api/rpd/unlock")
    assert "abstract" in [s for s, _ in gen_calls]


def test_bug_072_batch_rerun_single_probe_resume_from_extract_and_frontend_contract(tmp_path, monkeypatch):
    """BUG-072 (3):
    - Phối hợp Batch đang tạm nghỉ bão 503 + Rerun 'AI: Từ Biên soạn': rerun xếp hàng ngay (0 gọi trong lúc nghỉ),
      khi hết hạ nhiệt chỉ thăm dò đúng 1 file tại một thời điểm (không bắn song song batch + rerun), rồi hoàn tất cả 2.
    - Chạy 'AI: Từ Trích chọn' (from_extract) xong bước extract nhưng gặp bão 503 ở bước abstract -> lần tự thăm dò lại
      phải nối tiếp từ bước abstract (KHÔNG gọi lại extract làm tốn RPD).
    - Kiểm tra hợp đồng static của state.js, sidebar.js, batch.js, editor.js (hiển thị đếm ngược bão 503 cho rerun
      và giữ nguyên bất biến BUG-056 không đưa giây đếm ngược vào queuedKey).
    """
    import shutil
    import threading
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import LLMAllModelsOutageError, MockClient
    from tomtat.pipeline import step_inspect
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: ["AIzaBug72C_0001"])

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
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    for stem in ("M72020", "M72021", "M72022"):
        p = inp_dir / f"{stem}.docx"
        shutil.copy(fixture, p)
        ws = FileWorkspace(cfg.work_dir, p)
        st = ws.load_state()
        u = step_inspect(ws, cfg, st)
        ext_txt = " ".join(x["text"] for x in u["docs"][0]["units"][:4])
        st["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
        st["extract"] = {"text": ext_txt, "words": len(ext_txt.split()), "selections": {"1": [1, 2, 3, 4]}}
        st["status"] = "chua_xu_ly"
        ws.save_state(st)

    # 1. Batch đang tạm nghỉ bão 503 + bấm AI: Từ Biên soạn -> xếp hàng chờ ngay, thăm dò 1 file/lượt rồi hoàn tất cả 2
    lock = threading.Lock()
    in_flight_calls = {"cur": 0, "probe_peak": 0, "first_probe_done": False}
    batch_tripped = {"done": False}
    pause_entered = threading.Event()
    call_log: list[str] = []

    class CoordinatedOutageClient(MockClient):
        backoff_max = 0.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            log_dir = str(kwargs.get("log_dir") or "")
            stem_tag = "M72021" if "M72021" in log_dir else ("M72020" in log_dir and "M72020" or step)
            with lock:
                if not batch_tripped["done"]:
                    batch_tripped["done"] = True
                    raise LLMAllModelsOutageError(
                        "Batch gặp bão 503",
                        retry_after_s=0.2,
                        outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                    )
                in_flight_calls["cur"] += 1
                if not in_flight_calls["first_probe_done"]:
                    in_flight_calls["probe_peak"] = max(in_flight_calls["probe_peak"], in_flight_calls["cur"])
                call_log.append(f"{stem_tag}:{step}")
            try:
                _t.sleep(0.06)
                return super().generate_json(step, system, prompt, schema, **kwargs)
            finally:
                with lock:
                    in_flight_calls["cur"] -= 1
                    in_flight_calls["first_probe_done"] = True

    coord_client = CoordinatedOutageClient(cfg)
    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda c, force_mock=False: coord_client
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: coord_client)
    tc = app.test_client()

    r_b = tc.post("/api/batch/start", json={"stems": ["M72020"], "concurrency": 2, "mock": False})
    assert r_b.status_code == 200 and r_b.get_json()["ok"] is True

    # Chờ batch đi vào trạng thái tạm nghỉ bão 503
    wait_dl = _t.monotonic() + 3.0
    while _t.monotonic() < wait_dl:
        if mgr._outage_pause_until > _t.time():
            pause_entered.set()
            break
        _t.sleep(0.01)
    assert pause_entered.is_set(), "Batch không vào trạng thái tạm nghỉ bão 503"

    # Bấm AI: Từ Biên soạn cho M72021 ngay lúc batch đang tạm nghỉ -> phải vào hàng chờ luôn
    r_rr = tc.post(
        "/api/file/M72021/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_rr.status_code == 202
    d_rr = r_rr.get_json()
    assert d_rr["queued"] is True
    assert d_rr["outage_paused"] is True

    # Đợi cả batch lẫn rerun tự thăm dò và hoàn tất
    fin_dl = _t.monotonic() + 10.0
    while _t.monotonic() < fin_dl:
        bst = tc.get("/api/batch/status").get_json()
        rec_rr = (bst.get("recent_rerun_results") or {}).get("M72021")
        if not bst["active"] and rec_rr and rec_rr.get("job_id") == d_rr["job_id"] and not bst.get("all_running"):
            break
        _t.sleep(0.02)

    bst_end = tc.get("/api/batch/status").get_json()
    assert bst_end["active"] is False
    assert bst_end["done_count"] == 1
    assert bst_end["err_count"] == 0
    assert bst_end["recent_rerun_results"]["M72021"]["ok"] is True
    assert in_flight_calls["probe_peak"] == 1  # Thăm dò đúng 1 file tại một thời điểm!

    # 2. from_extract thành công ở extract nhưng dính 503 ở abstract -> lần tự thăm dò lại chỉ gọi abstract (không đốt lại extract)
    fe_calls: list[str] = []

    class FailFirstAbstractClient(MockClient):
        backoff_max = 0.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            fe_calls.append(step)
            if step == "abstract" and fe_calls.count("abstract") == 1:
                raise LLMAllModelsOutageError(
                    "Bão 503 ở abstract",
                    retry_after_s=0.12,
                    outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    fe_cli = FailFirstAbstractClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: fe_cli)
    r_fe = tc.post(
        "/api/file/M72022/rerun",
        json={"step": "from_extract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_fe.status_code == 202
    fe_job_id = r_fe.get_json()["job_id"]
    fe_dl = _t.monotonic() + 10.0
    while _t.monotonic() < fe_dl:
        bst = tc.get("/api/batch/status").get_json()
        rec_fe = (bst.get("recent_rerun_results") or {}).get("M72022")
        if rec_fe and rec_fe.get("job_id") == fe_job_id and not bst.get("all_running") and not bst.get("queued_rerun_stems"):
            assert rec_fe["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("from_extract không tự thăm dò lại sau bão 503 ở bước abstract")
    assert fe_calls.count("extract") == 1
    assert fe_calls.count("abstract") == 2

    # 3. Hợp đồng giao diện JS (state.js, sidebar.js, batch.js, editor.js)
    static_mod = PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules"
    state_js = (static_mod / "state.js").read_text(encoding="utf-8")
    sidebar_js = (static_mod / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (static_mod / "batch.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    assert "QUEUED_OUTAGE_STEMS" in state_js and "isStemOutageQueued" in state_js and "formatPauseVi" in state_js
    assert "queued_rerun_outage_stems" in sidebar_js and "Chờ bão 503" in sidebar_js
    assert "queued_rerun_outage_stems" in batch_js and "LAST_OUTAGE_TICK_KEY" in batch_js
    assert "outage_paused" in editor_js and "Chờ bão 503" in editor_js


def test_bug_074_user_note_targeted_per_step_preserves_doc_first_lcp_and_saves_version_note(tmp_path):
    """BUG-074 (1): Ghi chú cho AI chỉ gửi vào đúng bước chạy lại, đặt ở cuối prompt giữ LCP < 250 (BUG-059),
    hỗ trợ cả nhánh compress_only & bước gộp label_extract, và ghi gọn vào note của mốc version AI."""
    from docx import Document

    from tomtat.config import load_config
    from tomtat.llm import LLMResult, MockClient, get_active_model_override
    from tomtat.pipeline import process_file
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    # 1) Kiểm tra cả 5 mẫu prompt giữ doc-first (LCP < 250) kể cả khi user_note giống hệt nhau
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    shared_note = "Tập trung nêu rõ nguyên nhân và số liệu chính, viết gọn súc tích."

    def _lcp_len(a: str, b: str) -> int:
        n = min(len(a), len(b))
        i = 0
        while i < n and a[i] == b[i]:
            i += 1
        return i

    budget = {
        "total_words": 200,
        "extract_min": 20,
        "extract_max": 100,
        "extract_target_low": 40,
        "extract_target_high": 90,
        "extract_target_mid": 66,
        "target_low_pct": 20,
        "target_high_pct": 45,
        "target_mid_pct": 33,
    }
    targets = {"direction": "shorter", "short_max": 42, "short_low": 29, "short_high": 36}
    docs_a = [{"n": 1, "words": 200}]
    docs_b = [{"n": 1, "words": 200}]

    for tpl, kwargs_a, kwargs_b in [
        (
            "label.md",
            {"docs": docs_a, "source_text": "Bài viết khoa học về sinh học biển Đại Tây Dương và hệ sinh thái rạn san hô.", "learned_label_memory": "", "user_note": shared_note},
            {"docs": docs_b, "source_text": "Thông tư hành chính quy định thủ tục cấp phép xây dựng tại khu đô thị mới.", "learned_label_memory": "", "user_note": shared_note},
        ),
        (
            "label_extract.md",
            {"docs": docs_a, "budget": budget, "query": "", "units_listing": "[1] (20 từ) Nghiên cứu mới tại vùng biển sâu phát hiện ba loài tảo mới.", "learned_label_memory": "", "user_note": shared_note},
            {"docs": docs_b, "budget": budget, "query": "", "units_listing": "[1] (20 từ) Ủy ban nhân dân tỉnh ban hành kế hoạch cải cách thủ tục hành chính.", "learned_label_memory": "", "user_note": shared_note},
        ),
        (
            "extract.md",
            {"docs": docs_a, "budget": budget, "query": "", "units_listing": "[1] (18 từ) Thí nghiệm đo độ dẫn điện của vật liệu graphene ở nhiệt độ phòng.", "retry_message": "", "user_note": shared_note},
            {"docs": docs_b, "budget": budget, "query": "", "units_listing": "[1] (18 từ) Doanh thu du lịch quý ba tăng mạnh nhờ tuyến đường sắt cao tốc mới.", "retry_message": "", "user_note": shared_note},
        ),
        (
            "abstract.md",
            {"style": "khoa học", "docs": docs_a, "extract": "Đoạn trích A", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "", "compress_only": False, "compress_info": None, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "【Thí nghiệm sinh học biển ghi nhận 18,5% san hô phục hồi.】", "user_note": shared_note},
            {"style": "khoa học", "docs": docs_b, "extract": "Đoạn trích B", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "", "compress_only": False, "compress_info": None, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "【Báo cáo kinh tế quý tư ghi nhận xuất khẩu gạo tăng 12%.】", "user_note": shared_note},
        ),
        (
            "abstract.md",
            {"style": "khoa học", "docs": docs_a, "extract": "Đoạn trích A", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "Bản nháp dài về thí nghiệm vật liệu bán dẫn thế hệ mới.", "compress_only": True, "compress_info": {"prev_words": 50, "prev_pct": "83.3", "excess_words": 8, "goal_low": 26, "goal_high": 34, "cut_pct": 38, "line_count": 1, "avg_words_per_line": 50}, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "", "user_note": shared_note},
            {"style": "khoa học", "docs": docs_b, "extract": "Đoạn trích B", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "Bản nháp dài về chính sách tín dụng xanh cho doanh nghiệp nhỏ.", "compress_only": True, "compress_info": {"prev_words": 50, "prev_pct": "83.3", "excess_words": 8, "goal_low": 26, "goal_high": 34, "cut_pct": 38, "line_count": 1, "avg_words_per_line": 50}, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "", "user_note": shared_note},
        ),
        (
            "judge.md",
            {"style": "khoa học", "style_guide": "", "docs": docs_a, "query": "", "extract": "A", "abstract": "Bản biên soạn về nghiên cứu sinh học phân tử tế bào gốc.", "abstract_words": 12, "source_text": "Gốc A", "merged_source": "【Gốc A】", "user_note": shared_note},
            {"style": "khoa học", "style_guide": "", "docs": docs_b, "query": "", "extract": "B", "abstract": "Bản biên soạn về quy hoạch hạ tầng giao thông đô thị.", "abstract_words": 12, "source_text": "Gốc B", "merged_source": "【Gốc B】", "user_note": shared_note},
        ),
    ]:
        pa = renderer.render(tpl, **kwargs_a)
        pb = renderer.render(tpl, **kwargs_b)
        assert shared_note in pa and shared_note in pb
        assert _lcp_len(pa, pb) < 250, f"{tpl} phá vỡ doc-first LCP < 250 khi có user_note"

    # 2) Kiểm tra định tuyến user_note theo bước trên pipeline thật (với judge.enabled=True & combine_label_extract=True)
    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["output"] = str(tmp_path / "output")
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    cfg["combine_label_extract"] = True
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = False

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    docx_path = inp_dir / "S74001.docx"
    doc = Document()
    tbl = doc.add_table(rows=8, cols=2)
    rows_content = [
        ("Query", "Nghiên cứu mới về năng lượng mặt trời cho kết quả gì?"),
        (
            "Văn bản 1",
            (
                "Nghiên cứu của Viện Vật lý công bố phương pháp chế tạo pin mặt trời perovskite đạt hiệu suất 28,4% trong phòng thí nghiệm. "
                "Nhóm tác giả đã thử nghiệm trên 120 mẫu liên tiếp trong 6 tháng để kiểm chứng độ bền nhiệt. "
                "Kết quả cho thấy lớp phủ mới giúp giảm 40% tốc độ suy giảm hiệu suất so với vật liệu cũ. "
                "Các chuyên gia đánh giá phương pháp này mở ra hướng thương mại hóa chi phí thấp cho ngành năng lượng sạch. "
                "Ngoài ra quy trình sản xuất có thể triển khai trên dây chuyền hiện hữu mà không cần đầu tư lại toàn bộ thiết bị."
            ),
        ),
        ("Tóm tắt trích chọn của AI", ""),
        ("Tóm tắt biên soạn của AI", ""),
        ("Phân loại phong cách chức năng", ""),
        ("Bản tóm tắt trích chọn đã sửa", ""),
        ("Bản tóm tắt biên soạn đã sửa", ""),
        ("Ghi chú", ""),
    ]
    for idx, (k, v) in enumerate(rows_content):
        tbl.cell(idx, 0).text = k
        tbl.cell(idx, 1).text = v
    doc.save(docx_path)

    recorded: list[tuple[str, str, str | None]] = []

    class _RecordingClient(MockClient):
        # Cố tình giữ chữ ký generate_json cũ (không có tham số model_override) để bảo chứng tương thích ngược!
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            recorded.append((step, prompt, get_active_model_override()))
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    cli = _RecordingClient(cfg)

    # 2a) Chạy lại cả bài (all): label_extract + abstract nhận user_note & model_override; judge tự động KHÔNG nhận cả hai!
    res_all = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        restart=True,
        ignore_mismatch=True,
        user_note="Giữ con số 28,4% và 40%",
        model_override="gemini-3.8-flash",
    )
    assert not res_all.get("error")
    step_map_all = {s: (p, m) for s, p, m in recorded}
    assert "label_extract" in step_map_all and "abstract" in step_map_all and "judge" in step_map_all
    assert "Giữ con số 28,4% và 40%" in step_map_all["label_extract"][0]
    assert step_map_all["label_extract"][1] == "gemini-3.8-flash"
    assert "Giữ con số 28,4% và 40%" in step_map_all["abstract"][0]
    assert step_map_all["abstract"][1] == "gemini-3.8-flash"
    assert "Giữ con số 28,4% và 40%" not in step_map_all["judge"][0]
    assert step_map_all["judge"][1] is None  # judge tự động vẫn dùng Flash-Lite (BUG-032)

    ws = FileWorkspace(cfg.work_dir, docx_path)
    vers = ws.list_draft_versions()
    assert vers[0]["note"] == "[Model: gemini-3.8-flash] [Ghi chú AI] Giữ con số 28,4% và 40%"

    # 2b) Chạy từ Biên soạn (from_abstract): chỉ abstract nhận user_note & model_override; judge tự động không nhận
    recorded.clear()
    res_abs = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="from_abstract",
        ignore_mismatch=True,
        user_note="Điều chỉnh giọng văn ngắn gọn hơn",
        model_override="gemini-4-hydrogen",
    )
    assert not res_abs.get("error")
    step_map_abs = {s: (p, m) for s, p, m in recorded}
    assert set(step_map_abs.keys()) == {"abstract", "judge"}
    assert "Điều chỉnh giọng văn ngắn gọn hơn" in step_map_abs["abstract"][0]
    assert step_map_abs["abstract"][1] == "gemini-4-hydrogen"
    assert "Điều chỉnh giọng văn ngắn gọn hơn" not in step_map_abs["judge"][0]
    assert step_map_abs["judge"][1] is None

    # 2c) Chạy trực tiếp Chấm G-Eval (judge): judge NHẬN cả user_note lẫn model_override!
    recorded.clear()
    res_j = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="judge",
        ignore_mismatch=True,
        user_note="Kiểm tra kỹ số liệu 28,4%",
        model_override="gemini-3.6-flash",
    )
    assert not res_j.get("error")
    assert len(recorded) == 1 and recorded[0][0] == "judge"
    assert "Kiểm tra kỹ số liệu 28,4%" in recorded[0][1]
    assert recorded[0][2] == "gemini-3.6-flash"

    # 2d) Chạy bước gộp đơn label_extract: chỉ label_extract nhận user_note & model_override
    recorded.clear()
    res_le = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="label_extract",
        ignore_mismatch=True,
        user_note="Ưu tiên câu đầu và câu cuối",
        model_override="gemini-3.5-flash-lite",
    )
    assert not res_le.get("error")
    assert all(s in ("label_extract", "extract") for s, _, _ in recorded)
    assert all("Ưu tiên câu đầu và câu cuối" in p and m == "gemini-3.5-flash-lite" for _, p, m in recorded)
    assert ws.list_draft_versions()[0]["source"] == "ai:label_extract"
    assert ws.list_draft_versions()[0]["note"] == "[Model: gemini-3.5-flash-lite] [Ghi chú AI] Ưu tiên câu đầu và câu cuối"


def test_bug_074_strict_model_override_locks_model_no_fallback_and_thread_isolated(tmp_path, monkeypatch):
    """BUG-074 (2): GeminiClient với bind_model_override khóa cứng đúng model đã chọn:
    vượt model_by_step & reserve_lite_until_non_lite_exhausted, 0 fallback khi hết RPD/503/outage,
    ghi model_override vào log, và hoàn toàn cách ly giữa các luồng chạy song song."""
    import json
    import threading
    import time as _t
    from types import SimpleNamespace
    import pytest

    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError, LLMError, bind_model_override

    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["gemini"]["backoff_base_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["min_interval_s"] = {m: 0.0 for m in (
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"
    )}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["use_streaming"] = False
    cfg["gemini"]["background_execution"] = "never"
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = True
    cfg["gemini"]["allow_lite_on_all_non_lite_outage"] = True
    cfg["gemini"]["model_outage_threshold"] = 1
    cfg["gemini"]["model_outage_cooldown_s"] = 180
    cfg["gemini"]["max_503_retries_per_model"] = 1

    calls: list[tuple[str, str]] = []
    fail_models: set[str] = set()
    call_lock = threading.Lock()
    barrier = threading.Barrier(2)
    use_barrier = {"on": False}

    class _FakeErr503(Exception):
        status_code = 503

    class _FakeInteractions:
        def __init__(self, key: str):
            self._key = key

        def create(self, **kwargs):
            model = kwargs["model"]
            with call_lock:
                calls.append((self._key, model))
            if use_barrier["on"]:
                try:
                    barrier.wait(timeout=3.0)
                except threading.BrokenBarrierError:
                    pass
            if model in fail_models:
                raise _FakeErr503("503 UNAVAILABLE: high demand")
            return SimpleNamespace(
                id="int_ok",
                status="completed",
                output_text=json.dumps({"ok": True, "m": model}),
                usage=SimpleNamespace(
                    total_input_tokens=10,
                    total_output_tokens=10,
                    total_thought_tokens=0,
                    total_cached_tokens=0,
                    total_tokens=20,
                ),
            )

    class _FakeGenai:
        class Client:
            def __init__(self, api_key: str, **_kw):
                self.interactions = _FakeInteractions(api_key)

    cli = GeminiClient(cfg, ["KEY_A_1234", "KEY_B_5678"])
    cli._genai = _FakeGenai
    cli._clients.clear()
    monkeypatch.setattr(cli, "sync_keys", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "sync_config", lambda *a, **kw: None)

    log_dir = tmp_path / "work" / "S74" / "logs"

    # A) Vượt model_by_step (label_extract mặc định là 3.8-flash; judge mặc định là 3.5-flash-lite)
    with bind_model_override("gemini-4-hydrogen"):
        r_le = cli.generate_json("label_extract", "sys", "prompt A", {}, log_dir=log_dir, attempt=1)
        r_j = cli.generate_json("judge", "sys", "prompt B", {}, log_dir=log_dir, attempt=1)
    assert r_le.model == "gemini-4-hydrogen"
    assert r_j.model == "gemini-4-hydrogen"
    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 2
    assert json.loads(log_files[0].read_text(encoding="utf-8")).get("model_override") == "gemini-4-hydrogen"

    # B) Vượt reserve_lite_until_non_lite_exhausted=True khi user chủ động chọn *-lite cho bước abstract
    calls.clear()
    with bind_model_override("gemini-3.5-flash-lite"):
        r_lite = cli.generate_json("abstract", "sys", "prompt C", {}, attempt=1)
    assert r_lite.model == "gemini-3.5-flash-lite"
    assert [m for _, m in calls] == ["gemini-3.5-flash-lite"]

    # C) Hết RPD trên tất cả key của model đã chọn -> 0 gọi model khác, báo lỗi rõ tên model khóa
    calls.clear()
    for k in cli._api_keys:
        cli._exhausted.add((k, "gemini-4-hydrogen"))
        cli._exhausted_meta[(k, "gemini-4-hydrogen")] = {"reason": "429_daily"}
    with bind_model_override("gemini-4-hydrogen"):
        with pytest.raises(LLMError) as exc_rpd:
            cli.generate_json("abstract", "sys", "prompt D", {}, attempt=1)
    assert calls == []
    assert "gemini-4-hydrogen" in str(exc_rpd.value)
    assert "đã khóa cứng model" in str(exc_rpd.value)
    for k in cli._api_keys:
        cli._exhausted.discard((k, "gemini-4-hydrogen"))
        cli._exhausted_meta.pop((k, "gemini-4-hydrogen"), None)

    # D) Model khóa gặp 503 -> fail-fast sau đúng 1 phát, KHÔNG fallback sang 3.6/lite dù allow_lite_on_all_non_lite_outage=True
    calls.clear()
    fail_models.add("gemini-3.8-flash")
    with bind_model_override("gemini-3.8-flash"):
        with pytest.raises(LLMAllModelsOutageError) as exc_503:
            cli.generate_json("abstract", "sys", "prompt E", {}, attempt=1)
    assert [m for _, m in calls] == ["gemini-3.8-flash"]
    assert "gemini-3.8-flash" in str(exc_503.value)
    assert "đã khóa cứng model" in str(exc_503.value)

    # D2) Gọi lại ngay khi 3.8-flash đang hạ nhiệt outage -> 0 lượt API thừa!
    calls.clear()
    with bind_model_override("gemini-3.8-flash"):
        with pytest.raises(LLMAllModelsOutageError) as exc_out:
            cli.generate_json("abstract", "sys", "prompt E2", {}, attempt=1)
    assert calls == []
    assert "gemini-3.8-flash" in str(exc_out.value)
    assert cli.get_earliest_outage_remaining_s("abstract", model_override="gemini-3.8-flash") > 0.0
    assert cli.get_earliest_outage_remaining_s("abstract", model_override="gemini-3.6-flash") == 0.0
    fail_models.clear()
    cli._model_outage_until.clear()
    cli._model_recovering.clear()

    # E) Cách ly đa luồng: 2 luồng chạy đồng thời trên cùng 1 GeminiClient
    calls.clear()
    use_barrier["on"] = True
    thread_models: dict[str, str] = {}

    def _w1():
        with bind_model_override("gemini-3.5-flash-lite"):
            thread_models["t1"] = cli.generate_json("abstract", "sys", "prompt T1", {}, attempt=1).model

    def _w2():
        thread_models["t2"] = cli.generate_json("abstract", "sys", "prompt T2", {}, attempt=1).model

    t1 = threading.Thread(target=_w1)
    t2 = threading.Thread(target=_w2)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    use_barrier["on"] = False
    assert thread_models == {"t1": "gemini-3.5-flash-lite", "t2": "gemini-4-hydrogen"}


def test_bug_074_api_rerun_note_strict_model_validation_and_outage_bypass(tmp_path, monkeypatch):
    """BUG-074 (3): API /api/file/<stem>/rerun validate model, truyền note & model_override xuống pipeline/log,
    không auto-retry vô ích khi model khóa hết RPD, và bỏ qua hàng chờ outage của model khác khi chọn model khỏe."""
    import shutil
    import time as _t
    import pytest

    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient, get_active_model_override
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["output"] = str(tmp_path / "output")
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    cfg["batch_auto_retries"] = 2
    cfg["batch_retry_cooldown_s"] = 30.0
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    docx_path = inp_dir / "M74002.docx"
    shutil.copy(fixture, docx_path)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1) HTML & /api/files trả đầy đủ danh sách configured_models
    html_home = tc.get("/").get_data(as_text=True)
    assert 'id="sel-rerun-model"' in html_home
    assert 'value="gemini-4-hydrogen"' in html_home
    assert 'id="ai-note"' in html_home

    files_resp = tc.get("/api/files").get_json()
    assert "gemini-4-hydrogen" in (files_resp.get("configured_models") or [])
    assert "gemini-3.5-flash-lite" in (files_resp.get("configured_models") or [])

    # 2) Chặn model không hợp lệ với HTTP 400
    r_bad = tc.post(
        "/api/file/M74002/rerun",
        json={"step": "all", "model": "gemini-khong-ton-tai", "mock": True, "ignore_mismatch": True},
    )
    assert r_bad.status_code == 400
    assert r_bad.get_json().get("validation_error") is True

    # 3) Chạy lại với model khóa + ghi chú -> lưu version note & xuất model_override trong logs
    r_ok = tc.post(
        "/api/file/M74002/rerun",
        json={
            "step": "all",
            "model": "gemini-3.6-flash",
            "note": "Nhấn mạnh mốc 1/7/2026 và 30%",
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["ok"] is True
    assert d_ok["model_override"] == "gemini-3.6-flash"
    assert d_ok["state"]["abstract"]["model_used"] == "gemini-3.6-flash"
    assert d_ok["versions"][0]["note"] == "[Model: gemini-3.6-flash] [Ghi chú AI] Nhấn mạnh mốc 1/7/2026 và 30%"

    logs_resp = tc.get("/api/file/M74002/logs").get_json()
    assert any(item.get("model_override") == "gemini-3.6-flash" for item in (logs_resp.get("logs") or []))

    # 4) Khi non-lite đang bão 503 (outage pause), chạy lại async với model khỏe (3.5-flash-lite) KHÔNG bị kẹt hàng chờ outage!
    class _OutageBypassClient(MockClient):
        backoff_max = 2.0

        def get_earliest_outage_remaining_s(self, step=None, *, model_override=None):
            if model_override == "gemini-3.5-flash-lite":
                return 0.0
            return 120.0

    bypass_cli = _OutageBypassClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: bypass_cli)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    with mgr._slot_cv:
        mgr._outage_pause_until = _t.time() + 120.0
        mgr._outage_pause_reason = "Bão 503 non-lite"

    r_byp = tc.post(
        "/api/file/M74002/rerun",
        json={
            "step": "from_abstract",
            "model": "gemini-3.5-flash-lite",
            "note": "Chạy nhanh bằng lite",
            "async": True,
            "mock": False,
            "ignore_mismatch": True,
        },
    )
    assert r_byp.status_code == 202
    byp_data = r_byp.get_json()
    assert byp_data["outage_paused"] is False
    assert byp_data["queued"] is False
    byp_job_id = byp_data["job_id"]
    dl = _t.monotonic() + 5.0
    while _t.monotonic() < dl:
        bst = tc.get("/api/batch/status").get_json()
        rec = (bst.get("recent_rerun_results") or {}).get("M74002")
        if rec and rec.get("job_id") == byp_job_id and not bst.get("all_running"):
            assert rec["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("Rerun khóa cứng model khỏe không hoàn tất ngay trong lúc non-lite đang outage")

    with mgr._slot_cv:
        mgr._outage_pause_until = 0.0
        mgr._outage_pause_reason = ""

    # 5) Khi model khóa hết RPD (nhưng model khác vẫn còn RPD) -> trả 400 ngay sau đúng 1 lần gọi (không ngủ retry 30s)
    strict_calls = {"n": 0}

    class _StrictExhaustedClient(MockClient):
        backoff_max = 2.0

        def _all_configured_models(self):
            return ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]

        def _has_available_key(self, model):
            return model != "gemini-4-hydrogen"

        def generate_json(self, step, system, prompt, schema, **kwargs):
            strict_calls["n"] += 1
            m = get_active_model_override()
            raise LLMError(
                f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({m}) đã hết hạn mức RPD "
                "trên tất cả 1 API key — đã khóa cứng model nên không tự chuyển sang model khác."
            )

    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: _StrictExhaustedClient(cfg))
    t0 = _t.monotonic()
    r_exh = tc.post(
        "/api/file/M74002/rerun",
        json={"step": "from_abstract", "model": "gemini-4-hydrogen", "mock": False, "ignore_mismatch": True},
    )
    elapsed = _t.monotonic() - t0
    assert r_exh.status_code == 400
    assert strict_calls["n"] == 1
    assert elapsed < 5.0
    assert "đã khóa cứng model" in (r_exh.get_json().get("error") or "")


def test_bug_074_frontend_ai_note_and_model_selector_contract():
    """BUG-074 (4): Kiểm tra hợp đồng HTML/CSS/JS và runtime Node ESM cho #sel-rerun-model, #ai-note,
    cập nhật RPD động, tự xóa ghi chú khi đổi file, giữ đúng 4 nút data-rerun (BUG-057) và badge log."""
    import re
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = read_frontend_source("css")
    app_js = (web_dir / "static" / "app.js").read_text(encoding="utf-8")
    sidebar_js = (web_dir / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    modals_js = read_frontend_source("modals")

    # Giữ nguyên đúng 4 nút data-rerun theo BUG-057/BUG-063
    assert re.findall(r'data-rerun="([^"]+)"', html) == ["all", "from_extract", "from_abstract", "judge"]
    for el_id in ("sel-rerun-model", "btn-reset-rerun-model", "ai-note", "btn-clear-ai-note", "version-note"):
        assert f'id="{el_id}"' in html
    for cls in (".ai-rerun-panel", ".ai-rerun-controls", ".ai-model-select.is-locked", ".ai-note-input.has-note", ".log-badge-locked-model"):
        assert cls in css
    assert "syncAiRerunControlsUI" in app_js and "syncAiRerunControlsUI" in editor_js
    assert "syncRerunModelSelect" in sidebar_js
    assert "model_override" in modals_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (web_dir / "static" / "modules").resolve().as_uri()
    script = textwrap.dedent(f"""\
    import assert from "node:assert/strict";

    function makeClassList() {{
      return {{
        _set: new Set(),
        add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
        remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
        toggle(x, force) {{
          if (force === undefined) {{
            if (this._set.has(x)) this._set.delete(x);
            else this._set.add(x);
          }} else if (force) this._set.add(x);
          else this._set.delete(x);
        }},
        contains(x) {{ return this._set.has(x); }},
      }};
    }}

    function makeEl(id = "", tag = "div") {{
      const el = {{
        id, tagName: tag.toUpperCase(),
        value: "", textContent: "", innerHTML: "", disabled: false, title: "",
        dataset: {{}}, style: {{}}, children: [],
        get options() {{ return this.children; }},
        appendChild(c) {{ this.children.push(c); return c; }},
        addEventListener() {{}},
        setAttribute() {{}},
        removeAttribute(attr) {{ if (attr === "title") this.title = ""; }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
      }};
      Object.defineProperty(el, "innerHTML", {{
        get() {{ return this._ih || ""; }},
        set(v) {{ this._ih = v; if (v === "") this.children = []; }},
      }});
      el.classList = makeClassList();
      return el;
    }}

    const els = new Map();
    for (const id of [
      "rpd-models-list", "sel-rerun-model", "btn-reset-rerun-model", "ai-note", "btn-clear-ai-note",
      "sel-style", "txt-extract", "txt-abstract", "version-note", "empty-state", "editor-pane",
      "cur-filename", "cur-meta", "cur-status", "flags-box", "suspicious-review-banner",
      "query-box", "budget-hint", "ai-extract-ref", "ai-abstract-ref",
      "model-badge-label", "model-badge-extract", "model-badge-abstract", "model-badge-judge",
      "label-conf", "label-reason", "label-per-doc", "label-stale-prompt", "abstract-stale-prompt",
      "card-extract", "card-abstract", "judge-card", "judge-content",
      "stale-badge-extract", "stale-badge-abstract", "stale-badge-judge",
      "docs-container", "versions-list", "versions-count", "versions-count-btn",
      "cur-version-badge", "version-dirty-badge", "btn-save", "btn-rollback-prev",
      "btn-stop-file-ai", "btn-approve", "btn-manual-discard", "btn-resplit-units",
      "batch-progress", "btn-stop-batch", "btn-run-pending", "toast", "file-list", "done-list",
      "m-total", "m-ext", "m-compress", "m-abs", "m-abs-target", "m-ratio", "m-ratio-label",
      "m-edit-cov", "m-rouge2", "m-bart", "m-geval", "ext-word-inline", "abs-word-inline",
      "abs-target-inline", "issues-list", "verbatim-bar", "filter-status",
      "cnt-total", "cnt-draft", "cnt-unprocessed", "cnt-suspicious", "cnt-approved",
      "badge-pending", "done-count", "btn-clear-pending", "btn-clear-approved"
    ]) {{
      els.set(id, makeEl(id));
    }}
    els.get("sel-rerun-model").value = "auto";
    els.get("sel-style").value = "khoa học";
    els.get("txt-extract").value = "Nội dung trích chọn hợp lệ.";

    const sentRequests = [];
    globalThis.fetch = async (url, opts = {{}}) => {{
      const body = opts.body ? JSON.parse(opts.body) : null;
      sentRequests.push({{ url, body }});
      if (url.endsWith("/rerun")) {{
        return {{
          ok: true, status: 202,
          json: async () => ({{ ok: true, accepted: true, job_id: "j1", queued: false, batch_status: {{}} }}),
        }};
      }}
      if (url.endsWith("/suspicious-decision")) {{
        return {{
          ok: true, status: 200,
          json: async () => ({{
            ok: true,
            enqueued_in_batch: false,
            state: {{ stem: "S2", file: "S2.docx", status: "chua_xu_ly", status_vi: "chưa xử lý", is_suspicious: true, suspicious_decision: "valid", label: {{}}, extract: {{}}, abstract: {{}} }},
          }}),
        }};
      }}
      return {{ ok: true, status: 200, json: async () => ({{ files: [], rpd_status: [] }}) }};
    }};
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: (tag) => makeEl("", tag),
      querySelectorAll: () => [],
      querySelector: () => null,
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderRpdStatus, syncRerunModelSelect }} = await import("{modules_dir}/sidebar.js");
    const {{ renderEditor, rerunStep, submitSuspiciousDecision, syncAiRerunControlsUI }} = await import("{modules_dir}/editor.js");
    const {{ buildLogSummaryHtml }} = await import("{modules_dir}/modals.js");

    // 1. syncRerunModelSelect cập nhật nhãn RPD sống và giữ nguyên model người dùng đang chọn
    els.get("sel-rerun-model").value = "gemini-3.6-flash";
    renderRpdStatus([
      {{ model: "gemini-4-hydrogen", used: 20, limit: 20, key_count: 1, exhausted_keys: 1, available_keys: 0 }},
      {{ model: "gemini-3.6-flash", used: 2, limit: 20, key_count: 1, exhausted_keys: 0, available_keys: 1 }},
    ]);
    assert.equal(els.get("sel-rerun-model").value, "gemini-3.6-flash");
    assert.ok(els.get("sel-rerun-model").classList.contains("is-locked"));
    assert.ok(!els.get("btn-reset-rerun-model").classList.contains("hidden"));
    const optTexts = els.get("sel-rerun-model").options.map((o) => o.textContent);
    assert.ok(optTexts.some((t) => t.includes("gemini-4-hydrogen") && t.includes("hết RPD")));
    assert.ok(optTexts.some((t) => t.includes("gemini-3.6-flash") && t.includes("còn 18/20")));

    // 2. rerunStep gửi note & model khóa trong payload và hiện tên model khóa ở toast
    store.CURRENT_STEM = "S1";
    store.CURRENT_STATE = {{ stem: "S1", file: "S1.docx", status: "da_co_nhap", status_vi: "đã có nháp", is_suspicious: false, label: {{ value: "khoa học" }}, extract: {{ text: "Nội dung trích chọn hợp lệ." }}, abstract: {{ text: "Bản biên soạn" }} }};
    store.CURRENT_UNITS = {{ docs: [], budget: {{ total_words: 100, extract_min: 10, extract_max: 50, extract_target_low: 20, extract_target_high: 45, extract_target_mid: 33 }}, query: "" }};
    els.get("ai-note").value = "Viết ngắn gọn thành 2 câu";
    syncAiRerunControlsUI();
    assert.ok(els.get("ai-note").classList.contains("has-note"));
    assert.ok(!els.get("btn-clear-ai-note").classList.contains("hidden"));
    await rerunStep("from_abstract");
    const rerunReq = sentRequests.find((r) => r.url.includes("/S1/rerun"));
    assert.ok(rerunReq);
    assert.equal(rerunReq.body.note, "Viết ngắn gọn thành 2 câu");
    assert.equal(rerunReq.body.model, "gemini-3.6-flash");
    assert.ok(els.get("toast").textContent.includes("gemini-3.6-flash"));

    // 3. Chuyển sang file khác (S2): #ai-note tự xóa trắng, #sel-rerun-model giữ nguyên
    store.RUNNING_STEMS.clear();
    store.LOCAL_RERUN_STEMS.clear();
    store.CURRENT_STEM = "S2";
    store.CURRENT_STATE = {{ stem: "S2", file: "S2.docx", status: "chua_xu_ly", status_vi: "chưa xử lý", is_suspicious: true, suspicious_decision: "", label: {{}}, extract: {{}}, abstract: {{}} }};
    renderEditor([]);
    assert.equal(els.get("ai-note").value, "");
    assert.equal(els.get("sel-rerun-model").value, "gemini-3.6-flash");

    // 4. submitSuspiciousDecision("valid") tự chạy AI nhưng KHÔNG mang theo #ai-note hay #sel-rerun-model khóa
    els.get("ai-note").value = "Ghi chú không được gửi";
    sentRequests.length = 0;
    await submitSuspiciousDecision("valid");
    const suspRerun = sentRequests.find((r) => r.url.includes("/S2/rerun"));
    assert.ok(suspRerun);
    assert.equal(suspRerun.body.note, undefined);
    assert.equal(suspRerun.body.model, undefined);

    // 5. buildLogSummaryHtml hiển thị badge chọn tay khi có model_override
    const sumHtml = buildLogSummaryHtml({{
      started_at: "2026-11-24T04:00:00", step: "abstract", attempt: 1, net_try: 1,
      model: "gemini-3.6-flash", model_override: "gemini-3.6-flash", duration_s: 3.2,
    }});
    assert.ok(sumHtml.includes("chọn tay"));
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node test BUG-074 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_086_single_rerun_concurrency_reflected_in_status_files_and_auto_reset(tmp_path, monkeypatch):
    """BUG-086 (Backend):
    1) Khi max_workers=2 nhưng chạy lại đơn lẻ với concurrency=1, /api/file/<stem>/rerun,
       /api/batch/status, /api/files và /api/file/<stem>/logs PHẢI trả allowed_workers == 1
       (kể cả suốt thời gian bài kế tiếp đang chờ và lên chạy), và chỉ reset về 2 khi rảnh hẳn.
    2) Nếu đang chạy bài 1 với concurrency=1 rồi người dùng đổi về concurrency='auto' để chạy bài 2
       (không có batch), bài 2 được mở lên 2/2 luồng ngay; nhưng nếu đang có batch concurrency=1
       thì batch cap vẫn thắng tuyệt đối (allowed_workers == 1).
    """
    import threading
    import time as _time
    from pathlib import Path
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.config import load_config
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["llm"] = {"provider": "openai_compat"}
    cfg["openai_compat"]["max_workers"] = 2
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    monkeypatch.setattr(cfg, "reload", lambda: None)

    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    for s in ("S1", "S2", "B1", "B2"):
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)
        ws = FileWorkspace(tmp_path / "work", tmp_path / "input" / f"{s}.docx")
        ws.save_state({
            "file": f"{s}.docx",
            "stem": s,
            "status": "da_co_nhap",
            "label": {"value": "báo chí - công luận", "confidence": "cao"},
            "extract": {"text": "Câu trích mẫu hợp lệ.", "words": 5, "selections": {"1": [1]}},
            "abstract": {"text": "Tóm tắt mẫu.", "words": 3},
        })

    entered: dict[str, threading.Event] = {}
    gates: dict[str, threading.Event] = {}
    for s in ("S1", "S2", "B1", "B2"):
        entered[s] = threading.Event()
        gates[s] = threading.Event()

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        if stem in entered:
            entered[stem].set()
        if stem in gates:
            gates[stem].wait(timeout=5.0)
        ws = FileWorkspace(cfg_.work_dir, docx_path)
        st = ws.load_state()
        st["status"] = "da_co_nhap"
        ws.save_state(st)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: object())

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # 1. Chạy đơn lẻ S1 với concurrency=1 -> mọi endpoint đều báo allowed_workers == 1
    r1 = tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True})
    assert r1.status_code == 202
    d1 = r1.get_json()
    assert d1["queued"] is False
    assert d1["allowed_workers"] == 1
    assert d1["batch_status"]["allowed_workers"] == 1
    assert entered["S1"].wait(timeout=3.0)

    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1
    assert tc.get("/api/files").get_json()["allowed_workers"] == 1
    assert tc.get("/api/file/S1/logs").get_json()["allowed_workers"] == 1

    # 2. Bấm thêm S2 với concurrency=1 -> S2 vào hàng chờ, mẫu số vẫn là 1
    r2 = tc.post("/api/file/S2/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True})
    assert r2.status_code == 202
    d2 = r2.get_json()
    assert d2["queued"] is True and d2["queue_position"] == 1
    assert d2["allowed_workers"] == 1
    assert d2["batch_status"]["allowed_workers"] == 1

    # Thả S1 -> S2 lên chạy -> status() vẫn giữ allowed_workers == 1
    gates["S1"].set()
    assert entered["S2"].wait(timeout=3.0)
    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1

    # Thả S2 -> hết rerun -> status() khôi phục allowed_workers == 2
    gates["S2"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)
    assert st["allowed_workers"] == 2

    # 3. S1 chạy với concurrency=1, người dùng chủ động đổi dropdown về "auto" và bấm S2 -> mở lên 2/2
    for s in ("S1", "S2"):
        entered[s].clear()
        gates[s].clear()
    assert tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True}).get_json()["allowed_workers"] == 1
    assert entered["S1"].wait(timeout=3.0)
    r2_auto = tc.post("/api/file/S2/rerun", json={"step": "from_abstract", "async": True, "concurrency": "auto", "mock": True}).get_json()
    assert r2_auto["queued"] is False
    assert r2_auto["allowed_workers"] == 2
    assert r2_auto["batch_status"]["allowed_workers"] == 2
    assert entered["S2"].wait(timeout=3.0)
    gates["S1"].set()
    gates["S2"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    # 4. Batch đang chạy với concurrency=1 -> rerun gửi concurrency="auto" vẫn phải bị khóa 1/1
    for s in ("B1", "B2", "S1"):
        entered[s].clear()
        gates[s].clear()
    gates["B2"].set()
    gates["S1"].set()
    rb = tc.post("/api/batch/start", json={"stems": ["B1", "B2"], "concurrency": 1, "mock": True}).get_json()
    assert rb["ok"] is True
    assert entered["B1"].wait(timeout=3.0)
    rs1 = tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": "auto", "mock": True}).get_json()
    assert rs1["queued"] is True
    assert rs1["allowed_workers"] == 1
    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1
    gates["B1"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["active"] and not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)


def test_bug_086_frontend_concurrency_dropdown_and_pool_scaling_preserve_allowed_workers():
    """BUG-086 (Frontend):
    1) syncPoolScalingUI(..., { preserveAllowedWorkers: true }) không được ghi đè store.ALLOWED_WORKERS
       của lượt đang chạy (vd 1 luồng) bằng recommended_workers (2).
    2) getEffectiveAllowedWorkers() và syncRunningProgressBar() hiển thị đúng 1/1 luồng khi người dùng
       chọn '1' ở #sel-concurrency dù max_workers=2; đổi dropdown cập nhật ngay; nhưng khi BATCH_ACTIVE=true
       thì bám cứng số luồng thực của batch đang chạy.
    3) app.js gắn sự kiện change cho #sel-concurrency và editor.js dùng getEffectiveAllowedWorkers().
    """
    import shutil
    import subprocess

    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert "export function getEffectiveAllowedWorkers" in sidebar_js
    assert "preserveAllowedWorkers" in sidebar_js
    assert "preserveAllowedWorkers" in batch_js
    assert "getEffectiveAllowedWorkers" in editor_js
    assert 'sel-concurrency' in app_js and "syncRunningProgressBar" in app_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elements = new Map();
function makeEl(id, extra = {{}}) {{
  const cls = new Set();
  const el = {{
    id,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    options: [],
    classList: {{
      add: (...cs) => cs.forEach((c) => cls.add(c)),
      remove: (...cs) => cs.forEach((c) => cls.delete(c)),
      toggle: (c, f) => (f ? cls.add(c) : cls.delete(c)),
      contains: (c) => cls.has(c),
    }},
    querySelector: () => null,
    appendChild: (o) => el.options.push(o),
    ...extra,
  }};
  elements.set(id, el);
  return el;
}}

const box = makeEl("batch-progress");
makeEl("btn-stop-batch");
makeEl("btn-run-pending");
const sel = makeEl("sel-concurrency", {{ value: "1" }});

globalThis.document = {{
  getElementById: (id) => elements.get(id) || null,
  createElement: (tag) => ({{ tagName: tag.toUpperCase(), value: "", textContent: "" }}),
}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ getEffectiveAllowedWorkers, syncPoolScalingUI, syncRunningProgressBar }} = await import("{modules_dir}/sidebar.js");

// 1. syncPoolScalingUI với preserveAllowedWorkers=true giữ nguyên store.ALLOWED_WORKERS=1
store.ALLOWED_WORKERS = 1;
syncPoolScalingUI({{ provider: "openai_compat", recommended_workers: 2, max_workers: 2, concurrency_options: [1, 2] }}, {{ preserveAllowedWorkers: true }});
assert.equal(store.ALLOWED_WORKERS, 1);
assert.equal(store.MAX_WORKERS, 2);

// 2. Chạy đơn lẻ (BATCH_ACTIVE=false), dropdown='1', kể cả store.ALLOWED_WORKERS=2 -> vẫn hiển thị 1/1 luồng
store.BATCH_ACTIVE = false;
store.ALLOWED_WORKERS = 2;
store.RUNNING_STEMS = new Set(["S99964"]);
store.RUNNING_STEPS = {{ S99964: "abstract" }};
sel.value = "1";
assert.equal(getEffectiveAllowedWorkers(), 1);
syncRunningProgressBar();
assert.ok(box.textContent.includes("(1/1 luồng)"), `Expected 1/1 luồng, got: ${{box.textContent}}`);

// 3. Đổi dropdown sang "auto" -> bám store.ALLOWED_WORKERS (2) -> hiển thị 1/2 luồng
sel.value = "auto";
assert.equal(getEffectiveAllowedWorkers(), 2);
syncRunningProgressBar();
assert.ok(box.textContent.includes("(1/2 luồng)"), `Expected 1/2 luồng, got: ${{box.textContent}}`);

// 4. Đang chạy batch (BATCH_ACTIVE=true) với 1 luồng -> dropdown='2' không làm lệch số luồng thực của batch
store.BATCH_ACTIVE = true;
store.ALLOWED_WORKERS = 1;
sel.value = "2";
assert.equal(getEffectiveAllowedWorkers(), 1);
"""
    proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node BUG-086 check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_111_toggle_unit_preserves_excerpts_memory_versions_and_partial_ui(tmp_path):
    """BUG-111 (2):
    - Tick hoặc bỏ tick 1 câu (hoặc tick xong bỏ tick ngay câu đó) TUYỆT ĐỐI không làm bung trọn câu
      các câu vốn chỉ trích 1 phần (`excerpts`) hoặc các câu người duyệt đã tự cắt bớt tay trong `#txt-extract`,
      kể cả với file cũ / sau rollback vốn không có trường `extract.excerpts` trong `state.json`.
    - `save_draft_version` lưu đầy đủ `extract.excerpts` vào `drafts/vNNN.json` để rollback giữ nguyên;
      `split_unit` và `_persist_screen_edits_before_rerun` đồng bộ đúng `excerpts`.
    - Hỗ trợ đầy đủ chọn trích 1 phần (`override_units`) ↔ chọn trọn cả câu (`full_units`),
      giữ nhớ phần trích 1 phần khi bỏ tick rồi tick lại (`EXCERPT_MEMORY`), tô vàng đúng vùng chọn
      & làm mờ phần bỏ trên cột trái (`describeUnitDisplay`), và chống race `assembleSeq`.
    """
    import shutil
    import subprocess
    from docx import Document

    from tomtat.config import load_config
    from tomtat.services.file_service import FileService
    from tomtat.services.rerun_service import _persist_screen_edits_before_rerun
    from tomtat.state import FileWorkspace
    from tomtat.units import annotated_source_text, assemble_extract, compute_budget
    from tomtat.web.app import create_app

    inp = tmp_path / "input"
    out = tmp_path / "output"
    wrk = tmp_path / "work"
    inp.mkdir()
    out.mkdir()
    wrk.mkdir()

    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Sau vài lần ngã sấp mặt vì vỡ trận nhưng tớ đây xin góp ý vài điều lập nghiệp như sau : 1.",
            "words": 23,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Ngu thì còn lâu mới chết.",
            "words": 6,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Còn Trẻ không nên sống Gấp, Sức yếu nên sống bầy đàn 4.",
            "words": 13,
        },
        {
            "id": 4,
            "para": 1,
            "text": "Kinh doanh cần kiên trì, không được từ bỏ mà chỉ thay đổi phương pháp.",
            "words": 15,
        },
        {
            "id": 5,
            "para": 1,
            "text": "Vì thế nên phải có sự khác biệt và sáng tạo để phù hợp điều kiện của mình trong việc duy trì thị phần.",
            "words": 24,
        },
        {
            "id": 6,
            "para": 1,
            "text": "Đầu tư liên tục vào bản thân, bỏ qua các thói xấu vụn vặt, và nâng cao công nghệ nhân sự.",
            "words": 21,
        },
    ]
    total_w = sum(u["words"] for u in units)

    docx_path = inp / "S88719.docx"
    doc = Document()
    tbl = doc.add_table(rows=4, cols=1)
    tbl.rows[0].cells[0].text = ""
    tbl.rows[1].cells[0].text = " ".join(u["text"] for u in units)
    tbl.rows[2].cells[0].text = ""
    tbl.rows[3].cells[0].text = ""
    doc.save(str(docx_path))

    cfg = load_config()
    cfg["paths"] = {"input": str(inp), "output": str(out), "work": str(wrk)}

    ws = FileWorkspace(wrk, docx_path)
    units_data = {
        "file": "S88719.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }
    ws.save_units(units_data)

    init_sel = {1: [1, 3, 4, 5]}
    init_exc = {
        1: {
            1: ["tớ đây xin góp ý vài điều lập nghiệp như sau : 1."],
            3: ["4."],
            5: ["phải có sự khác biệt và sáng tạo để phù hợp điều kiện của mình trong việc duy trì thị phần."],
        }
    }
    init_text, init_words = assemble_extract(units_data, init_sel, excerpts=init_exc)
    init_w = init_words[1]
    assert init_w < sum(units[i - 1]["words"] for i in init_sel[1])

    st = ws.default_state()
    st["label"]["value"] = "sinh hoạt hằng ngày"
    st["extract"] = {
        "selections": {"1": [1, 3, 4, 5]},
        "excerpts": {
            "1": {
                "1": init_exc[1][1],
                "3": init_exc[1][3],
                "5": init_exc[1][5],
            }
        },
        "text": init_text,
        "words": init_w,
        "compress": round(init_w / total_w, 4),
        "per_doc_words": {"1": init_w},
        "custom_edited": False,
    }
    st["abstract"]["text"] = "Tác giả góp ý cần kiên trì, thay đổi phương pháp, tạo khác biệt và sáng tạo để duy trì thị phần."
    ws.save_state(st)

    # 1. Lưu version v001 phải giữ nguyên extract.excerpts trong drafts/v001.json và rollback giữ nguyên
    v1 = ws.save_draft_version(st, source="ai:pipeline")
    snap_v1 = ws.get_draft_version(v1)
    assert snap_v1 and snap_v1["extract"].get("excerpts") == st["extract"]["excerpts"]

    app = create_app(cfg)
    tc = app.test_client()

    # 2. Giả lập file cũ / sau rollback bị thiếu trường `extract.excerpts` trong state.json (như S88719 v006)
    st_legacy = ws.load_state()
    st_legacy["extract"].pop("excerpts", None)
    ws.save_state(st_legacy)

    # 2a. Tick thêm câu [2] (6 từ) -> số từ tăng ĐÚNG +6 từ (không bung 3 câu đang trích 1 phần!)
    r_tick = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 2, 3, 4, 5]},
            "current_extract": init_text,
            "excerpts": {},
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert r_tick["checks"]["metrics"]["extract_words"] == init_w + 6
    assert "Sau vài lần ngã sấp mặt" not in r_tick["extract"]
    assert "Còn Trẻ không nên sống Gấp" not in r_tick["extract"]
    assert "Vì thế nên" not in r_tick["extract"]
    assert sorted(r_tick["excerpts"]["1"].keys()) == ["1", "3", "5"]

    # 2b. Ngay sau đó bỏ tick câu [2] -> quay về Y HỆT số từ và nội dung ban đầu!
    r_untick = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 3, 4, 5]},
            "current_extract": r_tick["extract"],
            "excerpts": r_tick["excerpts"],
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert r_untick["extract"] == init_text
    assert r_untick["checks"]["metrics"]["extract_words"] == init_w
    assert not any(i["code"] == "not_verbatim" for i in r_untick["checks"]["issues"])

    # 3. Người dùng tự cắt bớt tay câu [4] trong #txt-extract rồi bấm tick thêm câu [2] -> giữ nguyên phần tự cắt tay!
    manual_cut_extract = init_text.replace(
        "Kinh doanh cần kiên trì, không được từ bỏ mà chỉ thay đổi phương pháp.",
        "Kinh doanh cần kiên trì",
    )
    r_manual = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 2, 3, 4, 5]},
            "current_extract": manual_cut_extract,
            "excerpts": r_untick["excerpts"],
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert "Kinh doanh cần kiên trì" in r_manual["extract"]
    assert "không được từ bỏ" not in r_manual["extract"]
    assert r_manual["excerpts"]["1"]["4"] == ["Kinh doanh cần kiên trì"]

    # 4. Bấm nút "Cả câu" (`full_units`) cho riêng câu [5] -> CHỈ câu [5] bung thêm 3 từ ("Vì thế nên"), câu [1] & [3] giữ nguyên
    r_full5 = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 3, 4, 5]},
            "current_extract": init_text,
            "excerpts": r_untick["excerpts"],
            "full_units": [{"doc": 1, "id": 5}],
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert r_full5["checks"]["metrics"]["extract_words"] == init_w + 3
    assert "Vì thế nên phải có sự khác biệt" in r_full5["extract"]
    assert "Sau vài lần ngã sấp mặt" not in r_full5["extract"]
    assert "5" not in r_full5["excerpts"].get("1", {})

    # 5. Mở hộp thoại "Chọn 1 phần" (`override_units`) chọn 2 đoạn rời nhau trong câu [6] -> áp dụng chính xác 2 đoạn đó
    r_ov6 = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 3, 4, 5, 6]},
            "current_extract": init_text,
            "excerpts": {
                "1": {
                    **r_untick["excerpts"]["1"],
                    "6": ["Đầu tư liên tục vào bản thân", "và nâng cao công nghệ nhân sự."],
                }
            },
            "override_units": [{"doc": 1, "id": 6}],
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert "Đầu tư liên tục vào bản thân và nâng cao công nghệ nhân sự." in r_ov6["extract"]
    assert "bỏ qua các thói xấu vụn vặt" not in r_ov6["extract"]
    assert r_ov6["excerpts"]["1"]["6"] == ["Đầu tư liên tục vào bản thân", "và nâng cao công nghệ nhân sự."]

    # 6. Bỏ tick câu trích 1 phần [5], rồi tick lại kèm trí nhớ `excerpts` -> khôi phục đúng 21w (không bung 24w)
    r_drop5 = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 3, 4]},
            "current_extract": init_text,
            "excerpts": {"1": {"1": init_exc[1][1], "3": init_exc[1][3]}},
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert "khác biệt và sáng tạo" not in r_drop5["extract"]
    r_retick5 = tc.post(
        "/api/file/S88719/assemble",
        json={
            "selections": {"1": [1, 3, 4, 5]},
            "current_extract": r_drop5["extract"],
            "excerpts": {"1": {"1": init_exc[1][1], "3": init_exc[1][3], "5": init_exc[1][5]}},
            "style": "sinh hoạt hằng ngày",
            "abstract": st["abstract"]["text"],
        },
    ).get_json()
    assert r_retick5["extract"] == init_text
    assert r_retick5["checks"]["metrics"]["extract_words"] == init_w

    # 7. _persist_screen_edits_before_rerun đồng bộ excerpts để annotated_source_text bọc đúng 【...】
    svc = FileService(cfg)
    _persist_screen_edits_before_rerun(
        svc,
        cfg,
        docx_path,
        {
            "style": "sinh hoạt hằng ngày",
            "extract": init_text,
            "selections": {"1": [1, 3, 4, 5]},
            "excerpts": r_untick["excerpts"],
        },
        step="from_abstract",
        restart=False,
    )
    st_after_persist = ws.load_state()
    assert st_after_persist["extract"].get("excerpts") == r_untick["excerpts"]
    merged = annotated_source_text(
        units_data,
        st_after_persist["extract"]["selections"],
        extract_text=st_after_persist["extract"]["text"],
        excerpts=st_after_persist["extract"].get("excerpts"),
    )
    assert "Vì thế nên 【phải có sự khác biệt" in merged

    # 8. Frontend Node ES module: tô vàng đúng vùng chọn, trí nhớ bỏ/tick lại, nút Cả câu, snap ranh giới từ & chống race assembleSeq
    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elements = new Map();
function makeEl(id, extra = {{}}) {{
  const cls = new Set();
  const listeners = {{}};
  const el = {{
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    dataset: {{}},
    style: {{}},
    scrollTop: 0,
    classList: {{
      add: (...cs) => cs.forEach((c) => cls.add(c)),
      remove: (...cs) => cs.forEach((c) => cls.delete(c)),
      toggle: (c, f) => (f ? cls.add(c) : cls.delete(c)),
      contains: (c) => cls.has(c),
    }},
    addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
    querySelector: () => null,
    querySelectorAll: () => [],
    appendChild: () => {{}},
    ...extra,
  }};
  if (id) elements.set(id, el);
  return el;
}}

makeEl("sel-style", {{ value: "sinh hoạt hằng ngày" }});
const txtExtract = makeEl("txt-extract", {{ value: "phải có sự khác biệt và sáng tạo." }});
makeEl("txt-abstract", {{ value: "" }});
makeEl("docs-container");
makeEl("m-total");
makeEl("m-ext");
makeEl("ext-word-inline");
makeEl("m-compress");
makeEl("m-abs");
makeEl("abs-word-inline");
makeEl("m-abs-target");
makeEl("abs-target-inline");
makeEl("m-ratio-label");
makeEl("m-ratio");
makeEl("m-edit-cov");
makeEl("verbatim-bar");
makeEl("issues-list");
makeEl("toast");

const assembleCalls = [];
const deferredResolvers = [];
globalThis.fetch = (url, opts = {{}}) => {{
  const body = opts.body ? JSON.parse(opts.body) : {{}};
  if (url.includes("/assemble")) {{
    assembleCalls.push(body);
    return new Promise((resolve) => {{
      deferredResolvers.push((payload) =>
        resolve({{
          ok: true,
          status: 200,
          json: async () => payload,
          text: async () => JSON.stringify(payload),
        }})
      );
    }});
  }}
  return Promise.resolve({{
    ok: true,
    status: 200,
    json: async () => ({{ ok: true, state: {{}}, versions: [] }}),
    text: async () => JSON.stringify({{ ok: true, state: {{}}, versions: [] }}),
  }});
}};

globalThis.document = {{
  getElementById: (id) => elements.get(id) || null,
  createElement: () => makeEl(""),
  createDocumentFragment: () => ({{ appendChild: () => {{}} }}),
  querySelectorAll: () => [],
}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ initSelectionsFromState, onToggleUnit }} = await import("{modules_dir}/editor/core.js");
const {{
  describeUnitDisplay,
  mergeTextRanges,
  selectFullUnit,
  snapRangeToWordBoundaries,
}} = await import("{modules_dir}/editor/excerpt.js");

const unit17 = {{
  id: 17,
  para: 1,
  text: "Vì thế nên phải có sự khác biệt và sáng tạo để phù hợp thị phần.",
  words: 16,
}};
store.CURRENT_STEM = "S88719";
store.CURRENT_UNITS = {{ docs: [{{ n: 1, words: 16, units: [unit17] }}], budget: {{ total_words: 16 }} }};
store.CURRENT_STATE = {{
  stem: "S88719",
  extract: {{
    selections: {{ "1": [17] }},
    text: "phải có sự khác biệt và sáng tạo để phù hợp thị phần.",
  }},
  checks: {{
    matched_units: [{{ doc: 1, id: 17 }}],
    matched_excerpts: {{ "1": {{ "17": ["phải có sự khác biệt và sáng tạo để phù hợp thị phần."] }} }},
  }},
}};

// 8a. Khởi tạo từ file cũ thiếu extract.excerpts -> tự lấy từ checks.matched_excerpts & tô sáng đúng vùng chọn
initSelectionsFromState();
const desc = describeUnitDisplay(1, unit17, true);
assert.equal(desc.isPartial, true);
assert.equal(desc.keptWords, 13);
assert.ok(desc.idHtml.includes("13/16w · 1 phần"), `Unexpected idHtml: ${{desc.idHtml}}`);
assert.ok(
  desc.textHtml.includes('<span class="unit-excerpt-omitted">Vì thế nên </span><mark class="unit-excerpt-kept">phải có sự khác biệt và sáng tạo để phù hợp thị phần.</mark>'),
  `Unexpected textHtml: ${{desc.textHtml}}`
);

// 8b. snapRangeToWordBoundaries tự bám ranh giới từ khi kéo chuột cắt giữa từ
const snapped = snapRangeToWordBoundaries("Vì thế nên phải có sự khác biệt", 13, 25);
assert.equal("Vì thế nên phải có sự khác biệt".slice(snapped.start, snapped.end), "phải có sự khác");
const snapped2 = snapRangeToWordBoundaries("Vì thế nên phải có sự khác biệt", 13, 28);
assert.equal("Vì thế nên phải có sự khác biệt".slice(snapped2.start, snapped2.end), "phải có sự khác biệt");
const mergedRanges = mergeTextRanges("Một hai ba bốn năm", [{{ start: 0, end: 3 }}, {{ start: 4, end: 7 }}, {{ start: 11, end: 18 }}]);
assert.equal(mergedRanges.length, 2);
assert.equal("Một hai ba bốn năm".slice(mergedRanges[0].start, mergedRanges[0].end), "Một hai");
assert.equal("Một hai ba bốn năm".slice(mergedRanges[1].start, mergedRanges[1].end), "bốn năm");

// 8c. Bỏ tick rồi tick lại ngay (race order: response #1 về SAU response #2) -> khôi phục excerpt nhớ & chống ghi đè ngược
const pDrop = onToggleUnit(1, 17, false);
assert.ok(store.EXCERPT_MEMORY[1][17], "Phải ghi nhớ excerpt khi bỏ tick");
const pRetick = onToggleUnit(1, 17, true);
assert.equal(assembleCalls.length, 2);
assert.deepEqual(assembleCalls[1].excerpts, {{ "1": {{ "17": ["phải có sự khác biệt và sáng tạo để phù hợp thị phần."] }} }});

// Trả response #2 trước, rồi mới trả response #1 trễ -> response #1 PHẢI bị bỏ qua (không xóa rỗng txtExtract)
deferredResolvers[1]({{
  extract: "phải có sự khác biệt và sáng tạo để phù hợp thị phần.",
  excerpts: {{ "1": {{ "17": ["phải có sự khác biệt và sáng tạo để phù hợp thị phần."] }} }},
  checks: {{ metrics: {{ extract_words: 13 }}, issues: [] }},
}});
await pRetick;
deferredResolvers[0]({{
  extract: "",
  excerpts: {{}},
  checks: {{ metrics: {{ extract_words: 0 }}, issues: [] }},
}});
await pDrop;
assert.equal(txtExtract.value, "phải có sự khác biệt và sáng tạo để phù hợp thị phần.");

// 8d. Bấm nút "Cả câu" -> xóa cả EXCERPTS lẫn EXCERPT_MEMORY và gửi full_units
const pFull = selectFullUnit(1, 17);
assert.deepEqual(assembleCalls[2].full_units, [{{ doc: 1, id: 17 }}]);
assert.equal(Boolean(store.EXCERPT_MEMORY[1] && store.EXCERPT_MEMORY[1][17]), false);
deferredResolvers[2]({{
  extract: unit17.text,
  excerpts: {{}},
  checks: {{ metrics: {{ extract_words: 16 }}, issues: [] }},
}});
await pFull;
assert.equal(txtExtract.value, unit17.text);
"""
    proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node BUG-111 check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_127_process_file_cli_and_api_auto_rerun_from_abstract_for_stale_drafts(
    tmp_path, monkeypatch
):
    """BUG-127 (1): Tầng lõi `process_file`, CLI `tomtat process` (không `--force`) và API `/api/process-batch`
    tự nhận diện file `da_co_nhap` đang có `stale_steps` chứa `'abstract'` (do đổi phong cách chức năng
    hoặc sửa Bản trích chọn) để chạy lại mới hoàn toàn từ `Biên soạn → tự chấm G-Eval`:
    - Không gọi `label`/`extract`/`label_extract`, không truyền bản biên soạn cũ làm nháp tham chiếu.
    - Giữ nguyên tuyệt đối nhãn mới & Bản trích chọn hiện có (kể cả khi Bản trích chọn sửa tay có lỗi cơ học).
    - Tự sao lưu `auto:before_ai` và lưu mốc mới `ai:from_abstract`, xóa sạch `stale_steps`.
    - Vẫn bỏ qua file `da_co_nhap` sạch, file đã bấm `Giữ nguyên` (`dismiss_stale=True`), và file Đã duyệt/Đã xuất.
    - Khi `step_abstract` lỗi tạm thời (`LLMError`), bảo toàn bản biên soạn cũ + cờ `stale_steps` để lượt retry sau chạy lại đúng từ Biên soạn.
    - `collect_rows()` / `GET /api/files` trả thêm `stale_steps` và `stale_reason`."""
    import argparse
    import shutil

    from tomtat.cli import cmd_process
    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import STATUS_APPROVED, STATUS_DRAFT, STATUS_EXPORTED, FileWorkspace
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    f_style = inp_dir / "M12701.docx"
    f_clean = inp_dir / "M12702.docx"
    f_approved = inp_dir / "M12703.docx"
    f_ext_err = inp_dir / "M12704.docx"
    for dst in (f_style, f_clean, f_approved, f_ext_err):
        shutil.copy(fixture, dst)

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = False
    cfg["batch_auto_retries"] = 1
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    base_client = MockClient(cfg)
    for dst in (f_style, f_clean, f_approved, f_ext_err):
        res0 = process_file(dst, cfg, base_client, force=True, restart=True)
        assert res0["state"]["status"] == STATUS_DRAFT

    # Đánh dấu f_approved là đã duyệt + gắn stale -> PHẢI bị bỏ qua hoàn toàn
    ws_app = FileWorkspace(work_dir, f_approved)
    st_app = ws_app.load_state()
    st_app["status"] = STATUS_EXPORTED
    st_app["stale_steps"] = ["abstract", "judge"]
    st_app["stale_reason"] = "Nhãn phong cách đã thay đổi từ 'báo chí - công luận' sang 'khoa học'"
    ws_app.save_state(st_app)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # Sửa phong cách f_style qua /save (auto_save=True)
    ws_style = FileWorkspace(work_dir, f_style)
    st_s0 = ws_style.load_state()
    orig_style = st_s0["label"]["value"]
    new_style = "chính luận" if orig_style != "chính luận" else "khoa học"
    orig_ext = st_s0["extract"]["text"]
    sentinel_old_abs = "BAN_BIEN_SOAN_PHONG_CACH_CU_KHONG_DUOC_TAI_SU_DUNG " + st_s0["abstract"]["text"]
    st_s0["abstract"]["text"] = sentinel_old_abs
    ws_style.save_state(st_s0)

    r_save = tc.post(
        "/api/file/M12701/save",
        json={
            "style": new_style,
            "extract": orig_ext,
            "abstract": sentinel_old_abs,
            "auto_save": True,
        },
    )
    assert r_save.status_code == 200
    assert r_save.get_json()["state"]["stale_steps"] == ["abstract", "judge"]

    # /api/files phải trả stale_steps & stale_reason cho M12701
    rows = tc.get("/api/files").get_json()["files"]
    row_map = {r["file"]: r for r in rows}
    assert row_map["M12701.docx"]["stale_steps"] == ["abstract", "judge"]
    assert "Nhãn phong cách đã thay đổi" in row_map["M12701.docx"]["stale_reason"]
    assert row_map["M12702.docx"]["stale_steps"] == []

    # Theo dõi bước gọi AI + prompt (lần đầu abstract cố tình fail để kiểm tra ghi đè an toàn & giữ stale)
    recorded: list[tuple[str, str, str]] = []
    fail_once = {"done": False}

    class SpyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_k = Path(log_dir).parent.name if log_dir is not None else ""
            recorded.append((stem_k, step, prompt))
            if stem_k == "M12701" and step == "abstract" and not fail_once["done"]:
                fail_once["done"] = True
                raise LLMError("503 Service Unavailable")
            return super().generate_json(
                step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context
            )

    spy = SpyClient(cfg)

    # 1. File sạch & file đã duyệt/đã xuất phải bị bỏ qua khi force=False
    assert process_file(f_clean, cfg, spy, force=False)["skipped"] is True
    assert process_file(f_approved, cfg, spy, force=False)["skipped"] is True
    st_app["status"] = STATUS_APPROVED
    ws_app.save_state(st_app)
    assert process_file(f_approved, cfg, spy, force=False)["skipped"] is True
    assert recorded == []

    # 2. Lần đầu chạy M12701 (force=False) gặp lỗi 503 ở abstract -> giữ nguyên abstract cũ + stale_steps
    res_err = process_file(f_style, cfg, spy, force=False)
    assert res_err.get("error")
    st_after_err = ws_style.load_state()
    assert st_after_err["abstract"]["text"] == sentinel_old_abs
    assert "abstract" in st_after_err["stale_steps"]
    assert [step for stem_k, step, _ in recorded if stem_k == "M12701"] == ["abstract"]

    # 3. Chạy lại M12701 qua force=False (hoặc retry) -> chỉ chạy abstract (mới hoàn toàn) + judge
    recorded.clear()
    res_ok = process_file(f_style, cfg, spy, force=False)
    assert res_ok["skipped"] is False
    assert res_ok.get("auto_from_abstract") is True
    steps_12701 = [step for stem_k, step, _ in recorded if stem_k == "M12701"]
    assert "label" not in steps_12701
    assert "extract" not in steps_12701
    assert "label_extract" not in steps_12701
    assert steps_12701[0] == "abstract"
    assert "judge" in steps_12701
    # Tuyệt đối không đưa bản biên soạn phong cách cũ vào prompt abstract mới
    first_abs_prompt = next(p for stem_k, step, p in recorded if stem_k == "M12701" and step == "abstract")
    assert "BAN_BIEN_SOAN_PHONG_CACH_CU_KHONG_DUOC_TAI_SU_DUNG" not in first_abs_prompt
    st_s1 = ws_style.load_state()
    assert st_s1["label"]["value"] == new_style
    assert st_s1["label"]["manual_edited"] is True
    assert st_s1["extract"]["text"] == orig_ext
    assert st_s1["stale_steps"] == []
    assert st_s1["stale_reason"] is None
    vers = ws_style.list_draft_versions()
    assert vers[0]["source"] == "ai:from_abstract"
    assert any(v["source"] == "auto:before_ai" for v in vers)

    # 4. Đổi phong cách rồi bấm "Giữ nguyên (không sửa)" (dismiss_stale=True) -> bỏ qua khi force=False
    third_style = "hành chính - công vụ"
    tc.post(
        "/api/file/M12701/save",
        json={"style": third_style, "extract": orig_ext, "abstract": st_s1["abstract"]["text"], "auto_save": True},
    )
    tc.post(
        "/api/file/M12701/save",
        json={
            "style": third_style,
            "extract": orig_ext,
            "abstract": st_s1["abstract"]["text"],
            "auto_save": True,
            "dismiss_stale": True,
        },
    )
    recorded.clear()
    assert process_file(f_style, cfg, spy, force=False)["skipped"] is True
    assert recorded == []

    # 5. File sửa tay Bản trích chọn có lỗi cơ học -> giữ nguyên tuyệt đối extract, KHÔNG gọi step_extract!
    ws_ee = FileWorkspace(work_dir, f_ext_err)
    st_ee0 = ws_ee.load_state()
    broken_custom_ext = "Đoạn trích chọn tự sửa không nguyên văn để tạo lỗi cơ học."
    tc.post(
        "/api/file/M12704/save",
        json={
            "style": st_ee0["label"]["value"],
            "extract": broken_custom_ext,
            "abstract": st_ee0["abstract"]["text"],
            "custom_edited": True,
            "auto_save": True,
        },
    )
    assert "abstract" in ws_ee.load_state()["stale_steps"]
    recorded.clear()
    res_ee = process_file(f_ext_err, cfg, spy, force=True, restart=False)
    assert res_ee.get("auto_from_abstract") is True
    steps_ee = [step for stem_k, step, _ in recorded if stem_k == "M12704"]
    assert "label" not in steps_ee and "extract" not in steps_ee and "label_extract" not in steps_ee
    assert "abstract" in steps_ee
    assert ws_ee.load_state()["extract"]["text"] == broken_custom_ext
    assert ws_ee.load_state()["stale_steps"] == []

    # 6. CLI `cmd_process(..., force=False)` & API `/api/process-batch` (`force=False`) cùng tự chạy file stale draft
    st_c0 = FileWorkspace(work_dir, f_clean).load_state()
    alt_clean_style = "sinh hoạt hằng ngày" if st_c0["label"]["value"] != "sinh hoạt hằng ngày" else "khoa học"
    tc.post(
        "/api/file/M12702/save",
        json={
            "style": alt_clean_style,
            "extract": st_c0["extract"]["text"],
            "abstract": st_c0["abstract"]["text"],
            "auto_save": True,
        },
    )
    recorded.clear()
    monkeypatch.setattr("tomtat.cli._build_client", lambda c, mock=False: spy)
    rc = cmd_process(
        argparse.Namespace(
            target=str(inp_dir),
            workers=1,
            force=False,
            only=None,
            mock=True,
            ignore_mismatch=False,
            allow_suspicious=False,
        ),
        cfg,
    )
    assert rc == 0
    assert [step for stem_k, step, _ in recorded if stem_k == "M12702"][0] == "abstract"
    assert all(step not in ("label", "extract", "label_extract") for stem_k, step, _ in recorded if stem_k == "M12702")
    assert all(stem_k != "M12703" for stem_k, _, _ in recorded)  # Đã duyệt không chạy
    assert FileWorkspace(work_dir, f_clean).load_state()["stale_steps"] == []

    # /api/process-batch với force=False
    st_c1 = FileWorkspace(work_dir, f_clean).load_state()
    alt_clean_style2 = "chính luận" if st_c1["label"]["value"] != "chính luận" else "báo chí - công luận"
    tc.post(
        "/api/file/M12702/save",
        json={
            "style": alt_clean_style2,
            "extract": st_c1["extract"]["text"],
            "abstract": st_c1["abstract"]["text"],
            "auto_save": True,
        },
    )
    recorded.clear()
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy)
    r_pb = tc.post(
        "/api/process-batch",
        json={"stems": ["M12701", "M12702", "M12703"], "force": False, "mock": True},
    )
    assert r_pb.status_code == 200
    d_pb = r_pb.get_json()
    assert d_pb["ran"] == ["M12702.docx"]
    assert "M12701.docx" in d_pb["skipped"]
    assert "M12703.docx" in d_pb["skipped"]
    assert all(step not in ("label", "extract", "label_extract") for stem_k, step, _ in recorded if stem_k == "M12702")


def test_bug_127_batch_manager_prioritizes_stale_abstract_merges_mid_batch_and_never_overwrites_extract(
    tmp_path, monkeypatch
):
    """BUG-127 (2): `BatchManager.start` ưu tiên file `Cần biên soạn lại` lên đầu hàng đợi (cả khi khởi động
    mới lẫn khi nạp thêm giữa batch đang chạy), cho phép nạp lại file vừa hoàn tất trong cùng batch nếu người
    dùng vừa sửa phong cách/trích chọn (nhưng KHÔNG nạp lại file sạch đã xong), và không tự retry đè `extract`
    khi `extract` do người dùng sửa tay đang có lỗi cơ học."""
    import shutil
    import threading
    import time

    from tomtat.config import load_config
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.services.batch_service import BatchManager
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    stems = ["M127N1", "M127S1", "M127N2", "M127S2", "M127N3", "M127ERR"]
    for s in stems:
        shutil.copy(fixture, inp_dir / f"{s}.docx")

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = False
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.0
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    svc = FileService(cfg)
    base_cli = MockClient(cfg)
    for s in ("M127S1", "M127S2", "M127ERR"):
        res_init = process_file(inp_dir / f"{s}.docx", cfg, base_cli, force=True, restart=True)
        assert res_init["state"]["abstract"]["text"], f"Setup failed for {s}"
        st0 = FileWorkspace(work_dir, inp_dir / f"{s}.docx").load_state()
        if s == "M127ERR":
            svc.save_draft(
                s,
                style=st0["label"]["value"],
                extract="Trích chọn sửa tay lỗi cơ học không nguyên văn.",
                abstract=st0["abstract"]["text"],
                custom_edited=True,
                create_version=False,
            )
        else:
            alt = "chính luận" if st0["label"]["value"] != "chính luận" else "khoa học"
            svc.save_draft(
                s,
                style=alt,
                extract=st0["extract"]["text"],
                abstract=st0["abstract"]["text"],
                create_version=False,
            )

    order_seen: list[str] = []
    steps_by_stem: dict[str, list[str]] = {}
    n1_entered = threading.Event()
    release_n1 = threading.Event()

    class OrderedSpyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_k = Path(log_dir).parent.name if log_dir is not None else ""
            if not order_seen or order_seen[-1] != stem_k:
                order_seen.append(stem_k)
            steps_by_stem.setdefault(stem_k, []).append(step)
            if stem_k == "M127N1" and step == "label":
                n1_entered.set()
                release_n1.wait(timeout=5.0)
            return super().generate_json(
                step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context
            )

    mgr = BatchManager(cfg, client_factory=lambda c, force_mock=False: OrderedSpyClient(c))

    # 1. Khởi động với thứ tự trộn [M127N1, M127S1, M127N2, M127S2] -> PHẢI ưu tiên [M127S1, M127S2] trước rồi mới [M127N1, M127N2]
    r_start = mgr.start(["M127N1", "M127S1", "M127N2", "M127S2"], concurrency=1, use_mock=True)
    assert r_start["ok"] is True
    assert r_start["priority_stems"] == ["M127S1", "M127S2"]

    assert n1_entered.wait(timeout=5.0), "M127N1 phải bắt đầu sau khi M127S1 và M127S2 chạy xong"
    assert order_seen[:3] == ["M127S1", "M127S2", "M127N1"]
    assert steps_by_stem["M127S1"] == ["abstract"]
    assert steps_by_stem["M127S2"] == ["abstract"]

    # 2. Giữa lúc M127N1 đang chạy, sửa lại phong cách cho M127S1 (đã completed ngay trong batch này!),
    #    giữ M127S2 sạch, và nạp thêm [M127S1, M127S2, M127N3] -> M127S1 đẩy lên ĐẦU trước M127N2, M127S2 bị bỏ qua, M127N3 nối cuối!
    st_s1_done = FileWorkspace(work_dir, inp_dir / "M127S1.docx").load_state()
    alt2 = "sinh hoạt hằng ngày" if st_s1_done["label"]["value"] != "sinh hoạt hằng ngày" else "hành chính - công vụ"
    svc.save_draft(
        "M127S1",
        style=alt2,
        extract=st_s1_done["extract"]["text"],
        abstract=st_s1_done["abstract"]["text"],
        create_version=False,
    )
    r_merge = mgr.start(["M127S1", "M127S2", "M127N3"], concurrency=1, use_mock=True, priority_stems=["M127S1"])
    assert r_merge["ok"] is True
    assert r_merge["merged_into_active_batch"] is True
    assert r_merge["enqueued"] == ["M127S1", "M127N3"]
    assert r_merge["priority_enqueued"] == ["M127S1"]
    bst_mid = mgr.status()
    assert bst_mid["batch_pending_stems"] == ["M127S1", "M127N2", "M127N3"]
    assert "M127S1" not in bst_mid["completed"]
    assert "M127S2" in bst_mid["completed"]
    release_n1.set()

    deadline = time.time() + 10.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.02)
    bst_end = mgr.status()
    assert bst_end["active"] is False
    assert bst_end["done_count"] == bst_end["total"] == 5
    assert bst_end["err_count"] == 0
    assert order_seen == ["M127S1", "M127S2", "M127N1", "M127S1", "M127N2", "M127N3"]
    assert steps_by_stem["M127S1"] == ["abstract", "abstract"]
    assert steps_by_stem["M127S2"] == ["abstract"]

    # 3. File sửa tay extract có lỗi cơ học: batch chạy đúng 1 lượt abstract, KHÔNG auto-retry đè extract
    steps_by_stem.clear()
    r_err_ext = mgr.start(["M127ERR"], concurrency=1, use_mock=True)
    assert r_err_ext["ok"] is True
    deadline = time.time() + 10.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.02)
    assert mgr.status()["retry_round"] == 0
    assert "extract" not in steps_by_stem.get("M127ERR", [])
    assert "label" not in steps_by_stem.get("M127ERR", [])
    assert set(steps_by_stem.get("M127ERR", [])) == {"abstract"}
    assert (
        FileWorkspace(work_dir, inp_dir / "M127ERR.docx").load_state()["extract"]["text"]
        == "Trích chọn sửa tay lỗi cơ học không nguyên văn."
    )


def test_bug_127_frontend_sidebar_badge_filter_counter_mid_batch_and_autosave_flush_contract():
    """BUG-127 (3): Hợp đồng giao diện Web & Node ESM:
    - Cột trái hiển thị nhãn `↻ Cần biên soạn lại`, bộ đếm `#cnt-stale-wrap`, bộ lọc `__stale_abstract__`.
    - `autoSaveSilent` cập nhật ngay badge/bộ đếm ở cột trái khi đổi phong cách và gỡ khi bấm `Giữ nguyên`.
    - Nút `#btn-run-pending` vẫn bấm được khi `BATCH_ACTIVE=true` (hiện `▶ Chạy AI (+N)`), chỉ khóa khi `BATCH_STOPPED=true`.
    - `runPendingFiles()` flush lưu ngầm trước, ưu tiên file cần biên soạn lại trước file chưa xử lý,
      bỏ qua file Đã duyệt kể cả khi có `stale_steps`, và gửi kèm `priority_stems`."""
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    tpl = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    css = (static_dir / "styles" / "editor.css").read_text(encoding="utf-8")

    assert 'id="cnt-stale-wrap"' in tpl
    assert 'id="cnt-stale"' in tpl
    assert 'value="__stale_abstract__"' in tpl
    assert ".badge-stale-abstract" in css

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

function makeClassList() {{
  const s = new Set();
  return {{
    add: (...xs) => xs.forEach((x) => s.add(x)),
    remove: (...xs) => xs.forEach((x) => s.delete(x)),
    toggle: (x, force) => (force === undefined ? (s.has(x) ? s.delete(x) : s.add(x)) : (force ? s.add(x) : s.delete(x))),
    contains: (x) => s.has(x),
  }};
}}

function makeEl(id = "") {{
  const el = {{
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    checked: false,
    scrollTop: 0,
    scrollLeft: 0,
    dataset: {{}},
    style: {{}},
    children: [],
    classList: makeClassList(),
    appendChild(child) {{
      this.children.push(child);
      return child;
    }},
    addEventListener() {{}},
    querySelector() {{ return makeEl(); }},
    querySelectorAll() {{ return []; }},
    removeAttribute(k) {{ if (k === "title") this.title = ""; }},
  }};
  return el;
}}

const els = new Map();
for (const id of [
  "file-list", "done-list", "filter-status", "cnt-total", "cnt-draft", "cnt-unprocessed",
  "cnt-stale", "cnt-stale-wrap", "cnt-suspicious", "cnt-suspicious-wrap", "cnt-approved",
  "badge-pending", "done-count", "cnt-unprocessed-wrap", "btn-clear-pending", "btn-clear-approved",
  "batch-progress", "btn-stop-batch", "btn-run-pending", "sel-concurrency", "toast", "chk-mock",
  "sel-style", "txt-extract", "txt-abstract", "cur-version-badge", "version-dirty-badge",
  "btn-save", "btn-rollback-prev", "label-conf", "label-reason", "label-per-doc", "model-badge-label",
  "cur-meta", "flags-box", "label-stale-prompt", "abstract-stale-prompt", "suspicious-review-banner",
  "card-extract", "stale-badge-extract", "card-abstract", "stale-badge-abstract",
  "judge-card", "stale-badge-judge"
]) {{
  els.set(id, makeEl(id));
}}
els.get("sel-concurrency").value = "auto";
els.get("cnt-stale-wrap").classList.add("hidden");

globalThis.document = {{
  getElementById: (id) => els.get(id) || null,
  createElement: (tag) => makeEl(tag),
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{ confirm: () => true }};

const fetchCalls = [];
let serverFiles = [
  {{ file: "F1.docx", status: "chua_xu_ly", status_vi: "chưa xử lý", label: "", stale_steps: [], stale_reason: "", n_errors: 0, n_warnings: 0 }},
  {{ file: "F2.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "khoa học", stale_steps: ["abstract", "judge"], stale_reason: "Nhãn phong cách đã thay đổi từ 'báo chí - công luận' sang 'khoa học'", n_errors: 0, n_warnings: 0 }},
  {{ file: "F3.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "chính luận", stale_steps: [], stale_reason: "", n_errors: 0, n_warnings: 0 }},
  {{ file: "F4.docx", status: "da_xuat", status_vi: "đã xuất", label: "khoa học", stale_steps: ["abstract"], stale_reason: "Nhãn phong cách đã thay đổi", n_errors: 0, n_warnings: 0 }},
  {{ file: "F5.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "sinh hoạt", stale_steps: ["abstract"], stale_reason: "Bản trích chọn vừa được chỉnh sửa", suspicious_decision: "invalid", n_errors: 0, n_warnings: 0 }},
];
let serverBatchActive = false;
let serverBatchPending = [];

globalThis.fetch = async (url, opts = {{}}) => {{
  const body = opts.body ? JSON.parse(opts.body) : null;
  fetchCalls.push({{ url, method: opts.method || "GET", body }});
  if (url === "/api/file/F3/save") {{
    const isDismiss = Boolean(body && body.dismiss_stale);
    const nextStale = isDismiss ? [] : ["abstract", "judge"];
    const nextReason = isDismiss ? null : "Nhãn phong cách đã thay đổi từ 'chính luận' sang 'khoa học'";
    serverFiles[2] = {{
      ...serverFiles[2],
      label: body.style,
      stale_steps: nextStale,
      stale_reason: nextReason || "",
    }};
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        ok: true,
        state: {{
          stem: "F3",
          status: "da_co_nhap",
          status_vi: "đã có nháp",
          updated_at: "2026-12-04T05:00:00",
          label: {{ value: body.style, manual_edited: true, confidence: "thu_cong", reason: "Sửa tay" }},
          extract: {{ text: body.extract, words: 5 }},
          abstract: {{ text: body.abstract, words: 3 }},
          checks: {{ n_errors: 0, n_warnings: 0 }},
          flags: [],
          stale_steps: nextStale,
          stale_reason: nextReason,
        }},
      }}),
    }};
  }}
  if (url === "/api/files") {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        files: serverFiles.map((r) => ({{ ...r }})),
        llm_provider: "gemini",
        has_api_key: true,
        running_stems: serverBatchActive ? ["F1"] : [],
        batch_active: serverBatchActive,
        batch_pending_stems: [...serverBatchPending],
      }}),
    }};
  }}
  if (url === "/api/batch/start") {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        ok: true,
        merged_into_active_batch: serverBatchActive,
        enqueued: body.stems,
        message: "OK",
      }}),
    }};
  }}
  if (url === "/api/batch/status") {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ active: false, all_running: [], queued_rerun_stems: [] }}),
    }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{
  isRowStaleAbstract,
  pendingFiles,
  renderFileList,
  syncRunningProgressBar,
}} = await import("{modules_dir}/sidebar.js");
const {{ autoSaveSilent, dismissStalePrompt }} = await import("{modules_dir}/editor.js");
const {{ runPendingFiles, stopBatchTracking }} = await import("{modules_dir}/batch.js");

store.SORT_ORDER = "asc";
store.FILES = serverFiles.map((r) => ({{ ...r }}));

// 1. isRowStaleAbstract: chỉ true cho file chưa duyệt & không bị đánh dấu hủy
assert.equal(isRowStaleAbstract(store.FILES[0]), false);
assert.equal(isRowStaleAbstract(store.FILES[1]), true);
assert.equal(isRowStaleAbstract(store.FILES[2]), false);
assert.equal(isRowStaleAbstract(store.FILES[3]), false); // da_xuat
assert.equal(isRowStaleAbstract(store.FILES[4]), false); // invalid

// 2. renderFileList: hiện badge '↻ Cần biên soạn lại', bộ đếm & tooltip động
renderFileList();
assert.equal(els.get("cnt-stale").textContent, 1);
assert.equal(els.get("cnt-stale-wrap").classList.contains("hidden"), false);
const f2Item = els.get("file-list").children.find((li) => li.dataset.stem === "F2");
assert.ok(f2Item.innerHTML.includes("badge-stale-abstract"));
assert.ok(f2Item.innerHTML.includes("↻ Cần biên soạn lại"));
assert.ok(els.get("btn-run-pending").title.includes("1 file cần biên soạn lại"));
assert.ok(els.get("btn-run-pending").title.includes("1 file chưa xử lý"));

// 3. Bộ lọc __stale_abstract__
els.get("filter-status").value = "__stale_abstract__";
assert.deepEqual(pendingFiles().map((r) => r.file), ["F2.docx"]);
els.get("filter-status").value = "";

// 4. Khi BATCH_ACTIVE=true, #btn-run-pending VẪN mở khóa và hiện (+N) cho file mới sửa ngoài hàng đợi
store.BATCH_ACTIVE = true;
store.BATCH_STOPPED = false;
store.BATCH_PROGRESS_TEXT = "⏳ Đang chạy...";
store.RUNNING_STEMS = new Set(["F1"]);
store.BATCH_PENDING_STEMS = new Set();
syncRunningProgressBar();
assert.equal(els.get("btn-run-pending").disabled, false);
assert.equal(els.get("btn-run-pending").textContent, "▶ Chạy AI (+1)");
store.BATCH_STOPPED = true;
syncRunningProgressBar();
assert.equal(els.get("btn-run-pending").disabled, true);
store.BATCH_ACTIVE = false;
store.BATCH_STOPPED = false;
store.RUNNING_STEMS = new Set();

// 5. autoSaveSilent cập nhật ngay sidebar khi đổi phong cách F3, và dismissStalePrompt gỡ ngay
store.CURRENT_STEM = "F3";
store.CURRENT_STATE = {{
  stem: "F3",
  status: "da_co_nhap",
  status_vi: "đã có nháp",
  label: {{ value: "chính luận" }},
  extract: {{ text: "Nội dung trích chọn mẫu", words: 5 }},
  abstract: {{ text: "Tóm tắt mẫu", words: 3 }},
  stale_steps: [],
  stale_reason: null,
  flags: [],
}};
store.CURRENT_UNITS = {{ docs: [{{ n: 1, units: [] }}], budget: {{ total_words: 20 }} }};
els.get("sel-style").value = "khoa học";
els.get("txt-extract").value = "Nội dung trích chọn mẫu";
els.get("txt-abstract").value = "Tóm tắt mẫu";

await autoSaveSilent({{ refreshFlags: true, refreshLabel: true }});
assert.equal(els.get("cnt-stale").textContent, 2);
await dismissStalePrompt();
assert.equal(els.get("cnt-stale").textContent, 1);

// 6. Đổi #sel-style của F3 mà CHƯA gọi autoSaveSilent -> runPendingFiles() PHẢI flush save trước rồi ưu tiên [F2, F3, F1]
els.get("sel-style").value = "sinh hoạt";
store.CURRENT_STATE.label.value = "khoa học";
fetchCalls.length = 0;
await runPendingFiles();
stopBatchTracking();

const urls = fetchCalls.map((c) => c.url);
const saveIdx = urls.indexOf("/api/file/F3/save");
const filesIdx = urls.indexOf("/api/files");
const startIdx = urls.indexOf("/api/batch/start");
assert.ok(saveIdx !== -1 && saveIdx < filesIdx && filesIdx < startIdx, `Sai thứ tự flush->list->start: ${{urls}}`);
const startCall = fetchCalls[startIdx];
assert.deepEqual(startCall.body.stems, ["F2", "F3", "F1"]);
assert.deepEqual(startCall.body.priority_stems, ["F2", "F3"]);
"""
    proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node BUG-127 check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_128_commit_draft_before_judge_and_stop_during_judge_and_rewrite_rollback(
    tmp_path: Path, monkeypatch
):
    """BUG-128:
    1. Khi `judge.enabled=True`, ngay sau `step_abstract` (TRƯỚC khi vào `step_judge`),
       trạng thái `Đã có nháp` (`STATUS_DRAFT`) và bản chụp nháp đã được lưu xuống đĩa.
    2. Bấm Dừng giữa vòng 1 auto-judge: giữ nguyên `STATUS_DRAFT`, gắn `JUDGE_STOPPED_FLAG`,
       trả `judge_cancelled=True` (không trả `cancelled=True`), không tạo version trùng,
       và `BatchManager` tính vào `Hoàn thành` (`completed`/`done_count`) thay vì `cancelled`.
    3. Bấm Dừng giữa lúc `rewrite_once_if_below=True` đang sửa lại vòng 2:
       hoàn tác sạch `extract`/`abstract`/`checks` về vòng 1, giữ nguyên điểm `st['judge']` vòng 1,
       gắn `JUDGE_REWRITE_STOPPED_FLAG`.
    4. Chấm tay đơn lẻ `only_step='judge'` bị Dừng: nếu đã có điểm cũ (`had_prev_judge=True`)
       giữ nguyên điểm cũ và KHÔNG gắn `JUDGE_STOPPED_FLAG`; nếu chưa có điểm thì gắn cờ."""
    import threading
    from tomtat.llm import LLMCancelledError, MockClient
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import process_file
    from tomtat.pipeline.steps import JUDGE_REWRITE_STOPPED_FLAG, JUDGE_STOPPED_FLAG
    from tomtat.services.batch_service import BatchManager
    from tomtat.state import FileWorkspace, STATUS_DRAFT

    # --- Case 1 & 2a: Chốt nháp trước judge + dừng giữa vòng 1 auto-judge ---
    cfg, inp = _setup_version_test_env(tmp_path / "c1", monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    ws = FileWorkspace(cfg.work_dir, inp)
    observed_before_judge: dict = {}
    cancel_ev1 = threading.Event()

    class _CancelOnRound1Judge(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "judge":
                st_disk = ws.load_state()
                observed_before_judge["status"] = st_disk.get("status")
                observed_before_judge["versions_count"] = len(ws.list_draft_versions())
                cancel_ev1.set()
                raise LLMCancelledError("Người dùng đã bấm dừng ở bước judge")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out1 = process_file(inp, cfg, _CancelOnRound1Judge(cfg), force=True, restart=True, cancel_event=cancel_ev1)
    assert observed_before_judge["status"] == STATUS_DRAFT
    assert observed_before_judge["versions_count"] == 1
    assert out1["state"]["status"] == STATUS_DRAFT
    assert out1.get("judge_cancelled") is True
    assert not out1.get("cancelled")
    assert JUDGE_STOPPED_FLAG in (out1["state"].get("flags") or [])
    assert out1["state"].get("judge") is None
    assert len(ws.list_draft_versions()) == 1, "Không được nhân đôi version khi judge bị dừng"

    # --- Case 2b: BatchManager tính judge_cancelled vào completed / done_count ---
    cfg_b, inp_b = _setup_version_test_env(tmp_path / "c2", monkeypatch)
    cfg_b["judge"]["enabled"] = True
    cfg_b["judge"]["only_if_checks_ok"] = True
    cfg_b["judge"]["rewrite_once_if_below"] = False
    entered_judge = threading.Event()
    mgr = BatchManager(cfg_b, client_factory=lambda c, force_mock=False: _BatchStopJudgeClient(c))

    class _BatchStopJudgeClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "judge":
                entered_judge.set()
                mgr.stop()
                raise LLMCancelledError("Dừng batch khi đang chấm G-Eval")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    monkeypatch.setattr(cfg_b, "reload", lambda: cfg_b)
    r_start = mgr.start([inp_b.stem], concurrency=1)
    assert r_start.get("ok") is True
    assert entered_judge.wait(timeout=10.0)
    deadline = time.time() + 10.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.05)
    st_bm = mgr.status()
    assert st_bm["active"] is False
    assert inp_b.stem in st_bm["completed"]
    assert st_bm["done_count"] == 1
    assert inp_b.stem not in st_bm["cancelled"]

    # --- Case 3: Dừng giữa rewrite_once_if_below -> rollback sạch về nháp vòng 1 + giữ điểm vòng 1 ---
    cfg_r, inp_r = _setup_version_test_env(tmp_path / "c3", monkeypatch)
    cfg_r["judge"]["enabled"] = True
    cfg_r["judge"]["only_if_checks_ok"] = True
    cfg_r["judge"]["rewrite_once_if_below"] = True
    cfg_r["judge"]["min_average"] = 4.25
    cfg_r["judge"]["min_consistency"] = 4.25
    ws_r = FileWorkspace(cfg_r.work_dir, inp_r)
    cancel_ev3 = threading.Event()
    abs_counter = {"n": 0}
    r1_abstract_holder: dict = {}

    class _CancelMidRewriteClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                abs_counter["n"] += 1
                if abs_counter["n"] == 1:
                    res = super().generate_json(step, system, prompt, schema, **kwargs)
                    r1_abstract_holder["text"] = res.data["abstract"]
                    return res
                # Vòng 2 (rewrite sau judge) -> giả lập người dùng bấm Dừng
                cancel_ev3.set()
                raise LLMCancelledError("Dừng giữa lúc tự sửa lại vòng 2")
            if step == "judge":
                return LLMResult(
                    data={
                        "extract_ok": True,
                        "extract_issue": "",
                        "issues": ["Cần diễn đạt sát ý gốc hơn"],
                        "summary": "Nhất quán hơi thấp",
                        "relevance": 4.5,
                        "coherence": 4.5,
                        "consistency": 3.5,
                        "fluency": 4.5,
                    },
                    text="{}",
                    model="gemini-everyday-help",
                    missing_reasoning=False,
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out3 = process_file(inp_r, cfg_r, _CancelMidRewriteClient(cfg_r), force=True, restart=True, cancel_event=cancel_ev3)
    st3 = ws_r.load_state()
    assert abs_counter["n"] == 2
    assert st3["status"] == STATUS_DRAFT
    assert out3.get("judge_cancelled") is True
    assert not out3.get("cancelled")
    assert st3["abstract"]["text"].strip() == r1_abstract_holder["text"].strip()
    assert st3["judge"] is not None and st3["judge"]["consistency"] == 3.5
    assert JUDGE_REWRITE_STOPPED_FLAG in (st3.get("flags") or [])
    assert JUDGE_STOPPED_FLAG not in (st3.get("flags") or [])

    # --- Case 4: Chấm tay đơn lẻ only_step='judge' bị dừng ---
    class _AlwaysCancelJudge(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "judge":
                raise LLMCancelledError("Dừng chấm tay")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    # 4a. Đã có điểm cũ -> giữ nguyên điểm cũ, KHÔNG thêm JUDGE_STOPPED_FLAG
    st_prev = ws_r.load_state()
    st_prev["flags"] = []
    ws_r.save_state(st_prev)
    ev4a = threading.Event()
    ev4a.set()
    process_file(inp_r, cfg_r, _AlwaysCancelJudge(cfg_r), only_step="judge", cancel_event=ev4a)
    st4a = ws_r.load_state()
    assert st4a["judge"] is not None and st4a["judge"]["consistency"] == 3.5
    assert JUDGE_STOPPED_FLAG not in (st4a.get("flags") or [])

    # 4b. Chưa có điểm cũ -> gắn JUDGE_STOPPED_FLAG và giữ STATUS_DRAFT
    st_empty = ws_r.load_state()
    st_empty["judge"] = None
    st_empty["flags"] = []
    ws_r.save_state(st_empty)
    ev4b = threading.Event()
    ev4b.set()
    process_file(inp_r, cfg_r, _AlwaysCancelJudge(cfg_r), only_step="judge", cancel_event=ev4b)
    st4b = ws_r.load_state()
    assert st4b["status"] == STATUS_DRAFT
    assert st4b.get("judge") is None
    assert JUDGE_STOPPED_FLAG in (st4b.get("flags") or [])


def test_bug_128_batch_judge_backfill_scope_cooldown_wait_hard_stop_and_ui_contract(
    tmp_path: Path, monkeypatch
):
    """BUG-128:
    - `is_state_eligible_for_judge_backfill` lọc đúng bài Đã có nháp chưa chấm hoặc `stale` `judge`
      (bỏ qua đã duyệt/xuất, lỗi cơ học, stale `abstract`, nghi hủy chưa xác nhận hoặc hủy tay).
    - `BatchManager(mode='judge')` & `POST /api/batch/judge-start`:
      (a) Kẹp concurrency theo `get_eligible_endpoint_count('judge')` (=1 khi có 1 TK Edu `judge_only`).
      (b) Khi gặp `missing_reasoning` tạm nghỉ có hẹn giờ -> KHÔNG chuyển thành `STATUS_ERROR`,
          KHÔNG spam cờ bỏ qua, đẩy lại đầu hàng đợi, tự chờ đếm ngược rồi thăm dò & chấm xong toàn bộ.
      (c) Khi gặp lỗi cứng (`session_expired`) -> dừng sạch đợt chấm bù, giữ nguyên `STATUS_DRAFT` không spam cờ.
    - Hợp đồng Web UI: nút `#btn-run-judge-pending`, bộ lọc `__needs_judge__`, `runPendingJudgeFiles`,
      `_formatMissingReasoningCooldownRemSec`, `data-modal-reset-missing-reasoning`, `endpoint_missing_reasoning_cooldown`."""
    import shutil
    from tomtat.llm import OpenAICompatClient
    from tomtat.pipeline import process_file
    from tomtat.services.batch_service import BatchManager, is_state_eligible_for_judge_backfill
    from tomtat.state import FileWorkspace, STATUS_APPROVED, STATUS_DRAFT, STATUS_ERROR, STATUS_EXPORTED

    # 1. Ma trận lọc is_state_eligible_for_judge_backfill
    def _mk_state(**over):
        base = {
            "status": STATUS_DRAFT,
            "extract": {"text": "Trích chọn chuẩn."},
            "abstract": {"text": "Biên soạn chuẩn."},
            "checks": {"ok": True, "n_errors": 0},
            "judge": None,
            "stale_steps": [],
            "is_suspicious": False,
            "suspicious_decision": None,
        }
        base.update(over)
        return base

    assert is_state_eligible_for_judge_backfill(_mk_state()) is True
    assert is_state_eligible_for_judge_backfill(_mk_state(judge={"average": 4.5}, stale_steps=["judge"])) is True
    assert is_state_eligible_for_judge_backfill(_mk_state(judge={"average": 4.5}, stale_steps=[])) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(status=STATUS_APPROVED)) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(status=STATUS_EXPORTED)) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(checks={"ok": False, "n_errors": 1})) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(stale_steps=["abstract", "judge"])) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(is_suspicious=True)) is False
    assert is_state_eligible_for_judge_backfill(_mk_state(is_suspicious=True, suspicious_decision="valid")) is True
    assert is_state_eligible_for_judge_backfill(_mk_state(is_suspicious=False, suspicious_decision="invalid")) is False

    # 2. Chuẩn bị 2 file Đã có nháp chưa chấm G-Eval trên môi trường 2 Pro + 1 Edu (judge_only)
    cfg, inp1 = _setup_version_test_env(tmp_path / "bf", monkeypatch)
    inp2 = cfg.input_dir / "M54630.docx"
    shutil.copy2(inp1, inp2)
    cfg["judge"]["enabled"] = False
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    mock_seed = MockClient(cfg)
    process_file(inp1, cfg, mock_seed, force=True, restart=True)
    process_file(inp2, cfg, mock_seed, force=True, restart=True)

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    cfg["llm"] = {"provider": "openai_compat"}
    cfg["max_workers"] = 3
    cfg["workers"] = 3
    cfg["judge"]["enabled"] = True
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": [],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "reasoning_effort": {"judge": "high"},
        "strict_model": True,
        "require_reasoning": False,
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 0,
        "max_workers": 3,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }

    cli = OpenAICompatClient(cfg)
    cli._missing_reasoning_base_cooldown_s = 0.25
    attempt_state = {"calls": 0, "mode": "mr_once"}
    judge_json = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Đạt chuẩn",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        }
    )

    def fake_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        assert ep_u == edu5, f"Chấm bù G-Eval chỉ được dùng TK Edu, không được gọi {ep_u}"
        attempt_state["calls"] += 1
        if attempt_state["mode"] == "mr_once" and attempt_state["calls"] == 1:
            return _FakeResp(
                200,
                {
                    "model": "gemini-everyday-help",
                    "requested_model": "gemini-everyday-help",
                    "choices": [{"message": {"content": judge_json}}],  # 0-Thinking -> cooldown 0.25s
                },
            )
        if attempt_state["mode"] == "session_expired":
            return _FakeResp(
                401,
                {"error": {"message": "cookie expired: __Secure-1PSID invalid"}},
            )
        return _FakeResp(
            200,
            {
                "model": "gemini-everyday-help",
                "requested_model": "gemini-everyday-help",
                "choices": [{"message": {"content": judge_json, "reasoning_content": "Thinking OK"}}],
            },
        )

    cli._http_post = fake_post  # type: ignore[method-assign]
    monkeypatch.setattr(cfg, "reload", lambda: cfg)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)

    # 2a. BUG-128 (+ BUG-141 mặc định allow_pro_judge_backfill=False):
    #     Chấm bù G-Eval chỉ dùng TK Edu (concurrency=1, all_accounts=False, 0 đụng Pro);
    #     lượt 1 thiếu Thinking -> tạm nghỉ 0.25s, requeue, KHÔNG biến thành STATUS_ERROR,
    #     KHÔNG spam cờ bỏ qua, tự thăm dò hồi phục & chấm xong toàn bộ trên TK Edu.
    mgr = BatchManager(cfg, client_factory=lambda _c, force_mock=False: cli)
    res_start = mgr.start([], mode="judge", concurrency=3)
    assert res_start["ok"] is True
    assert res_start["mode"] == "judge"
    assert res_start["concurrency"] == 1
    assert res_start.get("all_accounts") is False
    deadline = time.time() + 12.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.05)
    st_done = mgr.status()
    assert st_done["active"] is False
    assert st_done["err_count"] == 0
    assert sorted(st_done["completed"]) == sorted([inp1.stem, inp2.stem])
    assert attempt_state["calls"] == 3  # 1 lần 0-Thinking + 2 lần chấm OK trên TK Edu
    for p in (inp1, inp2):
        fs = FileWorkspace(cfg.work_dir, p).load_state()
        assert fs["status"] == STATUS_DRAFT
        assert fs["judge"] is not None and fs["judge"]["average"] == 5.0
        assert not any(str(f).startswith("Bỏ qua bước tự chấm G-Eval") for f in (fs.get("flags") or []))

    # 2b. Gặp lỗi cứng (session_expired trên TK Edu) -> dừng sạch, không biến file thành STATUS_ERROR, không spam cờ
    for p in (inp1, inp2):
        w = FileWorkspace(cfg.work_dir, p)
        fs = w.load_state()
        fs["judge"] = None
        fs["flags"] = []
        w.save_state(fs)
    attempt_state["mode"] = "session_expired"
    res_hard = mgr.start([], mode="judge", concurrency=3)
    assert res_hard["ok"] is True
    deadline = time.time() + 10.0
    while mgr.status()["active"] and time.time() < deadline:
        time.sleep(0.05)
    st_hard = mgr.status()
    assert st_hard["active"] is False
    assert st_hard["done_count"] == 0
    for p in (inp1, inp2):
        fs = FileWorkspace(cfg.work_dir, p).load_state()
        assert fs["status"] == STATUS_DRAFT and fs["status"] != STATUS_ERROR
        assert not any(str(f).startswith("Bỏ qua bước tự chấm G-Eval") for f in (fs.get("flags") or []))

    # 3. Hợp đồng route + Frontend UI
    proc_py = (PROJECT_ROOT / "src" / "tomtat" / "web" / "routes" / "process.py").read_text(encoding="utf-8")
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    logs_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals" / "logs.js").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "/api/batch/judge-start" in proc_py
    assert 'id="btn-run-judge-pending"' in html
    assert 'value="__needs_judge__"' in html
    assert "isRowNeedsJudge" in sidebar_js
    assert "runPendingJudgeFiles" in batch_js and "runPendingJudgeFiles" in app_js
    assert "_formatMissingReasoningCooldownRemSec" in prov_js
    assert "data-modal-reset-missing-reasoning" in prov_js
    assert "endpoint_missing_reasoning_cooldown" in logs_js
    assert "endpoint_missing_reasoning_probe_failover" in logs_js


def test_bug_138_judge_backfill_parallel_with_pro_reruns_and_disjoint_lane_scheduling(
    tmp_path: Path, monkeypatch
):
    """BUG-138:
    Khi đang chạy đợt chấm bù G-Eval (`mode='judge'`) trên cụm Multi-Account Proxy có TK `.edu`
    vai trò `judge_only` độc quyền (vd 1 Pro khóa tạm + 3 Pro mở + 1 Edu mở = 4/5 TK mở):
    1. `start(..., mode='judge')` vẫn trả `concurrency == 1` cho bản thân làn chấm (`BUG-128`),
       NHƯNG KHÔNG được bóp `_batch_requested_concurrency` / `allowed_workers` toàn cục về `1`
       (`allowed_workers` phải bằng `4`).
    2. 3 lượt `Chạy lại cả bài` (`R1, R2, R3`) phải chạy song song ngay cùng `J1` (`4/4` luồng).
    3. Lượt `Chạy lại cả bài` thứ 4 (`R4`) vào hàng chờ; khi `J1` chấm xong trên Edu trong lúc 3 Pro
       còn bận, `R4` KHÔNG cướp slot của Edu -> `J2` lập tức chấm tiếp (`4/4` luồng).
    4. Lượt rerun thủ công `step='judge'` (`RJ`) gửi sau `R4` KHÔNG bị nghẽn đầu hàng sau `R4` và
       được ưu tiên trước `J3` ngay khi `J2` xong.
    5. Khi rerun gửi `concurrency=1` tường minh, làn `judge` phải nhường slot khi xong bài để
       KHÔNG bỏ đói rerun; khi tất cả Pro bị khóa (`non_judge_endpoints == 0`), rerun `step='all'`
       vẫn được nhận slot để fail-fast rõ ràng thay vì treo vĩnh viễn trong hàng chờ.
    6. Trả `queue_reason` rõ ràng khi hàng chờ do đầy làn riêng trong lúc tổng slot chưa đầy,
       và hợp đồng Web UI (`batch.js`, `rerun.js`) tách bạch `Đang chấm:` / `Chạy lại:` + `queue_reason`."""
    import threading
    import time as _time
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.llm import OpenAICompatClient
    from tomtat.llm.openai_compat.locks import lock_proxy_account_on_disk, unlock_proxy_accounts_on_disk
    from tomtat.state import FileWorkspace, STATUS_DRAFT
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b138", monkeypatch)
    sample_bytes = seed_docx.read_bytes()
    seed_docx.unlink(missing_ok=True)
    for stem in ("J1", "J2", "J3", "R1", "R2", "R3", "R4", "RJ"):
        p = cfg.input_dir / f"{stem}.docx"
        p.write_bytes(sample_bytes)
        ws = FileWorkspace(cfg.work_dir, p)
        ws.save_state({
            "file": f"{stem}.docx",
            "stem": stem,
            "status": STATUS_DRAFT,
            "label": {"value": "chính luận", "confidence": "cao"},
            "extract": {"text": "Câu trích mẫu hợp lệ.", "words": 5, "selections": {"1": [1]}},
            "abstract": {"text": "Tóm tắt mẫu.", "words": 3},
            "checks": {"ok": True, "n_errors": 0, "issues": []},
            "judge": None if stem.startswith("J") else {"average": 4.5},
            "stale_steps": [],
            "is_suspicious": False,
            "suspicious_decision": None,
        })

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    pro3 = "http://127.0.0.1:4983/openai/v1"
    pro4 = "http://127.0.0.1:4984/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    cfg["llm"] = {"provider": "openai_compat"}
    cfg["max_workers"] = 3
    cfg["workers"] = 3
    cfg["judge"]["enabled"] = True
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, pro3, pro4, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": ["gemini-everyday-help"],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "strict_model": True,
        "require_reasoning": True,
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 0,
        "max_workers": 5,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    # Khóa tạm TK#1 (đúng kịch bản người dùng: còn 3 Pro + 1 Edu = 4/5 TK mở)
    lock_proxy_account_on_disk(cfg, pro1, note="tạm khóa lỗi nhẹ")
    cli = OpenAICompatClient(cfg)
    assert cli.get_eligible_endpoint_count("judge") == 1
    assert cli.get_judge_lane_capacity() == {
        "disjoint": True,
        "judge_endpoints": 1,
        "non_judge_endpoints": 3,
        "unlocked_endpoints": 4,
    }

    entered: dict[str, threading.Event] = {}
    gates: dict[str, threading.Event] = {}

    def _reset_events():
        for s in ("J1", "J2", "J3", "R1", "R2", "R3", "R4", "RJ"):
            entered[s] = threading.Event()
            gates[s] = threading.Event()

    _reset_events()

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        if stem in entered:
            entered[stem].set()
        if stem in gates:
            gates[stem].wait(timeout=8.0)
        ws = FileWorkspace(cfg_.work_dir, docx_path)
        st = ws.load_state()
        st["status"] = STATUS_DRAFT
        st["judge"] = {"average": 5.0}
        ws.save_state(st)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    # 1. BUG-138 (+ BUG-141 mặc định allow_pro_judge_backfill=False):
    #    Khởi động Chấm bù G-Eval (J1, J2, J3) trước -> chỉ chạy 1 luồng trên TK Edu (concurrency == 1),
    #    KHÔNG bóp allowed_workers toàn cục (vẫn bằng 4), để 3 lượt R1, R2, R3 chạy song song ngay (4/4)!
    res_j = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2", "J3"], "mock": False}).get_json()
    assert res_j["ok"] is True
    assert res_j["mode"] == "judge"
    assert res_j["concurrency"] == 1
    assert res_j.get("all_accounts") is False
    assert entered["J1"].wait(timeout=3.0)
    _time.sleep(0.08)
    assert not entered["J2"].is_set(), "Mặc định tắt Pro chấm bù -> làn judge_only chỉ có 1 TK Edu nên không thả J2 song song J1"

    for rs in ("R1", "R2", "R3"):
        resp = tc.post(f"/api/file/{rs}/rerun", json={"step": "all", "async": True, "concurrency": "auto", "mock": False})
        assert resp.status_code == 202
        body = resp.get_json()
        assert body["queued"] is False, f"{rs} phải chạy ngay trên TK Pro rảnh: {body}"
        assert body["allowed_workers"] == 4
        assert entered[rs].wait(timeout=3.0)

    st_full = tc.get("/api/batch/status").get_json()
    assert st_full["allowed_workers"] == 4
    assert st_full["active_worker_count"] == 4
    assert sorted(st_full["all_running"]) == ["J1", "R1", "R2", "R3"]

    # 2. Khi J1 đang chiếm Edu và R1..R3 đang chiếm 3 Pro, bấm rerun thủ công step='judge' (RJ) -> chờ riêng làn judge
    rj_early = tc.post("/api/file/RJ/rerun", json={"step": "judge", "async": True, "concurrency": "auto", "mock": False}).get_json()
    assert rj_early["queued"] is True
    assert "1/1" in rj_early["queue_reason"] or rj_early["queue_position"] == 1
    tc.post("/api/file/RJ/stop")
    _time.sleep(0.05)

    # 3. R4 (all) phải vào hàng chờ #1
    r4 = tc.post("/api/file/R4/rerun", json={"step": "all", "async": True, "concurrency": "auto", "mock": False}).get_json()
    assert r4["queued"] is True and r4["queue_position"] == 1

    # 4. J1 xong trên Edu trong khi R1..R3 vẫn chiếm đủ 3/3 Pro -> R4 KHÔNG cướp slot, J2 lập tức chạy trên Edu
    gates["J1"].set()
    assert entered["J2"].wait(timeout=3.0)
    _time.sleep(0.08)
    assert not entered["R4"].is_set(), "R4 (Pro) không được cướp slot của TK Edu khi cả 3 TK Pro đang bận"
    assert sorted(tc.get("/api/batch/status").get_json()["all_running"]) == ["J2", "R1", "R2", "R3"]

    # 5. Bấm RJ (step='judge') sau R4 -> khi J2 xong, RJ chạy ngay (vượt R4 ở làn khác & ưu tiên trước J3)
    rj = tc.post("/api/file/RJ/rerun", json={"step": "judge", "async": True, "concurrency": "auto", "mock": False}).get_json()
    assert rj["queued"] is True
    gates["J2"].set()
    assert entered["RJ"].wait(timeout=3.0)
    _time.sleep(0.08)
    assert not entered["J3"].is_set()
    assert not entered["R4"].is_set()

    # 6. Xong RJ -> J3 chạy trên Edu; xong R1 (trả 1 Pro) -> R4 lập tức chạy trên Pro
    gates["RJ"].set()
    assert entered["J3"].wait(timeout=3.0)
    gates["R1"].set()
    assert entered["R4"].wait(timeout=3.0)

    for s in ("J3", "R2", "R3", "R4"):
        gates[s].set()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st_idle = tc.get("/api/batch/status").get_json()
        if not st_idle["active"] and not st_idle["all_running"] and not st_idle["queued_rerun_stems"]:
            break
        _time.sleep(0.02)
    assert not st_idle["active"] and not st_idle["all_running"]

    # 8. Khi Edu tạm nghỉ (missing_reasoning cooldown) và mặc định allow_pro_judge_backfill=False:
    #    judge-start vào chế độ chờ TK Edu (waiting_proxy_unlock=True), 3 Pro chạy R1..R3, R4 chờ kèm queue_reason 3/3!
    for js in ("J1", "J2"):
        w = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{js}.docx")
        s_d = w.load_state()
        s_d["judge"] = None
        w.save_state(s_d)
    _reset_events()
    edu_ep = next(ep for ep in cli._endpoints if ep.base_url == edu5)
    cli._missing_reasoning_base_cooldown_s = 60.0
    cli._record_endpoint_missing_reasoning(edu_ep, "gemini-everyday-help", "0-Thinking")
    res_cool = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()
    assert res_cool["ok"] is True and res_cool.get("waiting_proxy_unlock") is True
    for rs in ("R1", "R2", "R3"):
        b = tc.post(f"/api/file/{rs}/rerun", json={"step": "all", "async": True, "concurrency": "auto", "mock": False}).get_json()
        assert b["queued"] is False
        assert entered[rs].wait(timeout=3.0)
    r4_cool = tc.post("/api/file/R4/rerun", json={"step": "all", "async": True, "concurrency": "auto", "mock": False}).get_json()
    assert r4_cool["queued"] is True
    assert "3/3" in r4_cool["queue_reason"] and "1 TK" in r4_cool["queue_reason"]
    tc.post("/api/batch/stop")
    for s in ("R1", "R2", "R3", "R4"):
        gates[s].set()
    cli.reset_endpoint_missing_reasoning_cooldowns()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st_idle = tc.get("/api/batch/status").get_json()
        if not st_idle["active"] and not st_idle["all_running"] and not st_idle["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    # 9. Rerun gửi concurrency=1 tường minh khi mode='judge' đang chạy -> KHÔNG bị bỏ đói bởi J2
    _reset_events()
    assert tc.post("/api/batch/start", json={"stems": ["J1", "J2"], "mode": "judge", "concurrency": 1, "mock": False}).get_json()["ok"] is True
    assert entered["J1"].wait(timeout=3.0)
    r1_one = tc.post("/api/file/R1/rerun", json={"step": "all", "async": True, "concurrency": 1, "mock": False}).get_json()
    assert r1_one["queued"] is True and r1_one["allowed_workers"] == 1
    gates["J1"].set()
    assert entered["R1"].wait(timeout=3.0), "Rerun concurrency=1 không được bị J2 bỏ đói"
    gates["R1"].set()
    assert entered["J2"].wait(timeout=3.0)
    gates["J2"].set()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st_idle = tc.get("/api/batch/status").get_json()
        if not st_idle["active"] and not st_idle["all_running"] and not st_idle["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    # 10. Khóa hết Pro (non_judge_endpoints == 0, chỉ mở Edu) -> rerun step='all' vẫn lấy được slot để fail-fast
    for js in ("J1", "J2"):
        w = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{js}.docx")
        s_d = w.load_state()
        s_d["judge"] = None
        w.save_state(s_d)
    for pu in (pro2, pro3, pro4):
        lock_proxy_account_on_disk(cfg, pu, note="khóa test")
    cli.sync_manual_locks()
    assert cli.get_judge_lane_capacity() == {
        "disjoint": True,
        "judge_endpoints": 1,
        "non_judge_endpoints": 0,
        "unlocked_endpoints": 1,
    }
    _reset_events()
    assert tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()["ok"] is True
    assert entered["J1"].wait(timeout=3.0)
    r1_nopro = tc.post("/api/file/R1/rerun", json={"step": "all", "async": True, "concurrency": "auto", "mock": False}).get_json()
    assert r1_nopro["queued"] is True
    gates["J1"].set()
    assert entered["R1"].wait(timeout=3.0), "Khi non_judge_endpoints==0, rerun phải được vào chạy để fail-fast"
    gates["R1"].set()
    gates["J2"].set()
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        st_idle = tc.get("/api/batch/status").get_json()
        if not st_idle["active"] and not st_idle["all_running"] and not st_idle["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    # 11. Policy custom không tách rời (allowed_steps=['judge', 'extract'], exclusive=True) -> disjoint=False
    unlock_proxy_accounts_on_disk(cfg, [pro2, pro3, pro4])
    cfg["openai_compat"]["endpoint_policies"] = {
        edu5: {
            "role": "custom",
            "label": "TK Mix",
            "allowed_steps": ["judge", "extract"],
            "exclusive_for_allowed_steps": True,
        }
    }
    cli.sync_config(cfg)
    mix_cap = cli.get_judge_lane_capacity()
    assert mix_cap["disjoint"] is False and mix_cap["judge_endpoints"] == 1 and mix_cap["unlocked_endpoints"] == 4

    # 12. Hợp đồng Frontend UI (batch.js tách Đang chấm / Chạy lại, rerun.js hiển thị queue_reason)
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    rerun_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "editor" / "rerun.js").read_text(encoding="utf-8")
    assert "Chạy lại: ${rerunList}" in batch_js
    assert "judgePauseNote" in batch_js
    assert "data.queue_reason" in rerun_js


def test_bug_139_concurrent_pipeline_and_judge_backfill_priority_stop_sweep_and_ui_contract(
    tmp_path: Path, monkeypatch
):
    """BUG-139:
    Chạy song song 2 chiều `▶ Chạy AI` (`pipeline`) và `🎯 Chấm bù G-Eval` (`judge`) trên cùng `BatchManager`:
    1. Chiều 1 (`pipeline` đang chạy -> bấm `🎯 G-Eval` trên cụm 3 Pro + 1 Edu `judge_only`):
       - `pipeline` tự co về `3` luồng Pro (`non_judge_cap`), `judge` chạy song song ngay trên `1` luồng Edu (`4/4` luồng).
       - Ưu tiên tuyệt đối `TK Edu` cho bài chính: khi `edu5` đang bận bài chính (`in_flight=1`) hoặc có luồng bài chính
         đang chờ chấm (`_high_priority_judge_waiters > 0`), chấm bù nhường (`waiting_state == 'yielding_to_pipeline'`),
         và trong `_acquire_endpoint_all_probes` luồng bài chính luôn giành `edu5` trước luồng `bind_judge_backfill_context(True)`.
       - Quét động: tự bỏ qua bài chấm bù vừa được duyệt tay (`STATUS_APPROVED`); tự gom thêm bài từ `pipeline` vừa xong
         `Đã có nháp` nhưng bị bỏ qua G-Eval (`judge=None`).
    2. `POST /api/batch/judge-stop`: dừng riêng đợt chấm bù mà KHÔNG ngắt đợt `▶ Chạy AI` chính.
    3. Chiều 2 (`judge` đang chạy -> bấm `▶ Chạy AI`): chạy song song ngay trên 3 TK Pro; khi `pipeline` xong trước,
       `status()['active']` vẫn `True`, `mode` chuyển mượt sang `'judge'` và `pipeline_batch.last_finished` có đủ thống kê.
    4. Pool dùng chung (không có `judge_only`, `disjoint=False`): bấm `🎯 G-Eval` lúc `pipeline` đang chạy sẽ tự xếp chờ
       (`waiting_state == 'waiting_pipeline_done'`, `queued_after_pipeline=True`) rồi tự động chạy nối tiếp ngay khi xong.
    5. `POST /api/batch/stop`: dừng sạch cả 2 làn.
    6. Hợp đồng Web UI (Node.js): cả `#btn-run-judge-pending` lẫn `#btn-run-pending` đều mở khóa 2 chiều và
       `syncRunningProgressBar` hiển thị dòng thứ 2 + nút `#btn-stop-judge-batch`."""
    import subprocess
    import threading
    import time as _time
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.llm import OpenAICompatClient, bind_judge_backfill_context
    from tomtat.llm.openai_compat.locks import lock_proxy_account_on_disk
    from tomtat.state import FileWorkspace, STATUS_APPROVED, STATUS_DRAFT, STATUS_PENDING
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b139", monkeypatch)
    sample_bytes = seed_docx.read_bytes()
    seed_docx.unlink(missing_ok=True)
    all_stems = ("P1", "P2", "P3", "P4", "J1", "J2", "J3")
    for stem in all_stems:
        p = cfg.input_dir / f"{stem}.docx"
        p.write_bytes(sample_bytes)

    def _seed_states():
        for stem in all_stems:
            p = cfg.input_dir / f"{stem}.docx"
            ws = FileWorkspace(cfg.work_dir, p)
            is_j = stem.startswith("J")
            ws.save_state({
                "file": f"{stem}.docx",
                "stem": stem,
                "status": STATUS_DRAFT if is_j else STATUS_PENDING,
                "label": {"value": "chính luận", "confidence": "cao"},
                "extract": {"text": "Câu trích mẫu hợp lệ.", "words": 5, "selections": {"1": [1]}},
                "abstract": {"text": "Tóm tắt mẫu." if is_j else "", "words": 3 if is_j else 0},
                "checks": {"ok": True, "n_errors": 0, "issues": []},
                "judge": None,
                "stale_steps": [] if is_j else ["abstract", "judge"],
                "is_suspicious": False,
                "suspicious_decision": None,
            })

    _seed_states()
    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    pro3 = "http://127.0.0.1:4983/openai/v1"
    pro4 = "http://127.0.0.1:4984/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    cfg["llm"] = {"provider": "openai_compat"}
    cfg["max_workers"] = 3
    cfg["workers"] = 3
    cfg["judge"]["enabled"] = True
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, pro3, pro4, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": ["gemini-everyday-help"],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "strict_model": True,
        "require_reasoning": True,
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 0,
        "max_workers": 5,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    lock_proxy_account_on_disk(cfg, pro1, note="khóa TK#1")
    cli = OpenAICompatClient(cfg)
    edu_ep = next(ep for ep in cli._endpoints if ep.base_url == edu5)

    # 0. Kiểm thử ưu tiên cấp pool (_acquire_endpoint_all_probes): luồng bài chính luôn giành edu5 trước chấm bù
    with cli._pool_lock:
        edu_ep.in_flight = 1
        edu_ep.active_stem = "HOLD"
        edu_ep.active_step = "judge"
    acq_order: list[str] = []
    backfill_ready = threading.Event()
    high_ready = threading.Event()

    def _low_worker():
        backfill_ready.set()
        with bind_judge_backfill_context(True):
            ep, _m, *_ = cli._acquire_endpoint_all_probes(
                candidate_models=["gemini-everyday-help"],
                excluded_by_model={},
                active_stem="J_LOW",
                active_step="judge",
            )
            acq_order.append("backfill")
            cli._release_endpoint(ep, completed_request=False)

    def _high_worker():
        high_ready.set()
        ep, _m, *_ = cli._acquire_endpoint_all_probes(
            candidate_models=["gemini-everyday-help"],
            excluded_by_model={},
            active_stem="P_HIGH",
            active_step="judge",
        )
        acq_order.append("pipeline")
        cli._release_endpoint(ep, completed_request=False)

    t_low = threading.Thread(target=_low_worker, daemon=True)
    t_high = threading.Thread(target=_high_worker, daemon=True)
    t_low.start()
    assert backfill_ready.wait(timeout=2.0)
    _time.sleep(0.05)
    t_high.start()
    assert high_ready.wait(timeout=2.0)
    # Chờ high_worker đăng ký _high_priority_judge_waiters == 1
    dl_w = _time.time() + 2.0
    while _time.time() < dl_w:
        if getattr(cli, "_high_priority_judge_waiters", 0) >= 1:
            break
        _time.sleep(0.01)
    assert cli.has_busy_or_waiting_judge_endpoint() is True
    cli._release_endpoint(edu_ep, completed_request=False)
    t_high.join(timeout=3.0)
    t_low.join(timeout=3.0)
    assert acq_order == ["pipeline", "backfill"], f"Luồng bài chính phải giành TK Edu trước chấm bù: {acq_order}"

    # Chuẩn bị app & fake process_file cho kịch bản 1..5
    entered: dict[str, threading.Event] = {}
    gates: dict[str, threading.Event] = {}
    judge_calls: list[str] = []
    skip_judge_for_pipeline_stems: set[str] = set()

    def _reset_sync():
        judge_calls.clear()
        skip_judge_for_pipeline_stems.clear()
        for s in all_stems:
            entered[s] = threading.Event()
            gates[s] = threading.Event()

    def _wait_all_idle(tc_client, timeout: float = 8.0) -> dict:
        dl = _time.time() + timeout
        st_out: dict = {}
        while _time.time() < dl:
            st_out = tc_client.get("/api/batch/status").get_json()
            if not st_out["active"] and not st_out["all_running"] and not st_out["queued_rerun_stems"]:
                return st_out
            _time.sleep(0.02)
        return st_out

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        only_step = kw.get("only_step")
        if only_step == "judge":
            judge_calls.append(stem)
        if stem in entered:
            entered[stem].set()
        if stem in gates:
            gates[stem].wait(timeout=8.0)
        ws = FileWorkspace(cfg_.work_dir, docx_path)
        st = ws.load_state()
        st["status"] = STATUS_DRAFT
        st["abstract"] = {"text": "Tóm tắt mới.", "words": 3}
        st["checks"] = {"ok": True, "n_errors": 0, "issues": []}
        st["stale_steps"] = []
        if only_step == "judge" or stem not in skip_judge_for_pipeline_stems:
            st["judge"] = {"average": 5.0}
        else:
            st["judge"] = None
            st["flags"] = ["Bỏ qua bước tự chấm G-Eval (TK Edu tạm nghỉ)."]
        ws.save_state(st)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    # 1. Chiều 1 (BUG-139 + BUG-142): Chạy AI (P1..P4) trên 3 Pro + 1 Edu -> pipeline giữ đúng 3 luồng Pro (P1..P3)
    #    để dành sẵn slot #4 cho TK Edu -> bấm Chấm bù G-Eval (J1..J3) chạy song song NGAY (4/4) + ưu tiên Edu + quét động
    _reset_sync()
    skip_judge_for_pipeline_stems.add("P2")  # P2 sẽ chốt nháp không có G-Eval -> tự gom vào chấm bù!
    r_pipe = tc.post("/api/batch/start", json={"stems": ["P1", "P2", "P3", "P4"], "mock": False}).get_json()
    assert r_pipe["ok"] is True
    for ps in ("P1", "P2", "P3"):
        assert entered[ps].wait(timeout=3.0)
    _time.sleep(0.08)
    assert not entered["P4"].is_set(), "Trên cụm 3 Pro + 1 Edu, pipeline chỉ dùng 3 luồng Pro và giữ sẵn 1 slot cho TK Edu"

    r_jb = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2", "J3"], "mock": False}).get_json()
    assert r_jb["ok"] is True
    assert r_jb["concurrent_with_pipeline"] is True
    assert r_jb["queued_after_pipeline"] is False
    assert entered["J1"].wait(timeout=3.0), "J1 phải chạy song song NGAY trên slot dành riêng cho TK Edu (0s chờ P1)"

    # Thả P1 -> P4 lập tức chiếm slot Pro vừa trống (P2, P3, P4 + J1 = 4/4 luồng)
    gates["P1"].set()
    assert entered["P4"].wait(timeout=3.0), "P4 phải lập tức chạy trên slot Pro vừa trống của P1"
    st_dual = tc.get("/api/batch/status").get_json()
    assert st_dual["active"] is True
    assert st_dual["pipeline_active"] is True
    assert st_dual["judge_active"] is True
    assert st_dual["allowed_workers"] == 4
    assert sorted(st_dual["all_running"]) == ["J1", "P2", "P3", "P4"]
    assert st_dual["judge_batch"]["running"] == ["J1"]
    files_snap = tc.get("/api/files").get_json()
    assert files_snap["pipeline_batch_active"] is True
    assert files_snap["judge_batch_active"] is True

    # Duyệt tay J3 trên đĩa khi J3 còn trong hàng chờ -> phải tự bỏ qua không gọi judge
    w_j3 = FileWorkspace(cfg.work_dir, cfg.input_dir / "J3.docx")
    s_j3 = w_j3.load_state()
    s_j3["status"] = STATUS_APPROVED
    w_j3.save_state(s_j3)

    # Giả lập bài chính P3 đang chiếm TK Edu -> thả J1 -> J2 phải nhường (yielding_to_pipeline)
    with cli._pool_lock:
        edu_ep.in_flight = 1
        edu_ep.active_stem = "P3"
        edu_ep.active_step = "judge"
    gates["J1"].set()
    _time.sleep(0.25)
    assert not entered["J2"].is_set(), "J2 phải nhường khi TK Edu đang bận chấm bài chính P3"
    st_yield = tc.get("/api/batch/status").get_json()
    assert st_yield["judge_batch"]["waiting_state"] == "yielding_to_pipeline"

    # P2 xong nháp (bị bỏ qua G-Eval) -> tự động gom P2 vào hàng đợi chấm bù!
    entered["P2"].clear()
    gates["P2"].set()
    dl_p2 = _time.time() + 3.0
    while _time.time() < dl_p2:
        if "P2" in tc.get("/api/batch/status").get_json()["judge_pending_stems"]:
            break
        _time.sleep(0.02)
    assert "P2" in tc.get("/api/batch/status").get_json()["judge_pending_stems"]

    # Thả TK Edu -> J2 chạy ngay; thả J2 + P3 + P4 -> P2 tự được chấm bù, J3 bị bỏ qua!
    cli._release_endpoint(edu_ep, completed_request=False)
    assert entered["J2"].wait(timeout=3.0)
    gates["P3"].set()
    gates["P4"].set()
    gates["J2"].set()
    assert entered["P2"].wait(timeout=3.0), "P2 (bị bỏ qua G-Eval từ đợt chính) phải tự được chấm bù"
    st_done1 = _wait_all_idle(tc)
    assert not st_done1["active"]
    assert "J3" not in judge_calls, f"J3 đã duyệt tay nên không được chấm bù: {judge_calls}"
    assert set(judge_calls) == {"J1", "J2", "P2"}

    # 2. POST /api/batch/judge-stop dừng riêng chấm bù, KHÔNG ngắt đợt Chạy AI chính
    _seed_states()
    _reset_sync()
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2", "P3"], "mock": False}).get_json()["ok"] is True
    for ps in ("P1", "P2", "P3"):
        assert entered[ps].wait(timeout=3.0)
    assert tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()["ok"] is True
    assert entered["J1"].wait(timeout=3.0)

    r_jstop = tc.post("/api/batch/judge-stop").get_json()
    assert r_jstop["ok"] is True
    gates["J1"].set()
    dl_js = _time.time() + 3.0
    while _time.time() < dl_js:
        st_mid = tc.get("/api/batch/status").get_json()
        if not st_mid["judge_active"]:
            break
        _time.sleep(0.02)
    assert st_mid["judge_active"] is False
    assert st_mid["pipeline_active"] is True
    assert not entered["J2"].is_set()
    for ps in ("P1", "P2", "P3"):
        gates[ps].set()
    st_after_jstop = _wait_all_idle(tc)
    assert st_after_jstop["pipeline_batch"]["done_count"] == 3
    assert st_after_jstop["pipeline_batch"]["stopped"] is False

    # 3. Chiều 2 (BUG-139 + BUG-141 mặc định allow_pro_judge_backfill=False):
    #    Chấm bù đang chạy 1 luồng trên TK Edu (J1) -> bấm Chạy AI (P1..P3) chạy song song ngay trên 3 Pro (4/4);
    #    khi pipeline xong trước, active vẫn True và mode chuyển mượt sang 'judge'!
    _seed_states()
    _reset_sync()
    assert tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()["ok"] is True
    assert entered["J1"].wait(timeout=3.0)
    _time.sleep(0.08)
    assert not entered["J2"].is_set()
    r_p2 = tc.post("/api/batch/start", json={"stems": ["P1", "P2", "P3"], "mock": False}).get_json()
    assert r_p2["ok"] is True
    for ps in ("P1", "P2", "P3"):
        assert entered[ps].wait(timeout=3.0), f"{ps} phải chạy song song ngay trên 3 TK Pro rảnh"
    for ps in ("P1", "P2", "P3"):
        gates[ps].set()
    dl_pf = _time.time() + 3.0
    while _time.time() < dl_pf:
        st_trans = tc.get("/api/batch/status").get_json()
        if not st_trans["pipeline_active"] and st_trans["judge_active"]:
            break
        _time.sleep(0.02)
    assert st_trans["active"] is True
    assert st_trans["mode"] == "judge"
    assert st_trans["pipeline_batch"]["last_finished"]["done_count"] == 3
    gates["J1"].set()
    assert entered["J2"].wait(timeout=3.0)
    gates["J2"].set()
    _wait_all_idle(tc)

    # 4. Pool dùng chung (không có judge_only, disjoint=False) -> bấm G-Eval lúc Chạy AI tự xếp chờ rồi chạy nối tiếp
    cfg["openai_compat"]["endpoint_policies"] = {}
    cli.sync_config(cfg)
    assert cli.get_judge_lane_capacity()["disjoint"] is False
    _seed_states()
    _reset_sync()
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    assert entered["P1"].wait(timeout=3.0)
    assert entered["P2"].wait(timeout=3.0)
    r_seq = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()
    assert r_seq["ok"] is True
    assert r_seq["queued_after_pipeline"] is True
    _time.sleep(0.2)
    assert not entered["J1"].is_set(), "Trên pool dùng chung, chấm bù phải chờ đợt Chạy AI xong mới chạy"
    assert tc.get("/api/batch/status").get_json()["judge_batch"]["waiting_state"] == "waiting_pipeline_done"
    gates["P1"].set()
    gates["P2"].set()
    assert entered["J1"].wait(timeout=3.0), "Chấm bù phải tự động chạy ngay khi đợt Chạy AI xong"
    assert entered["J2"].wait(timeout=3.0)
    gates["J1"].set()
    gates["J2"].set()
    _wait_all_idle(tc)

    # 5. POST /api/batch/stop dừng sạch cả 2 làn
    cfg["openai_compat"]["endpoint_policies"] = {edu5: {"role": "judge_only", "label": "TK Edu"}}
    cli.sync_config(cfg)
    _seed_states()
    _reset_sync()
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    assert entered["P1"].wait(timeout=3.0)
    assert tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2"], "mock": False}).get_json()["ok"] is True
    assert entered["J1"].wait(timeout=3.0)
    assert tc.post("/api/batch/stop").get_json()["ok"] is True
    for s in all_stems:
        gates[s].set()
    st_stop_both = _wait_all_idle(tc)
    assert not st_stop_both["pipeline_active"] and not st_stop_both["judge_active"]
    assert not entered["J2"].is_set()

    # 6. Hợp đồng Web UI (Node.js): 2 nút mở 2 chiều & thanh tiến độ 2 dòng kèm #btn-stop-judge-batch
    proc_py = (PROJECT_ROOT / "src" / "tomtat" / "web" / "routes" / "process.py").read_text(encoding="utf-8")
    files_py = (PROJECT_ROOT / "src" / "tomtat" / "web" / "routes" / "files.py").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    layout_css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "styles" / "layout.css").read_text(encoding="utf-8")
    assert "/api/batch/judge-stop" in proc_py
    assert "judge_batch_active" in files_py
    assert "stopJudgeBatch" in batch_js and "waiting_pipeline_done" in batch_js and "yielding_to_pipeline" in batch_js
    assert ".batch-progress-judge-line" in layout_css and ".btn-stop-judge-inline" in layout_css

    sidebar_url = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").as_uri()
    state_url = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").as_uri()
    node_code = f"""
import assert from "node:assert/strict";
const els = new Map();
function makeEl(id, tag = "div") {{
  const cls = new Set();
  const listeners = {{}};
  const el = {{
    id, tagName: tag.toUpperCase(), value: "", textContent: "", title: "", disabled: false, children: [],
    className: "",
    classList: {{ add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) }},
    appendChild: (c) => {{ el.children.push(c); return c; }},
    replaceChildren: (...kids) => {{ el.children = kids; }},
    addEventListener: (ev, fn) => {{ listeners[ev] = fn; }},
    click: () => {{ if (listeners.click) listeners.click(); }},
  }};
  if (id) els.set(id, el);
  return el;
}}
for (const id of ["btn-run-pending", "btn-run-judge-pending", "batch-progress", "btn-stop-batch"]) makeEl(id);
globalThis.document = {{
  getElementById: (id) => els.get(id) || null,
  createElement: (tag) => makeEl("", tag),
}};
const {{ store }} = await import("{state_url}");
const {{ syncRunPendingButtonUI, syncRunningProgressBar, registerStopJudgeBatchHandler }} = await import("{sidebar_url}");

store.FILES = [
  {{ file: "P1.docx", status: "chua_xu_ly", stale_steps: ["abstract"] }},
  {{ file: "J1.docx", status: "da_co_nhap", checks_ok: true, n_errors: 0, judge_avg: null, stale_steps: [] }},
];
// Đang Chạy AI -> nút G-Eval VẪN mở để bật song song!
store.BATCH_ACTIVE = true;
store.PIPELINE_BATCH_ACTIVE = true;
store.JUDGE_BATCH_ACTIVE = false;
store.BATCH_MODE = "pipeline";
store.BATCH_PENDING_STEMS = new Set(["P1"]);
syncRunPendingButtonUI();
assert.equal(els.get("btn-run-judge-pending").disabled, false);
assert.equal(els.get("btn-run-judge-pending").textContent, "🎯 G-Eval (1)");

// Đang Chấm bù -> nút Chạy AI VẪN mở để bật song song!
store.PIPELINE_BATCH_ACTIVE = false;
store.JUDGE_BATCH_ACTIVE = true;
store.BATCH_MODE = "judge";
store.JUDGE_PENDING_STEMS = new Set(["J1"]);
syncRunPendingButtonUI();
assert.equal(els.get("btn-run-pending").disabled, false);

// Cả 2 cùng chạy -> hiển thị 2 dòng kèm nút dừng riêng G-Eval gọi đúng handler
let stoppedJudge = 0;
registerStopJudgeBatchHandler(() => {{ stoppedJudge += 1; }});
store.PIPELINE_BATCH_ACTIVE = true;
store.JUDGE_BATCH_ACTIVE = true;
store.BATCH_MODE = "pipeline";
syncRunningProgressBar("⏳ Đang chạy 4/4 (1/29)", "🎯 Chấm bù song song (2/38)");
const box = els.get("batch-progress");
assert.equal(box.children.length, 2);
const inlineStopBtn = box.children[1].children.find((c) => c.id === "btn-stop-judge-batch");
assert.ok(inlineStopBtn);
assert.equal(inlineStopBtn.textContent, "⏹ Dừng G-Eval");
inlineStopBtn.click();
assert.equal(stoppedJudge, 1);
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node test BUG-139 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_140_post_batch_auto_judge_handoff_preemption_manual_single_and_ui_contract(
    tmp_path: Path, monkeypatch
):
    """BUG-140 / BUG-141:
    0. Mặc định (`allow_pro_judge_backfill=False`, chưa chọn dùng TK Pro chấm bù G-Eval) khi TK Edu bị khóa:
       - Đợt `▶ Chạy AI` chạy xong KHÔNG tự động huy động TK Pro chấm bù (`auto_started_judge=False`, 0 lượt Pro).
       - Bấm `🎯 G-Eval` (`POST /api/batch/judge-start`) từ chối rõ ràng (`ok=False`, 0 lượt Pro).
       - Bấm tay đơn lẻ `AI: Chấm G-Eval` cũng từ chối/fail-fast theo TK Edu (0 lượt Pro).
    1. Khi người dùng chủ động bật tùy chọn `allow_pro_judge_backfill=True` (qua API nóng
       `POST /api/provider/proxy-judge-pro-backfill`, hoạt động cả khi batch đang chạy) và `judge.enabled=true`:
       - Đợt `▶ Chạy AI` (`pipeline`) chạy xong hết lượt trên cụm TK Pro (trong lúc chạy chính tuyệt đối
         không dùng Pro cho `judge` inline) -> ngay khi kết thúc tự nhiên, tự động chuyển giao nguyên tử
         (`active` không rơi về `False`) sang Chấm bù G-Eval cho TOÀN BỘ bài Đã có nháp thiếu G-Eval
         (gồm cả bài vừa chạy lẫn bài cũ, bỏ qua bài nghi hủy) trên toàn bộ TK Pro mở bằng model chính
         `gemini-deeper-analysis` (`high`).
    2. Guard an toàn:
       - Người dùng KHÔNG có TK `judge_only` -> KHÔNG tự động bật Chấm bù cuối batch.
       - Khi `judge.enabled=false` hoặc người dùng bấm `⏹ Dừng` -> KHÔNG tự động bật Chấm bù cuối batch.
    3. Thu hồi & mở rộng động khi có bài mới xen vào:
       - Đang chấm bù G-Eval toàn cụm trên 2 Pro (Edu khóa) -> bấm `▶ Chạy AI` cho bài mới:
         lượt Pro đang chấm dở chạy nốt, KHÔNG giao thêm bài G-Eval cho Pro (làn chấm bù chuyển `waiting_pipeline_done`),
         Pro chạy xong bài mới rồi tự động quay lại chấm nốt hàng đợi G-Eval.
    4. Bấm `🎯 G-Eval` trong lúc `▶ Chạy AI` đang chạy và TK Edu bị khóa -> xếp chờ (`queued_after_pipeline=True`),
       không báo lỗi từ chối, xong đợt chính tự chạy trên Pro.
    5. Bấm tay nút `AI: Chấm G-Eval` đơn lẻ khi TK Edu bị khóa (cả lúc rảnh lẫn lúc `▶ Chạy AI` đang chạy)
       -> cho phép TK Pro chấm ngay bằng `gemini-deeper-analysis` (`high`).
    6. Hợp đồng chính sách & Web UI (`policies.py`, `index.html`, `provider.js`, `batch.js`, `app.js`)."""
    import threading
    import time as _time
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.llm import OpenAICompatClient, is_judge_all_accounts_context
    from tomtat.llm.openai_compat.locks import lock_proxy_account_on_disk
    from tomtat.llm.openai_compat.policies import format_policy_summary_vi, list_policy_presets_meta
    from tomtat.state import FileWorkspace, STATUS_DRAFT, STATUS_PENDING
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b140", monkeypatch)
    cfg.root = tmp_path / "b140"
    sample_bytes = seed_docx.read_bytes()
    seed_docx.unlink(missing_ok=True)

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"

    cfg["llm"] = {"provider": "openai_compat"}
    cfg["max_workers"] = 3
    cfg["workers"] = 3
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": ["gemini-everyday-help"],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "reasoning_effort": {"label_extract": "high", "abstract": "high", "judge": "high"},
        "reasoning_effort_by_model": {
            "gemini-deeper-analysis": {"label_extract": "high", "abstract": "high"},
            "gemini-everyday-help": {"judge": "high"},
        },
        "strict_model": True,
        "require_reasoning": True,
        "fallback_on_transient_errors": False,
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 0,
        "max_workers": 3,
        "allow_pro_judge_backfill": False,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    # Khóa tạm TK Edu vô thời hạn (đúng kịch bản người dùng)
    lock_proxy_account_on_disk(cfg, edu5, note="Edu hạ cấp liên tục")
    cli = OpenAICompatClient(cfg)

    http_calls: list[tuple[str, str, str, str]] = []
    http_lock = threading.Lock()
    judge_json = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Đạt chuẩn",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        }
    )

    def fake_http_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        with http_lock:
            http_calls.append((ep_u, m, eff, "all_ctx" if is_judge_all_accounts_context() else "strict_ctx"))
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": judge_json, "reasoning_content": "Deep judge thinking"}}],
            },
        )

    cli._http_post = fake_http_post  # type: ignore[method-assign]

    stems_all = ("P1", "P2", "OLD1", "SUSP1", "J1", "J2", "J3", "J4", "P_NEW", "SINGLE1")
    for s in stems_all:
        (cfg.input_dir / f"{s}.docx").write_bytes(sample_bytes)

    def _write_st(stem: str, *, status: str, has_judge: bool, suspicious: bool = False):
        ws = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{stem}.docx")
        ws.save_state({
            "file": f"{stem}.docx",
            "stem": stem,
            "status": status,
            "label": {"value": "chính luận", "confidence": "cao"},
            "extract": {"text": "Câu trích mẫu hợp lệ.", "words": 5, "selections": {"1": [1]}},
            "abstract": {"text": "Tóm tắt mẫu." if status == STATUS_DRAFT else "", "words": 3 if status == STATUS_DRAFT else 0},
            "checks": {"ok": True, "n_errors": 0, "issues": []},
            "judge": {"average": 4.8} if has_judge else None,
            "stale_steps": [] if status == STATUS_DRAFT else ["abstract", "judge"],
            "is_suspicious": suspicious,
            "suspicious_decision": None,
        })

    def _seed_scenario_1():
        for s in stems_all:
            _write_st(s, status=STATUS_DRAFT, has_judge=True)
        _write_st("P1", status=STATUS_PENDING, has_judge=False)
        _write_st("P2", status=STATUS_PENDING, has_judge=False)
        _write_st("OLD1", status=STATUS_DRAFT, has_judge=False)
        _write_st("SUSP1", status=STATUS_DRAFT, has_judge=False, suspicious=True)

    entered: dict[str, threading.Event] = {}
    gates: dict[str, threading.Event] = {}
    proc_log: list[tuple[str, str, bool]] = []
    proc_lock = threading.Lock()
    use_gates = {"enabled": False}

    def _reset_sync(enable_gates: bool = False):
        proc_log.clear()
        http_calls.clear()
        use_gates["enabled"] = enable_gates
        for s in stems_all:
            entered[s] = threading.Event()
            gates[s] = threading.Event()

    def _wait_all_idle(tc_client, timeout: float = 8.0) -> dict:
        dl = _time.time() + timeout
        st_out: dict = {}
        while _time.time() < dl:
            st_out = tc_client.get("/api/batch/status").get_json()
            if not st_out["active"] and not st_out["all_running"] and not st_out["queued_rerun_stems"]:
                return st_out
            _time.sleep(0.02)
        return st_out

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        only_step = kw.get("only_step") or "pipeline"
        in_all_ctx = is_judge_all_accounts_context()
        with proc_lock:
            proc_log.append((stem, only_step, in_all_ctx))
        if stem in entered:
            entered[stem].set()
        if use_gates["enabled"] and stem in gates:
            gates[stem].wait(timeout=8.0)
        ws = FileWorkspace(cfg_.work_dir, docx_path)
        st = ws.load_state()
        if only_step == "judge":
            # Gọi thật tới OpenAICompatClient để kiểm chứng định tuyến endpoint + model deeper-analysis (high)
            from tomtat.prompts import JUDGE_SCHEMA

            res_j = client.generate_json("judge", "Sys", f"JUDGE:{stem}", JUDGE_SCHEMA)
            st["judge"] = {"average": 5.0, "model_used": res_j.model}
            st["stale_steps"] = []
            ws.save_state(st)
            return {"skipped": False, "state": st}
        # Chạy pipeline: tạo nháp; thử gọi inline judge (phải fail-fast do TK Edu khóa, 0 đụng Pro)
        st["status"] = STATUS_DRAFT
        st["abstract"] = {"text": "Bản biên soạn mới.", "words": 4}
        st["checks"] = {"ok": True, "n_errors": 0, "issues": []}
        st["stale_steps"] = []
        st["judge"] = None
        if cfg_.get("judge", {}).get("enabled"):
            from tomtat.llm import LLMError
            from tomtat.prompts import JUDGE_SCHEMA

            try:
                res_inline = client.generate_json("judge", "Sys", f"INLINE:{stem}", JUDGE_SCHEMA)
                st["judge"] = {"average": 5.0, "model_used": res_inline.model}
            except LLMError as exc:
                st["flags"] = [f"Bỏ qua bước tự chấm G-Eval ({exc})."]
        ws.save_state(st)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    # 0. BUG-141 Opt-in mặc định (allow_pro_judge_backfill=False) khi TK Edu đang khóa vô thời hạn:
    #    - Chạy AI xong KHÔNG tự bật chấm bù trên Pro, 0 lượt gọi Pro cho judge!
    #    - Bấm 🎯 G-Eval từ chối rõ (ok=False, 0 lượt Pro).
    #    - Bấm tay đơn lẻ AI: Chấm G-Eval cũng fail-fast theo TK Edu (0 lượt Pro).
    _seed_scenario_1()
    _reset_sync(enable_gates=False)
    r_off = tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()
    assert r_off["ok"] is True
    st_off = _wait_all_idle(tc, timeout=8.0)
    assert st_off["pipeline_batch"]["last_finished"]["auto_started_judge"] is False
    assert not any(stp == "judge" for _, stp, _ in proc_log)
    assert http_calls == [], f"Khi tắt allow_pro_judge_backfill tuyệt đối không được gọi Pro chấm G-Eval: {http_calls}"

    r_jb_off = tc.post("/api/batch/judge-start", json={"stems": ["P1", "OLD1"], "mock": False}).get_json()
    assert r_jb_off["ok"] is False
    assert "Cho TK Pro chấm bù G-Eval" in r_jb_off["message"]
    assert http_calls == []

    _write_st("SINGLE1", status=STATUS_DRAFT, has_judge=False)
    r_single_off = tc.post("/api/file/SINGLE1/rerun", json={"step": "judge", "async": False, "mock": False})
    assert r_single_off.status_code != 200 or not r_single_off.get_json().get("ok")
    assert http_calls == [], "Chấm tay đơn lẻ khi tắt tùy chọn cũng chỉ dùng TK Chuyên Chấm G-Eval"

    # Kiểm chứng API bật/tắt nóng POST /api/provider/proxy-judge-pro-backfill (lưu config.local.yaml, chạy cả khi batch bận)
    import yaml
    monkeypatch.setattr("tomtat.services.provider_service._is_batch_busy", lambda _m: True)
    r_tog_bad = tc.post("/api/provider/proxy-judge-pro-backfill", json={})
    assert r_tog_bad.status_code == 400
    r_tog_on = tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": True})
    assert r_tog_on.status_code == 200
    tog_body = r_tog_on.get_json()
    assert tog_body["ok"] is True and tog_body["allow_pro_judge_backfill"] is True
    assert (yaml.safe_load((cfg.root / "config.local.yaml").read_text(encoding="utf-8")) or {}).get(
        "openai_compat", {}
    ).get("allow_pro_judge_backfill") is True
    monkeypatch.setattr("tomtat.services.provider_service._is_batch_busy", lambda _m: False)
    cfg["openai_compat"]["allow_pro_judge_backfill"] = True

    # 1. Tự động nối tiếp cuối đợt Chạy AI khi bật allow_pro_judge_backfill=True và TK Edu đang khóa
    #    -> chấm bù toàn cụm (P1, P2, OLD1; bỏ qua SUSP1)
    _seed_scenario_1()
    _reset_sync(enable_gates=False)
    r_start = tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()
    assert r_start["ok"] is True
    st_end = _wait_all_idle(tc, timeout=10.0)
    assert st_end["active"] is False
    assert st_end["pipeline_batch"]["last_finished"]["auto_started_judge"] is True
    assert st_end["pipeline_batch"]["last_finished"]["auto_judge_count"] == 3
    judged_stems = {s for s, stp, in_all in proc_log if stp == "judge" and in_all}
    assert judged_stems == {"P1", "P2", "OLD1"}, f"Phải tự động chấm bù đủ P1, P2, OLD1 (bỏ qua SUSP1): {proc_log}"
    assert "SUSP1" not in judged_stems
    # Mọi lượt judge đều chạy trên Pro với model chính deeper-analysis mức high (0 lượt chạm Edu bị khóa)
    assert len(http_calls) == 3
    assert all(ep in (pro1, pro2) and m == "gemini-deeper-analysis" and eff == "high" for ep, m, eff, _ in http_calls)
    for s_ok in ("P1", "P2", "OLD1"):
        fs_ok = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{s_ok}.docx").load_state()
        assert fs_ok["judge"] is not None and fs_ok["judge"]["model_used"] == "gemini-deeper-analysis"

    # 2a. Guard: judge.enabled=False -> KHÔNG tự động chấm bù cuối batch
    _seed_scenario_1()
    _reset_sync(enable_gates=False)
    cfg["judge"]["enabled"] = False
    assert tc.post("/api/batch/start", json={"stems": ["P1"], "mock": False}).get_json()["ok"] is True
    st_no_j = _wait_all_idle(tc)
    assert st_no_j["pipeline_batch"]["last_finished"]["auto_started_judge"] is False
    assert not any(stp == "judge" for _, stp, _ in proc_log)
    cfg["judge"]["enabled"] = True

    # 2b. Guard: Không có TK judge_only -> KHÔNG tự động chấm bù cuối batch
    _seed_scenario_1()
    _reset_sync(enable_gates=False)
    cfg["openai_compat"]["endpoint_policies"] = {}
    cli.sync_config(cfg)
    assert tc.post("/api/batch/start", json={"stems": ["P1"], "mock": False}).get_json()["ok"] is True
    st_non_ex = _wait_all_idle(tc)
    assert st_non_ex["pipeline_batch"]["last_finished"]["auto_started_judge"] is False
    assert not any(stp == "judge" for _, stp, _ in proc_log)
    cfg["openai_compat"]["endpoint_policies"] = {edu5: {"role": "judge_only", "label": "TK Edu"}}
    cli.sync_config(cfg)

    # 3. Thu hồi & mở rộng động theo tỷ lệ (BUG-140 / BUG-143):
    #    đang chấm bù G-Eval toàn cụm trên 2 Pro (J1..J4, Edu khóa):
    #    - 3a. Thêm 1 bài mới (P_NEW) -> demand=1, surplus=1: thu hồi đúng 1 Pro cho P_NEW (J1 -> P_NEW),
    #          1 Pro rảnh còn lại TIẾP TỤC chấm G-Eval (J2 -> J3), J4 chờ (judge_cap=1).
    #    - 3b. Thêm thêm 1 bài mới (P1) -> demand=2, surplus=0: thu hồi cả 2 Pro (J3 -> P1),
    #          J4 tạm chờ ở waiting_pipeline_done; xong bài mới -> 2 Pro mở lại chấm nốt J4 + P_NEW + P1!
    for s in stems_all:
        _write_st(s, status=STATUS_DRAFT, has_judge=True)
    for js in ("J1", "J2", "J3", "J4"):
        _write_st(js, status=STATUS_DRAFT, has_judge=False)
    _write_st("P_NEW", status=STATUS_PENDING, has_judge=False)
    _write_st("P1", status=STATUS_PENDING, has_judge=False)
    _reset_sync(enable_gates=True)
    rj_all = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2", "J3", "J4"], "mock": False}).get_json()
    assert rj_all["ok"] is True and rj_all["concurrency"] == 2 and rj_all["all_accounts"] is True
    assert entered["J1"].wait(timeout=3.0) and entered["J2"].wait(timeout=3.0)
    assert tc.post("/api/batch/start", json={"stems": ["P_NEW"], "mock": False}).get_json()["ok"] is True
    gates["J1"].set()
    assert entered["P_NEW"].wait(timeout=3.0), "P_NEW phải lập tức thu hồi 1 slot Pro vừa trống từ J1"
    gates["J2"].set()
    assert entered["J3"].wait(timeout=3.0), "1 TK Pro rảnh còn lại (surplus=2-1=1) phải tiếp tục chấm J3"
    _time.sleep(0.12)
    assert not entered["J4"].is_set(), "Chỉ còn 1 Pro dư rảnh (judge_cap=1) nên J4 phải chờ"
    # Nạp thêm P1 -> demand=2 trên 2 Pro (surplus=0) -> thu hồi trọn 2 Pro, J4 chuyển waiting_pipeline_done
    assert tc.post("/api/batch/start", json={"stems": ["P1"], "mock": False}).get_json()["ok"] is True
    gates["J3"].set()
    assert entered["P1"].wait(timeout=3.0), "P1 phải thu hồi slot Pro thứ 2 vừa trống từ J3"
    _time.sleep(0.12)
    assert not entered["J4"].is_set(), "Khi cả 2/2 Pro đang chạy bài chính (surplus=0), KHÔNG được giao J4"
    assert tc.get("/api/batch/status").get_json()["judge_batch"]["waiting_state"] == "waiting_pipeline_done"
    # Thả P_NEW & P1 -> 2 Pro lập tức mở lại chấm nốt J4, P_NEW, P1!
    gates["P_NEW"].set()
    gates["P1"].set()
    assert entered["J4"].wait(timeout=3.0)
    gates["J4"].set()
    _wait_all_idle(tc, timeout=10.0)
    done_judges = {s for s, stp, _ in proc_log if stp == "judge"}
    assert {"J1", "J2", "J3", "J4", "P_NEW", "P1"}.issubset(done_judges)

    # 4. Bấm 🎯 G-Eval khi ▶ Chạy AI đang chạy và TK Edu bị khóa:
    #    - Khi 2/2 Pro đều bận (P1, P2; surplus=0) -> xếp chờ (queued_after_pipeline=True), không báo lỗi.
    #    - Ngay khi P1 xong còn 1 bài P2 (surplus=1) -> 1 Pro vừa rảnh lập tức nhảy vào chấm J1 song song!
    for s in stems_all:
        _write_st(s, status=STATUS_DRAFT, has_judge=True)
    _write_st("P1", status=STATUS_PENDING, has_judge=False)
    _write_st("P2", status=STATUS_PENDING, has_judge=False)
    _write_st("J1", status=STATUS_DRAFT, has_judge=False)
    _reset_sync(enable_gates=True)
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    assert entered["P1"].wait(timeout=3.0) and entered["P2"].wait(timeout=3.0)
    r_q = tc.post("/api/batch/judge-start", json={"stems": ["J1"], "mock": False}).get_json()
    assert r_q["ok"] is True and r_q["queued_after_pipeline"] is True
    _time.sleep(0.12)
    assert not entered["J1"].is_set()
    gates["P1"].set()
    assert entered["J1"].wait(timeout=3.0), "Vừa xong P1 (còn 1/2 Pro rảnh) -> J1 phải tự chạy ngay song song P2"
    gates["J1"].set()
    gates["P2"].set()
    _wait_all_idle(tc, timeout=10.0)

    # 5. Bấm tay nút đơn lẻ "AI: Chấm G-Eval" khi TK Edu bị khóa (cả lúc rảnh lẫn lúc ▶ Chạy AI đang chạy)
    for s in stems_all:
        _write_st(s, status=STATUS_DRAFT, has_judge=True)
    _write_st("SINGLE1", status=STATUS_DRAFT, has_judge=False)
    _reset_sync(enable_gates=False)
    r_single_idle = tc.post("/api/file/SINGLE1/rerun", json={"step": "judge", "async": False, "mock": False})
    assert r_single_idle.status_code == 200
    assert r_single_idle.get_json()["ok"] is True
    assert http_calls[-1][0] in (pro1, pro2) and http_calls[-1][1:3] == ("gemini-deeper-analysis", "high")

    # Lúc ▶ Chạy AI đang chạy (chiếm 1/2 Pro) và Edu khóa -> bấm tay SINGLE1 vẫn chạy ngay trên Pro còn lại!
    _write_st("P1", status=STATUS_PENDING, has_judge=False)
    _write_st("SINGLE1", status=STATUS_DRAFT, has_judge=False)
    _reset_sync(enable_gates=True)
    assert tc.post("/api/batch/start", json={"stems": ["P1"], "mock": False}).get_json()["ok"] is True
    assert entered["P1"].wait(timeout=3.0)
    gates["SINGLE1"].set()
    r_single_busy = tc.post("/api/file/SINGLE1/rerun", json={"step": "judge", "async": False, "mock": False})
    assert r_single_busy.status_code == 200
    assert r_single_busy.get_json()["ok"] is True
    assert http_calls[-1][0] in (pro1, pro2) and http_calls[-1][1:3] == ("gemini-deeper-analysis", "high")
    gates["P1"].set()
    _wait_all_idle(tc, timeout=10.0)

    # 6. Hợp đồng chính sách & Web UI (BUG-140 / BUG-141)
    summary_vi = format_policy_summary_vi({"role": "judge_only", "allowed_steps": ["judge"], "exclusive_for_allowed_steps": True})
    assert "TK Pro" in summary_vi and "tùy chọn" in summary_vi
    presets = list_policy_presets_meta("gemini-deeper-analysis", ["gemini-everyday-help"], judge_model="gemini-everyday-help")
    assert [p["role"] for p in presets] == ["full", "judge_only"]
    p_judge = next(p for p in presets if p["role"] == "judge_only")
    assert "gemini-deeper-analysis" in p_judge["description"]
    assert "Cho TK Pro chấm bù G-Eval" in p_judge["description"]
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="chk-pro-judge-backfill"' in html
    assert 'id="wrap-pro-judge-backfill"' in html
    assert 'id="proxy-pro-judge-badge"' in html
    assert "/api/provider/proxy-judge-pro-backfill" in prov_js
    assert "chk-proxy-pro-judge-backfill" in prov_js
    assert "toggleProJudgeBackfill" in prov_js and "toggleProJudgeBackfill" in app_js
    assert "syncProJudgeBackfillUI" in prov_js and "syncProJudgeBackfillUI" in batch_js
    assert "extract_helper" not in prov_js and "fallback_all" not in prov_js
    assert "auto_started_judge" in batch_js and "all_accounts" in batch_js and "toàn cụm" in batch_js


def test_bug_142_disjoint_judge_only_defers_inline_judge_prevents_pro_slot_starvation_and_runs_parallel_consumer(
    tmp_path: Path, monkeypatch
):
    """BUG-142: Tái hiện lỗi 5 luồng (4 Pro + 1 Edu `judge_only`) bị cả 4 TK Pro ngồi `(rảnh)` vì 5/5 luồng
    ôm chặt bước Chấm G-Eval chờ 1 TK Edu — và kiểm chứng cơ chế tách pha Producer/Consumer bất đồng bộ:
    1. Kịch bản chính (4 Pro + 1 Edu mở, `allow_pro_judge_backfill=False`, `process_file` thật):
       - Chạy 6 file `F1..F6`, giữ chậm `TK#5 Edu` ở bài đầu tiên đang chấm G-Eval:
       - Toàn bộ 4 TK Pro KHÔNG BAO GIỜ bị chặn — chạy liên tục tạo nháp xong sạch cả 6/6 file (`STATUS_DRAFT`)
         trong lúc `TK#5 Edu` vẫn đang chấm bài #1!
       - `pipeline` giữ tối đa 4 luồng Pro (`non_judge_cap`), không bao giờ thả luồng thứ 5 vô ích chiếm slot Edu.
       - Tự động bật làn `🎯 Chấm G-Eval` song song (`auto_triggered=True`), thả `TK#5` ra thì Edu chấm nốt
         cả 6/6 file (`judge.average == 5.0`), 0 lượt gọi Pro cho `judge`.
    2. Khi bật `allow_pro_judge_backfill=True`: trong lúc tạo nháp Pro không chấm `judge`, ngay khi 4 Pro tạo
       nháp xong hết 4/4 file thì 4 Pro tự động nhảy sang phụ `TK#5` chấm nốt hàng đợi bằng `gemini-deeper-analysis`.
    3. `waiting_next_draft`: khi Edu chấm xong bài #1 nhanh hơn Pro tạo nháp bài #2, làn G-Eval giữ nguyên phiên
       chờ (`waiting_state == 'waiting_next_draft'`, không tắt bật lặp lại spam toast) rồi chấm nối bài #2.
    4. `POST /api/batch/judge-stop` giữa đợt: dừng riêng làn G-Eval, các bài còn lại của `pipeline` vẫn tạo nháp
       đầy đủ trên Pro mà không tự bật lại G-Eval.
    5. Rerun đơn lẻ (`step='all'`) KHÔNG hoãn G-Eval — vẫn chạy đầy đủ cả chấm G-Eval trong 1 lần bấm.
    6. Hợp đồng Web UI (`batch.js` xử lý `waiting_next_draft` và `auto_triggered`)."""
    import threading
    import time as _time
    from tomtat.llm import OpenAICompatClient
    from tomtat.state import FileWorkspace, STATUS_DRAFT, STATUS_PENDING
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b142", monkeypatch)
    sample_bytes = seed_docx.read_bytes()
    seed_docx.unlink(missing_ok=True)

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    pro3 = "http://127.0.0.1:4983/openai/v1"
    pro4 = "http://127.0.0.1:4984/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    pro_urls = {pro1, pro2, pro3, pro4}

    cfg["llm"] = {"provider": "openai_compat"}
    cfg["combine_label_extract"] = True
    cfg["max_workers"] = 3
    cfg["workers"] = 3
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, pro3, pro4, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": ["gemini-everyday-help"],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "reasoning_effort": {"label_extract": "medium", "abstract": "medium", "judge": "high"},
        "reasoning_effort_by_model": {
            "gemini-deeper-analysis": {"label_extract": "medium", "abstract": "medium"},
            "gemini-everyday-help": {"judge": "high"},
        },
        "strict_model": True,
        "require_reasoning": False,
        "min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "backoff_base_s": 0.0,
        "backoff_max_s": 0.0,
        "max_retries": 0,
        "max_workers": 5,
        "allow_pro_judge_backfill": False,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    all_stems = ("M90001", "M90002", "M90003", "M90004", "M90005", "M90006")
    for s in all_stems:
        (cfg.input_dir / f"{s}.docx").write_bytes(sample_bytes)

    def _clear_work(stems_to_clear):
        import shutil as _sh
        for s in stems_to_clear:
            wdir = cfg.work_dir / s
            if wdir.exists():
                _sh.rmtree(wdir, ignore_errors=True)

    # Tạo sẵn 1 bộ JSON hợp lệ (label_extract, abstract) từ chính sample docx bằng MockClient để fake_http_post trả về chuẩn 100%
    from tomtat.pipeline import process_file as _real_process_file

    mock_ref = MockClient(cfg)
    _clear_work(("M90001",))
    seed_prev_j = cfg["judge"]["enabled"]
    cfg["judge"]["enabled"] = False
    _real_process_file(cfg.input_dir / "M90001.docx", cfg, mock_ref, force=True, restart=True)
    cfg["judge"]["enabled"] = seed_prev_j
    seed_st = FileWorkspace(cfg.work_dir, cfg.input_dir / "M90001.docx").load_state()
    assert seed_st["status"] == STATUS_DRAFT, f"Seed docx phải đạt STATUS_DRAFT: {seed_st}"
    seed_sels = [
        {"doc": int(k), "ids": list(v)}
        for k, v in ((seed_st.get("extract") or {}).get("selections") or {}).items()
    ]
    le_json_valid = json.dumps(
        {
            "label": (seed_st.get("label") or {}).get("value") or "chính luận",
            "per_doc": (seed_st.get("label") or {}).get("per_doc") or [{"doc": 1, "label": "chính luận", "reason": "ok"}],
            "confidence": "cao",
            "reason": "ok",
            "selections": seed_sels,
            "note": "ok",
        },
        ensure_ascii=False,
    )
    abs_json_valid = json.dumps(
        {
            "abstract": (seed_st.get("abstract") or {}).get("text") or "Tóm tắt chuẩn.",
            "note": "ok",
        },
        ensure_ascii=False,
    )
    judge_json_valid = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Đạt chuẩn tốt",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        },
        ensure_ascii=False,
    )

    cli = OpenAICompatClient(cfg)
    call_log: list[tuple[str, str, str, str]] = []  # (ep_url, step_kind, model, active_stem)
    call_lock = threading.Lock()
    edu_first_entered = threading.Event()
    edu_gate = threading.Event()
    pro_hold_stems: dict[str, threading.Event] = {}
    pro_entered_stems: dict[str, threading.Event] = {}
    edu_judge_done_count = {"n": 0}
    edu_first_done = threading.Event()

    def _detect_step_and_reply(payload: dict) -> tuple[str, str]:
        content = str(((payload.get("messages") or [{}])[-1]).get("content") or "")
        tail = content.rsplit("ĐỊNH DẠNG ĐẦU RA JSON", 1)[-1]
        if '"relevance"' in tail and '"coherence"' in tail:
            return "judge", judge_json_valid
        if '"selections"' in tail:
            return "label_extract", le_json_valid
        return "abstract", abs_json_valid

    def fake_http_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        ep_obj = next((e for e in cli._endpoints if e.base_url == ep_u), None)
        cur_stem = str(getattr(ep_obj, "active_stem", "") or "")
        step_k, content_str = _detect_step_and_reply(payload)
        with call_lock:
            call_log.append((ep_u, step_k, m, cur_stem))
        if step_k == "judge" and ep_u == edu5:
            if not edu_first_entered.is_set():
                edu_first_entered.set()
            edu_gate.wait(timeout=8.0)
            edu_judge_done_count["n"] += 1
            if edu_judge_done_count["n"] >= 1:
                edu_first_done.set()
        elif step_k == "abstract" and cur_stem in pro_hold_stems:
            if cur_stem in pro_entered_stems:
                pro_entered_stems[cur_stem].set()
            pro_hold_stems[cur_stem].wait(timeout=8.0)
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": content_str, "reasoning_content": "Real thinking trace"}}],
            },
        )

    cli._http_post = fake_http_post  # type: ignore[method-assign]
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    def _wait_idle(timeout: float = 12.0) -> dict:
        dl = _time.time() + timeout
        st_out: dict = {}
        while _time.time() < dl:
            st_out = tc.get("/api/batch/status").get_json()
            if not st_out["active"] and not st_out["all_running"] and not st_out["queued_rerun_stems"]:
                return st_out
            _time.sleep(0.02)
        return st_out

    # --- 1. Kịch bản chính: TK#5 Edu chậm (giữ gate), 4 TK Pro PHẢI tạo nháp xong sạch cả 6/6 file không hề kẹt ---
    _clear_work(all_stems)
    call_log.clear()
    edu_first_entered.clear()
    edu_gate.clear()
    r1 = tc.post("/api/batch/start", json={"stems": list(all_stems), "mock": False}).get_json()
    assert r1["ok"] is True

    # Chờ TK#5 Edu bắt đầu chấm bài đầu tiên và 4 TK Pro chạy xong sạch 6/6 bản nháp TRONG LÚC Edu vẫn bị giữ gate!
    assert edu_first_entered.wait(timeout=8.0), "Làn G-Eval song song phải tự khởi chạy trên TK#5 Edu ngay khi bài nháp đầu tiên xong"
    dl_pipe = _time.time() + 10.0
    max_pipe_running = 0
    while _time.time() < dl_pipe:
        st_mid = tc.get("/api/batch/status").get_json()
        max_pipe_running = max(max_pipe_running, len(st_mid.get("running") or []) if st_mid.get("pipeline_active") else 0)
        if not st_mid["pipeline_active"]:
            break
        _time.sleep(0.02)
    assert st_mid["pipeline_active"] is False, (
        f"4 TK Pro PHẢI tạo nháp xong hết 6/6 file dù TK#5 Edu vẫn đang chấm bài #1! status={st_mid}"
    )
    assert max_pipe_running <= 4, f"Pipeline chỉ được chạy tối đa 4 luồng Pro (chừa slot cho Edu), thực tế={max_pipe_running}"
    assert st_mid["active"] is True and st_mid["judge_active"] is True
    assert st_mid["pipeline_batch"]["last_finished"]["done_count"] == 6
    # Tất cả 6 file đã đạt STATUS_DRAFT trên đĩa
    for s in all_stems:
        fs = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{s}.docx").load_state()
        assert fs["status"] == STATUS_DRAFT, f"{s} phải đã chốt Đã có nháp"

    # Thả TK#5 Edu -> Edu chấm nốt cả 6/6 bài, 0 lượt gọi Pro cho judge (vì allow_pro_judge_backfill=False)
    edu_gate.set()
    st_end1 = _wait_idle()
    assert not st_end1["active"]
    assert st_end1["judge_batch"]["last_finished"]["done_count"] == 6
    judge_calls_1 = [(ep, m) for ep, stp, m, _ in call_log if stp == "judge"]
    assert len(judge_calls_1) == 6
    assert all(ep == edu5 for ep, _ in judge_calls_1), f"Khi tắt allow_pro_judge_backfill, 0 lượt Pro được chấm judge: {judge_calls_1}"
    for s in all_stems:
        fs = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{s}.docx").load_state()
        assert fs["judge"] is not None and fs["judge"]["average"] == 5.0

    # --- 2. Bật allow_pro_judge_backfill=True: trong lúc tạo nháp 0 Pro chấm judge; xong 4/4 nháp -> Pro nhảy vào phụ chấm ---
    _clear_work(("M90001", "M90002", "M90003", "M90004"))
    call_log.clear()
    edu_first_entered.clear()
    edu_gate.clear()
    cfg["openai_compat"]["allow_pro_judge_backfill"] = True
    r2 = tc.post("/api/batch/start", json={"stems": ["M90001", "M90002", "M90003", "M90004"], "mock": False}).get_json()
    assert r2["ok"] is True
    assert edu_first_entered.wait(timeout=8.0)
    # Chờ pipeline xong hết 4/4 trong lúc Edu vẫn bị giữ gate -> 3 bài còn lại PHẢI được Pro tự chấm bằng deeper-analysis!
    dl_pro_j = _time.time() + 10.0
    while _time.time() < dl_pro_j:
        with call_lock:
            pro_judges_now = [c for c in call_log if c[1] == "judge" and c[0] in pro_urls]
        if len(pro_judges_now) >= 3:
            break
        _time.sleep(0.02)
    assert len(pro_judges_now) == 3, f"3 bài còn lại phải được TK Pro nhảy vào chấm ngay sau khi xong nháp: {call_log}"
    assert all(m == "gemini-deeper-analysis" for _, _, m, _ in pro_judges_now)
    edu_gate.set()
    st_end2 = _wait_idle()
    assert not st_end2["active"]
    for s in ("M90001", "M90002", "M90003", "M90004"):
        fs = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{s}.docx").load_state()
        assert fs["judge"] is not None and fs["judge"]["average"] == 5.0
    cfg["openai_compat"]["allow_pro_judge_backfill"] = False

    # --- 3. waiting_next_draft: Edu chấm xong M90001 nhanh hơn Pro làm M90002 -> giữ nguyên phiên chờ, nối tiếp M90002 ---
    _clear_work(("M90001", "M90002"))
    call_log.clear()
    edu_first_entered.clear()
    edu_first_done.clear()
    edu_judge_done_count["n"] = 0
    edu_gate.set()
    pro_hold_stems.clear()
    pro_entered_stems.clear()
    pro_hold_stems["M90002"] = threading.Event()
    pro_entered_stems["M90002"] = threading.Event()
    assert tc.post("/api/batch/start", json={"stems": ["M90001", "M90002"], "mock": False}).get_json()["ok"] is True
    assert pro_entered_stems["M90002"].wait(timeout=6.0)
    assert edu_first_done.wait(timeout=6.0)
    dl_wait_nd = _time.time() + 4.0
    saw_waiting_next = False
    while _time.time() < dl_wait_nd:
        st_w = tc.get("/api/batch/status").get_json()
        if st_w["judge_active"] and st_w["judge_batch"]["waiting_state"] == "waiting_next_draft":
            saw_waiting_next = True
            break
        _time.sleep(0.02)
    assert saw_waiting_next, f"Làn G-Eval theo pipeline phải chuyển sang waiting_next_draft thay vì tắt sớm: {st_w}"
    pro_hold_stems["M90002"].set()
    pro_hold_stems.clear()
    st_end3 = _wait_idle()
    assert not st_end3["active"]
    assert st_end3["judge_batch"]["last_finished"]["done_count"] == 2
    assert st_end3["judge_batch"]["last_finished"]["total"] == 2

    # --- 4. stop_judge giữa đợt -> dừng riêng G-Eval, bài còn lại của pipeline vẫn tạo nháp sạch và không tự bật lại G-Eval ---
    _clear_work(("M90001", "M90002"))
    call_log.clear()
    edu_first_entered.clear()
    edu_gate.clear()
    pro_hold_stems["M90002"] = threading.Event()
    pro_entered_stems["M90002"] = threading.Event()
    assert tc.post("/api/batch/start", json={"stems": ["M90001", "M90002"], "mock": False}).get_json()["ok"] is True
    assert edu_first_entered.wait(timeout=6.0)
    assert pro_entered_stems["M90002"].wait(timeout=6.0)
    assert tc.post("/api/batch/judge-stop").get_json()["ok"] is True
    edu_gate.set()
    dl_jstop = _time.time() + 4.0
    while _time.time() < dl_jstop:
        if not tc.get("/api/batch/status").get_json()["judge_active"]:
            break
        _time.sleep(0.02)
    assert tc.get("/api/batch/status").get_json()["judge_active"] is False
    pro_hold_stems["M90002"].set()
    pro_hold_stems.clear()
    st_end4 = _wait_idle()
    assert not st_end4["active"]
    fs_f2 = FileWorkspace(cfg.work_dir, cfg.input_dir / "M90002.docx").load_state()
    assert fs_f2["status"] == STATUS_DRAFT and fs_f2["judge"] is None

    # --- 5. Rerun đơn lẻ (step='all') KHÔNG hoãn G-Eval -> chạy trọn cả chấm G-Eval trên Edu ---
    _clear_work(("M90001",))
    call_log.clear()
    edu_gate.set()
    r_single = tc.post("/api/file/M90001/rerun", json={"step": "all", "async": False, "mock": False})
    assert r_single.status_code == 200
    assert r_single.get_json()["ok"] is True
    fs_s = FileWorkspace(cfg.work_dir, cfg.input_dir / "M90001.docx").load_state()
    assert fs_s["judge"] is not None and fs_s["judge"]["average"] == 5.0

    # --- 6. Hợp đồng Web UI ---
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    assert "waiting_next_draft" in batch_js and "Chờ bài nháp tiếp theo" in batch_js
    assert "jb.auto_triggered" in batch_js


def test_bug_143_tail_end_idle_pro_harvesting_proportional_reclamation_and_live_toggle(
    tmp_path: Path, monkeypatch
):
    """BUG-143: Co giãn linh hoạt các TK Pro dư rảnh để phụ chấm G-Eval ở khúc cuối đợt Chạy AI
    và thu hồi theo tỷ lệ khi có bài mới/chạy lại (`surplus = max(0, non_judge_endpoints - demand)`):
    1. Kịch bản 4 Pro + 1 Edu KHÓA (`allow_pro_judge_backfill=True`):
       - Giữa đợt (`demand=4`, `surplus=0`): 0 TK Pro chấm G-Eval.
       - Khúc cuối còn 2 bài chạy (`demand=2`, `surplus=2`): 2 TK Pro rảnh lập tức tự khởi chạy chấm G-Eval song song
         (`4/4` Pro bận: 2 tạo nháp + 2 chấm G-Eval bằng `gemini-deeper-analysis` mức `high`).
       - Còn 1 bài chạy (`demand=1`, `surplus=3`): TK Pro thứ 3 lập tức nhảy vào phụ chấm (`3` chấm + `1` nháp = `4/4`).
       - Xong hết bài chính (`demand=0`): cả 4 TK Pro hoàn tất nốt toàn bộ hàng đợi.
    2. Thu hồi theo tỷ lệ trên 4 Pro (Edu khóa):
       - Đang chấm G-Eval 4/4 Pro -> thêm 1 bài mới `NEW1` (`demand=1`) -> chỉ thu hồi đúng 1 Pro, 3 Pro còn lại
         TIẾP TỤC chấm G-Eval (`judge_cap=3`).
       - Bấm chạy lại đơn lẻ 1 file `RERUN1` (`step="from_abstract"`) -> chỉ thu hồi thêm 1 Pro, 2 Pro còn lại
         TIẾP TỤC chấm (`judge_cap=2`).
       - Thêm tiếp bài chính đủ `demand=4` (`surplus=0`) -> thu hồi trọn 4/4 Pro, làn chấm bù sang `waiting_pipeline_done`.
    3. 4 Pro + 1 Edu MỞ ở khúc cuối (`demand=2`, `surplus=2`):
       - 1 TK Edu + 2 TK Pro rảnh = 3 luồng chấm G-Eval song song cùng 2 luồng Pro tạo nháp = `5/5` toàn cụm.
    4. Bật nóng `☑` giữa khúc cuối khi Edu khóa (`allow_pro_judge_backfill`: False -> True):
       - 2 TK Pro đang rảnh lập tức tự đánh thức và bắt đầu chấm G-Eval mà không phải đợi xong bài cuối.
    5. Biên opt-in (`allow_pro_judge_backfill=False`):
       - Khúc cuối dù 2/4 TK Pro ngồi rảnh cũng tuyệt đối 0 lượt Pro chấm G-Eval.
    6. Trần thủ công nhỏ (`concurrency=2` trên 4 Pro):
       - `demand=1` -> `reserved_nj=1`, `judge_cap=1` (`1+1=2 <= allowed`); `demand=2` -> `judge_cap=0` (`waiting_pipeline_done`),
         tuyệt đối không bỏ đói bài chính.
    7. Hợp đồng Web UI (`index.html`, `batch.js`, `provider.js`)."""
    import threading
    import time as _time
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.llm import OpenAICompatClient, is_judge_all_accounts_context
    from tomtat.llm.openai_compat.locks import lock_proxy_account_on_disk, unlock_proxy_accounts_on_disk
    from tomtat.state import FileWorkspace, STATUS_DRAFT, STATUS_PENDING
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b143", monkeypatch)
    b143_root = tmp_path / "b143"
    (b143_root / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    cfg.root = b143_root
    monkeypatch.undo()  # khôi phục cfg.reload thật trên thư mục cách ly b143_root
    sample_bytes = seed_docx.read_bytes()
    seed_docx.unlink(missing_ok=True)

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    pro3 = "http://127.0.0.1:4983/openai/v1"
    pro4 = "http://127.0.0.1:4984/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    pro_urls = {pro1, pro2, pro3, pro4}

    cfg["llm"] = {"provider": "openai_compat"}
    cfg["max_workers"] = 5
    cfg["workers"] = 5
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    cfg["openai_compat"] = {
        "base_url": pro1,
        "base_urls": [pro1, pro2, pro3, pro4, edu5],
        "api_key": "dummy",
        "model": "gemini-deeper-analysis",
        "fallback_models": ["gemini-everyday-help"],
        "model_by_step": {"judge": "gemini-everyday-help"},
        "reasoning_effort": {"label_extract": "high", "abstract": "high", "judge": "high"},
        "reasoning_effort_by_model": {
            "gemini-deeper-analysis": {"label_extract": "high", "abstract": "high", "judge": "high"},
            "gemini-everyday-help": {"judge": "high"},
        },
        "min_interval_s": 0.0,
        "global_min_interval_s": 0.0,
        "jitter_s": [0.0, 0.0],
        "max_workers": 5,
        "strict_model": True,
        "require_reasoning": True,
        "allow_pro_judge_backfill": True,
        "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
    }
    from tomtat.config import save_local_config_override
    save_local_config_override(
        cfg.root,
        {
            "llm": dict(cfg["llm"]),
            "max_workers": 5,
            "workers": 5,
            "judge": dict(cfg["judge"]),
            "openai_compat": dict(cfg["openai_compat"]),
        },
    )
    cfg.reload()
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.batch_service._cfg_mod.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.client_service._cfg_mod.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.provider_service._cfg_mod.get_api_keys", lambda: [])

    lock_proxy_account_on_disk(cfg, edu5, note="TK Edu khóa hạ cấp")

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body, ensure_ascii=False)

        def json(self):
            return self._body

    cli = OpenAICompatClient(cfg)
    http_calls: list[tuple[str, str, str, str]] = []
    http_lock = threading.Lock()
    judge_json_ok = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Đạt tốt",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        },
        ensure_ascii=False,
    )

    def fake_http_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        usr = str((payload.get("messages") or [{}])[-1].get("content") or "")
        with http_lock:
            http_calls.append((ep_u, m, eff, usr))
        if usr.startswith("JUDGE:"):
            j_stem = usr.split("JUDGE:", 1)[1].splitlines()[0].strip()
            if not auto_release_judge["on"] and j_stem in judge_gates:
                judge_gates[j_stem].wait(timeout=8.0)
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": judge_json_ok, "reasoning_content": "Thinking ok"}}],
            },
        )

    cli._http_post = fake_http_post  # type: ignore[method-assign]

    stems_all = (
        "P1", "P2", "P3", "P4", "NEW1", "RERUN1",
        "D1", "D2", "D3", "D4", "D5", "D6",
        "J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8",
    )
    for s in stems_all:
        (cfg.input_dir / f"{s}.docx").write_bytes(sample_bytes)

    def _write_st(stem: str, *, status: str, has_judge: bool):
        ws = FileWorkspace(cfg.work_dir, cfg.input_dir / f"{stem}.docx")
        ws.save_state({
            "source_path": str(cfg.input_dir / f"{stem}.docx"),
            "status": status,
            "label": {"value": "khoa học"},
            "extract": {"text": "Nội dung trích chọn hợp lệ.", "words": 5},
            "abstract": {"text": "Bản biên soạn hợp lệ.", "words": 4} if status == STATUS_DRAFT else {"text": "", "words": 0},
            "checks": {"ok": True, "n_errors": 0, "issues": []},
            "judge": {"average": 4.9} if has_judge else None,
            "stale_steps": [] if status == STATUS_DRAFT else ["abstract", "judge"],
            "is_suspicious": False,
            "suspicious_decision": None,
        })

    def _reset_all_done():
        for s in stems_all:
            _write_st(s, status=STATUS_DRAFT, has_judge=True)

    pipe_entered: dict[str, threading.Event] = {}
    pipe_gates: dict[str, threading.Event] = {}
    judge_entered: dict[str, threading.Event] = {}
    judge_gates: dict[str, threading.Event] = {}
    active_judge_set: set[str] = set()
    active_pipe_set: set[str] = set()
    proc_log: list[tuple[str, str, bool]] = []
    proc_lock = threading.Lock()
    auto_release_judge = {"on": False}

    def _reset_sync(*, release_judge_immediately: bool = False):
        proc_log.clear()
        http_calls.clear()
        active_judge_set.clear()
        active_pipe_set.clear()
        auto_release_judge["on"] = release_judge_immediately
        for s in stems_all:
            pipe_entered[s] = threading.Event()
            pipe_gates[s] = threading.Event()
            judge_entered[s] = threading.Event()
            judge_gates[s] = threading.Event()
            if release_judge_immediately:
                judge_gates[s].set()

    def _wait_idle(tc_cli, timeout: float = 10.0) -> dict:
        dl = _time.time() + timeout
        out: dict = {}
        while _time.time() < dl:
            out = tc_cli.get("/api/batch/status").get_json()
            if not out["active"] and not out["all_running"] and not out["queued_rerun_stems"]:
                return out
            _time.sleep(0.02)
        return out

    def _wait_judge_running_count(expected_min: int, timeout: float = 4.0) -> list[str]:
        dl = _time.time() + timeout
        while _time.time() < dl:
            with proc_lock:
                cur = sorted(active_judge_set)
            if len(cur) >= expected_min:
                return cur
            _time.sleep(0.02)
        with proc_lock:
            return sorted(active_judge_set)

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        only_step = kw.get("only_step") or "pipeline"
        in_all_ctx = is_judge_all_accounts_context()
        if only_step == "judge":
            with proc_lock:
                proc_log.append((stem, "judge", in_all_ctx))
                active_judge_set.add(stem)
            if stem in judge_entered:
                judge_entered[stem].set()
            try:
                from tomtat.prompts import JUDGE_SCHEMA

                res_j = client.generate_json("judge", "Sys", f"JUDGE:{stem}", JUDGE_SCHEMA)
                ws = FileWorkspace(cfg_.work_dir, docx_path)
                st = ws.load_state()
                st["judge"] = {"average": 5.0, "model_used": res_j.model}
                st["stale_steps"] = []
                ws.save_state(st)
                return {"skipped": False, "state": st}
            finally:
                with proc_lock:
                    active_judge_set.discard(stem)
        with proc_lock:
            proc_log.append((stem, only_step, in_all_ctx))
            active_pipe_set.add(stem)
        if stem in pipe_entered:
            pipe_entered[stem].set()
        try:
            if stem in pipe_gates:
                pipe_gates[stem].wait(timeout=8.0)
            ws = FileWorkspace(cfg_.work_dir, docx_path)
            st = ws.load_state()
            st["status"] = STATUS_DRAFT
            st["abstract"] = {"text": "Bản biên soạn mới.", "words": 4}
            st["checks"] = {"ok": True, "n_errors": 0, "issues": []}
            st["stale_steps"] = []
            st["judge"] = None
            ws.save_state(st)
            return {"skipped": False, "state": st, "judge_deferred": True}
        finally:
            with proc_lock:
                active_pipe_set.discard(stem)

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    # --- CASE 1: 4 Pro + 1 Edu KHÓA (allow_pro_judge_backfill=True) ---
    # Giữa đợt (4/4 Pro bận): 0 Pro chấm; còn 2 bài -> 2 Pro rảnh tự bật chấm; còn 1 bài -> 3 Pro chấm; xong -> 4 Pro chấm!
    _reset_all_done()
    for p in ("P1", "P2", "P3", "P4"):
        _write_st(p, status=STATUS_PENDING, has_judge=False)
    for d in ("D1", "D2", "D3", "D4", "D5", "D6"):
        _write_st(d, status=STATUS_DRAFT, has_judge=False)
    _reset_sync()

    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2", "P3", "P4"], "mock": False}).get_json()["ok"] is True
    for p in ("P1", "P2", "P3", "P4"):
        assert pipe_entered[p].wait(timeout=3.0)
    _time.sleep(0.12)
    st_mid4 = tc.get("/api/batch/status").get_json()
    assert st_mid4["judge_active"] is False and len(active_judge_set) == 0, "4/4 Pro đang chạy bài chính -> 0 Pro chấm"

    # Xong P1 & P2 -> còn P3, P4 (demand=2, surplus=2) -> 2 TK Pro rảnh lập tức tự khởi chạy chấm G-Eval!
    pipe_gates["P1"].set()
    pipe_gates["P2"].set()
    cur_j2 = _wait_judge_running_count(2, timeout=4.0)
    assert len(cur_j2) == 2, f"Còn 2 bài chính trên 4 Pro (surplus=2) phải có đúng 2 Pro chấm G-Eval song song: {cur_j2}"
    _time.sleep(0.12)
    with proc_lock:
        assert len(active_judge_set) == 2, f"Không được vượt quá surplus=2 khi P3, P4 đang chạy: {active_judge_set}"
        assert active_pipe_set == {"P3", "P4"}
    st_tail2 = tc.get("/api/batch/status").get_json()
    assert st_tail2["pipeline_active"] is True and st_tail2["judge_active"] is True
    assert st_tail2["judge_batch"]["all_accounts"] is True

    # Xong P3 -> còn P4 (demand=1, surplus=3) -> TK Pro thứ 3 lập tức nhảy vào phụ chấm!
    pipe_gates["P3"].set()
    cur_j3 = _wait_judge_running_count(3, timeout=4.0)
    assert len(cur_j3) == 3, f"Còn 1 bài chính trên 4 Pro (surplus=3) phải mở rộng lên 3 Pro chấm song song: {cur_j3}"
    _time.sleep(0.10)
    with proc_lock:
        assert len(active_judge_set) == 3 and active_pipe_set == {"P4"}

    # Xong P4 -> cả 4 Pro hoàn tất toàn bộ 10 bài (P1..P4 + D1..D6)
    pipe_gates["P4"].set()
    cur_j4 = _wait_judge_running_count(4, timeout=4.0)
    assert len(cur_j4) == 4, f"Xong bài cuối (demand=0) phải mở rộng đủ 4/4 Pro: {cur_j4}"
    auto_release_judge["on"] = True
    for s in stems_all:
        judge_gates[s].set()
    st_c1 = _wait_idle(tc)
    assert not st_c1["active"]
    assert st_c1["pipeline_batch"]["last_finished"]["auto_started_judge"] is True
    judged_c1 = {s for s, stp, in_all in proc_log if stp == "judge" and in_all}
    assert judged_c1 == {"P1", "P2", "P3", "P4", "D1", "D2", "D3", "D4", "D5", "D6"}
    assert len(http_calls) == 10
    assert all(ep in pro_urls and m == "gemini-deeper-analysis" and eff == "high" for ep, m, eff, _ in http_calls)

    # --- CASE 2: Thu hồi theo tỷ lệ trên 4 Pro (Edu khóa) ---
    # 4 Pro đang chấm J1..J8 -> thêm 1 bài NEW1 (chỉ thu hồi 1 Pro, 3 Pro tiếp tục chấm)
    # -> bấm rerun 1 file RERUN1 (thu hồi thêm 1 Pro, 2 Pro tiếp tục chấm) -> thêm P1, P2 (demand=4, thu hồi hết 4/4 Pro)
    _reset_all_done()
    for js in ("J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8"):
        _write_st(js, status=STATUS_DRAFT, has_judge=False)
    for ps in ("NEW1", "P1", "P2"):
        _write_st(ps, status=STATUS_PENDING, has_judge=False)
    _write_st("RERUN1", status=STATUS_DRAFT, has_judge=True)
    _reset_sync()

    rj = tc.post("/api/batch/judge-start", json={"stems": ["J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8"], "mock": False}).get_json()
    assert rj["ok"] is True and rj["concurrency"] == 4 and rj["all_accounts"] is True
    for js in ("J1", "J2", "J3", "J4"):
        assert judge_entered[js].wait(timeout=3.0)

    # 2a. Thêm ĐÚNG 1 file NEW1 -> chỉ thu hồi 1 Pro (J1 -> NEW1), 3 Pro còn lại GIỮ NGUYÊN chấm G-Eval!
    assert tc.post("/api/batch/start", json={"stems": ["NEW1"], "mock": False}).get_json()["ok"] is True
    judge_gates["J1"].set()
    assert pipe_entered["NEW1"].wait(timeout=3.0), "NEW1 phải thu hồi ngay 1 slot Pro từ J1"
    judge_gates["J2"].set()
    assert judge_entered["J5"].wait(timeout=3.0), "3 TK Pro còn lại (surplus=4-1=3) PHẢI tiếp tục chấm J5!"
    _time.sleep(0.12)
    assert not judge_entered["J6"].is_set(), "judge_cap=3 -> không được mở luồng chấm thứ 4 khi NEW1 đang chạy"

    # 2b. Rerun đơn lẻ 1 file RERUN1 (step=from_abstract, async=True) -> demand=2, surplus=2 -> thu hồi thêm 1 Pro!
    r_rr = tc.post("/api/file/RERUN1/rerun", json={"step": "from_abstract", "async": True, "mock": False})
    assert r_rr.status_code == 202
    judge_gates["J3"].set()
    assert pipe_entered["RERUN1"].wait(timeout=3.0), "RERUN1 phải thu hồi 1 slot Pro từ J3"
    judge_gates["J4"].set()
    assert judge_entered["J6"].wait(timeout=3.0), "2 TK Pro còn lại (surplus=4-2=2) PHẢI tiếp tục chấm J6!"
    _time.sleep(0.12)
    assert not judge_entered["J7"].is_set(), "judge_cap=2 -> không mở luồng chấm thứ 3 khi NEW1 & RERUN1 đang chạy"

    # 2c. Thêm tiếp P1, P2 -> demand=4 (surplus=0) -> thu hồi trọn cả 4/4 Pro, J7/J8 chờ waiting_pipeline_done
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    judge_gates["J5"].set()
    judge_gates["J6"].set()
    assert pipe_entered["P1"].wait(timeout=3.0) and pipe_entered["P2"].wait(timeout=3.0)
    _time.sleep(0.12)
    assert not judge_entered["J7"].is_set() and not judge_entered["J8"].is_set()
    assert tc.get("/api/batch/status").get_json()["judge_batch"]["waiting_state"] == "waiting_pipeline_done"

    # Thả tất cả -> xong sạch
    auto_release_judge["on"] = True
    for s in stems_all:
        pipe_gates[s].set()
        judge_gates[s].set()
    _wait_idle(tc)

    # --- CASE 3: 4 Pro + 1 Edu MỞ ở khúc cuối -> 1 Edu + 2 Pro rảnh = 3 chấm G-Eval + 2 Pro nháp = 5/5 toàn cụm ---
    unlock_proxy_accounts_on_disk(cfg, edu5)
    mgr.notify_proxy_locks_changed()
    _reset_all_done()
    for p in ("P1", "P2", "P3", "P4"):
        _write_st(p, status=STATUS_PENDING, has_judge=False)
    for d in ("D1", "D2", "D3", "D4", "D5", "D6"):
        _write_st(d, status=STATUS_DRAFT, has_judge=False)
    _reset_sync()

    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2", "P3", "P4"], "mock": False}).get_json()["ok"] is True
    for p in ("P1", "P2", "P3", "P4"):
        assert pipe_entered[p].wait(timeout=3.0)
    rj_open = tc.post("/api/batch/judge-start", json={"stems": ["D1", "D2", "D3", "D4", "D5", "D6"], "mock": False}).get_json()
    assert rj_open["ok"] is True and rj_open["concurrent_with_pipeline"] is True
    assert judge_entered["D1"].wait(timeout=3.0)
    _time.sleep(0.12)
    assert not judge_entered["D2"].is_set(), "Giữa đợt (4/4 Pro bận) chỉ có 1 TK Edu chấm D1"

    # Xong P1 & P2 -> demand=2, surplus=2 -> 1 Edu (D1) + 2 idle Pro (D2, D3) = 3 chấm + 2 nháp = 5/5 toàn cụm!
    pipe_gates["P1"].set()
    pipe_gates["P2"].set()
    cur_j3_open = _wait_judge_running_count(3, timeout=4.0)
    assert len(cur_j3_open) == 3, f"Edu mở + 2 Pro rảnh phải chạy đủ 3 luồng chấm G-Eval (5/5 toàn cụm): {cur_j3_open}"
    _time.sleep(0.10)
    with http_lock:
        edu_hits = [c for c in http_calls if c[0] == edu5 and c[1] == "gemini-everyday-help"]
        pro_hits = [c for c in http_calls if c[0] in pro_urls and c[1] == "gemini-deeper-analysis"]
    assert len(edu_hits) >= 1 and len(pro_hits) >= 2, (
        f"Phải dùng cả TK Edu (everyday-help) lẫn 2 TK Pro rảnh (deeper-analysis): {http_calls}"
    )
    auto_release_judge["on"] = True
    for s in stems_all:
        pipe_gates[s].set()
        judge_gates[s].set()
    _wait_idle(tc)

    # --- CASE 4: Bật nóng checkbox `☑` giữa khúc cuối khi Edu KHÓA -> 2 Pro rảnh tự bật chấm ngay ---
    lock_proxy_account_on_disk(cfg, edu5, note="Khóa lại để test bật nóng")
    assert tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": False}).status_code == 200
    mgr.notify_proxy_locks_changed()
    _reset_all_done()
    for p in ("P1", "P2"):
        _write_st(p, status=STATUS_PENDING, has_judge=False)
    for d in ("D1", "D2", "D3", "D4"):
        _write_st(d, status=STATUS_DRAFT, has_judge=False)
    _reset_sync()

    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    assert pipe_entered["P1"].wait(timeout=3.0) and pipe_entered["P2"].wait(timeout=3.0)
    _time.sleep(0.15)
    assert tc.get("/api/batch/status").get_json()["judge_active"] is False
    assert len(active_judge_set) == 0, "Khi đang tắt checkbox, 2 TK Pro rảnh tuyệt đối không chấm G-Eval"

    # Bật nóng qua API trong lúc P1, P2 vẫn đang chạy -> 2 Pro rảnh lập tức nhảy vào chấm D*!
    r_hot = tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": True})
    assert r_hot.status_code == 200 and r_hot.get_json()["allow_pro_judge_backfill"] is True
    cur_hot = _wait_judge_running_count(2, timeout=4.0)
    assert len(cur_hot) == 2, f"Bật nóng ở khúc cuối (2/4 Pro rảnh) phải lập tức bật 2 Pro chấm G-Eval: {cur_hot}"
    assert tc.get("/api/batch/status").get_json()["judge_batch"]["all_accounts"] is True
    auto_release_judge["on"] = True
    for s in stems_all:
        pipe_gates[s].set()
        judge_gates[s].set()
    _wait_idle(tc)

    # --- CASE 5: Biên opt-in (allow_pro_judge_backfill=False) -> ở khúc cuối 0 lượt Pro chấm G-Eval ---
    r_off = tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": False})
    assert r_off.status_code == 200 and r_off.get_json()["allow_pro_judge_backfill"] is False
    _reset_all_done()
    for p in ("P1", "P2"):
        _write_st(p, status=STATUS_PENDING, has_judge=False)
    for d in ("D1", "D2"):
        _write_st(d, status=STATUS_DRAFT, has_judge=False)
    _reset_sync(release_judge_immediately=True)
    for p in ("P1", "P2"):
        pipe_gates[p].set()
    assert tc.post("/api/batch/start", json={"stems": ["P1", "P2"], "mock": False}).get_json()["ok"] is True
    _wait_idle(tc)
    assert http_calls == [], f"Tắt allow_pro_judge_backfill -> tuyệt đối 0 lượt Pro chấm G-Eval: {http_calls}"

    # --- CASE 6: Trần thủ công nhỏ concurrency=2 trên 4 Pro (Edu khóa) -> không bỏ đói bài chính ---
    assert tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": True}).status_code == 200
    _reset_all_done()
    _write_st("P1", status=STATUS_PENDING, has_judge=False)
    _write_st("P2", status=STATUS_PENDING, has_judge=False)
    _write_st("D1", status=STATUS_DRAFT, has_judge=False)
    _write_st("D2", status=STATUS_DRAFT, has_judge=False)
    _reset_sync()
    assert tc.post("/api/batch/start", json={"stems": ["P1"], "concurrency": 2, "mock": False}).get_json()["ok"] is True
    assert pipe_entered["P1"].wait(timeout=3.0)
    # Tự động bật D1/D2 trên slot thứ 2 (allowed=2, reserved_nj=1 -> judge_cap=1)
    cur_c6 = _wait_judge_running_count(1, timeout=4.0)
    assert len(cur_c6) == 1
    _time.sleep(0.12)
    with proc_lock:
        assert len(active_judge_set) == 1, f"concurrency=2 với 1 bài chính chỉ cho phép tối đa 1 luồng judge: {active_judge_set}"
    # Nạp thêm P2 -> demand=2, reserved_nj=2 -> judge_cap=0 -> thả D* đang chấm -> P2 lấy ngay slot thứ 2!
    assert tc.post("/api/batch/start", json={"stems": ["P2"], "concurrency": 2, "mock": False}).get_json()["ok"] is True
    for d in ("D1", "D2"):
        if d in active_judge_set:
            judge_gates[d].set()
    assert pipe_entered["P2"].wait(timeout=3.0), "P2 phải thu hồi slot thứ 2, không bị judge bỏ đói khi concurrency=2"
    _time.sleep(0.12)
    with proc_lock:
        assert len(active_judge_set) == 0
    assert tc.get("/api/batch/status").get_json()["judge_batch"]["waiting_state"] == "waiting_pipeline_done"
    auto_release_judge["on"] = True
    for s in stems_all:
        pipe_gates[s].set()
        judge_gates[s].set()
    _wait_idle(tc)

    # --- CASE 7: Hợp đồng Web UI ---
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    prov_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "provider.js").read_text(encoding="utf-8")
    assert "Cho TK Pro chấm bù G-Eval (khi rảnh/xong bài)" in html
    assert "gồm TK Pro rảnh" in batch_js and "Chờ TK Pro rảnh/xong bài" in batch_js
    assert "khi rảnh/xong bài" in prov_js


def test_bug_145_single_file_rerun_auto_uses_pro_for_judge_when_edu_in_refusal_cooldown(
    tmp_path: Path, monkeypatch
):
    """BUG-145: Khi chạy lại 1 file (`all`, `from_extract`, `from_abstract`) trong lúc TK Edu (`judge_only`)
    đang cooldown từ chối 0-Thinking (và người dùng đã bật `allow_pro_judge_backfill=True`):
    1. Cả 3 nút chạy lại (`from_abstract`, `from_extract`, `all`) PHẢI tự động chuyển bước G-Eval sang TK Pro
       bằng `gemini-deeper-analysis` (`high`), hoàn tất điểm G-Eval ngay (0 lượt gọi TK Edu đang cooldown,
       không bỏ qua G-Eval bắt người dùng bấm thêm `+1 G-Eval`).
    2. Đánh giá động đúng thời điểm vào `step_judge`: nếu đầu lượt `from_abstract` cụm bận và TK Edu còn khỏe
       nhưng giữa bước Biên soạn TK Edu bị đẩy vào cooldown từ chối -> lúc vào `step_judge` vẫn tự chuyển sang Pro.
    3. Khi TK Edu khỏe & rảnh: vẫn ưu tiên TK Edu (`gemini-everyday-help`) trước để tiết kiệm quota Pro;
       nếu chính lượt gọi trên TK Edu gặp từ chối 0-Thinking kích cooldown -> tự failover sang Pro ngay trong cùng lượt.
    4. Biên opt-in (`allow_pro_judge_backfill=False`): tuyệt đối 0 lượt Pro chấm `judge` khi chạy lại file."""
    import time as _time
    from tomtat.config import save_local_config_override
    from tomtat.llm import MockClient, OpenAICompatClient
    from tomtat.pipeline import process_file as real_process_file
    from tomtat.state import FileWorkspace, STATUS_DRAFT
    from tomtat.web import create_app

    cfg, seed_docx = _setup_version_test_env(tmp_path / "b145", monkeypatch)
    b145_root = tmp_path / "b145"
    (b145_root / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    cfg.root = b145_root
    monkeypatch.undo()

    # Sinh dữ liệu JSON hợp lệ chuẩn từ MockClient để vượt qua kiểm tra cơ học thật (`checks_passed=True`)
    seed_ws = FileWorkspace(cfg.work_dir, seed_docx)
    real_process_file(seed_docx, cfg, MockClient(cfg), force=True)
    seed_st = seed_ws.load_state()
    raw_sel = (seed_st.get("extract") or {}).get("selections") or {}
    sel_arr = [{"doc": int(k), "ids": list(v)} for k, v in sorted(raw_sel.items(), key=lambda kv: int(kv[0]))]
    le_json_valid = json.dumps(
        {
            "label": (seed_st.get("label") or {}).get("value") or "sinh hoạt hằng ngày",
            "confidence": "cao",
            "reason": "Chuẩn hóa từ tài liệu gốc.",
            "per_doc": (seed_st.get("label") or {}).get("per_doc") or [],
            "selections": sel_arr,
            "note": "ok",
        },
        ensure_ascii=False,
    )
    ext_json_valid = json.dumps(
        {
            "selections": sel_arr,
            "note": "ok",
        },
        ensure_ascii=False,
    )
    abs_json_valid = json.dumps(
        {
            "abstract": (seed_st.get("abstract") or {}).get("text") or "Bản biên soạn đạt chuẩn.",
            "note": "ok",
        },
        ensure_ascii=False,
    )
    judge_json_valid = json.dumps(
        {
            "extract_ok": True,
            "extract_issue": "",
            "issues": [],
            "summary": "Đạt chuẩn tốt",
            "relevance": 5,
            "coherence": 5,
            "consistency": 5,
            "fluency": 5,
        },
        ensure_ascii=False,
    )

    pro1 = "http://127.0.0.1:4981/openai/v1"
    pro2 = "http://127.0.0.1:4982/openai/v1"
    edu5 = "http://127.0.0.1:4985/openai/v1"
    pro_urls = {pro1, pro2}

    save_local_config_override(
        b145_root,
        {
            "llm": {"provider": "openai_compat"},
            "max_workers": 3,
            "workers": 3,
            "combine_label_extract": True,
            "judge": {
                "enabled": True,
                "only_if_checks_ok": True,
                "rewrite_once_if_below": False,
            },
            "openai_compat": {
                "base_url": pro1,
                "base_urls": [pro1, pro2, edu5],
                "api_key": "dummy",
                "model": "gemini-deeper-analysis",
                "fallback_models": ["gemini-everyday-help"],
                "model_by_step": {"judge": "gemini-everyday-help"},
                "reasoning_effort": {"label_extract": "high", "extract": "high", "abstract": "high", "judge": "high"},
                "reasoning_effort_by_model": {
                    "gemini-deeper-analysis": {"label_extract": "high", "extract": "high", "abstract": "high", "judge": "high"},
                    "gemini-everyday-help": {"judge": "high"},
                },
                "min_interval_s": 0.0,
                "global_min_interval_s": 0.0,
                "jitter_s": [0.0, 0.0],
                "backoff_base_s": 0.0,
                "backoff_max_s": 0.0,
                "max_retries": 0,
                "max_workers": 3,
                "strict_model": True,
                "require_reasoning": True,
                "allow_pro_judge_backfill": True,
                "endpoint_policies": {edu5: {"role": "judge_only", "label": "TK Edu"}},
            },
        },
    )
    cfg.reload()
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.batch_service._cfg_mod.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.client_service._cfg_mod.get_api_keys", lambda: [])
    monkeypatch.setattr("tomtat.services.provider_service._cfg_mod.get_api_keys", lambda: [])

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body, ensure_ascii=False)
            self.headers = {}

        def json(self):
            return self._body

    cli = OpenAICompatClient(cfg)
    edu_ep = next(e for e in cli._endpoints if e.base_url == edu5)
    call_log: list[tuple[str, str, str, str]] = []  # (ep_url, step_kind, model, effort)
    edu_behavior = {"refuse_zero_think": False, "trip_cooldown_on_abstract": False}

    def _detect_step(payload: dict) -> tuple[str, str]:
        content = str(((payload.get("messages") or [{}])[-1]).get("content") or "")
        tail = content.rsplit("ĐỊNH DẠNG ĐẦU RA JSON", 1)[-1]
        if '"relevance"' in tail and '"coherence"' in tail:
            return "judge", judge_json_valid
        if '"selections"' in tail and '"label"' in tail:
            return "label_extract", le_json_valid
        if '"selections"' in tail:
            return "extract", ext_json_valid
        return "abstract", abs_json_valid

    def fake_http_post(url, *, headers, payload, timeout_s, cancel_ev):
        ep_u = url.rsplit("/chat/completions", 1)[0]
        m = str(payload.get("model") or "")
        eff = str(payload.get("reasoning_effort") or "")
        step_k, content_str = _detect_step(payload)
        call_log.append((ep_u, step_k, m, eff))
        if step_k == "abstract" and edu_behavior["trip_cooldown_on_abstract"]:
            edu_behavior["trip_cooldown_on_abstract"] = False
            edu_ep.refusal_cooldown_until_by_model["gemini-everyday-help"] = _time.monotonic() + 600.0
            edu_ep.refusal_cooldown_until_wall_by_model["gemini-everyday-help"] = _time.time() + 600.0
            edu_ep.refusal_cooldown_reason_by_model["gemini-everyday-help"] = "Từ chối 0-Thinking giữa bước Biên soạn"
        if ep_u == edu5 and edu_behavior["refuse_zero_think"]:
            return _FakeResp(
                200,
                {
                    "model": m,
                    "requested_model": m,
                    "choices": [
                        {
                            "message": {
                                "content": "Tôi không thể giúp bạn với yêu cầu này.",
                                "reasoning_content": "",
                            }
                        }
                    ],
                },
            )
        return _FakeResp(
            200,
            {
                "model": m,
                "requested_model": m,
                "choices": [{"message": {"content": content_str, "reasoning_content": "Real thinking trace"}}],
            },
        )

    cli._http_post = fake_http_post  # type: ignore[method-assign]
    monkeypatch.setattr("tomtat.services.batch_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.services.client_service.get_live_client_if_any", lambda _c: cli)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: cli)

    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: cli
    tc = app.test_client()

    stem = seed_docx.stem

    # --- 1. TK Edu đang cooldown từ chối + allow_pro_judge_backfill=True -> chạy lại (from_abstract / from_extract / all)
    #        PHẢI tự động dùng TK Pro chấm G-Eval luôn (0 chạm TK Edu đang cooldown, không cần bấm +1 G-Eval)! ---
    edu_ep.refusal_cooldown_until_by_model["gemini-everyday-help"] = _time.monotonic() + 600.0
    edu_ep.refusal_cooldown_until_wall_by_model["gemini-everyday-help"] = _time.time() + 600.0
    edu_ep.refusal_cooldown_reason_by_model["gemini-everyday-help"] = "Từ chối 0-Thinking (tạm nghỉ 10 phút)"
    edu_behavior["refuse_zero_think"] = True

    for step_name in ("from_abstract", "from_extract", "all"):
        call_log.clear()
        resp = tc.post(f"/api/file/{stem}/rerun", json={"step": step_name, "async": False, "mock": False})
        assert resp.status_code == 200, f"step={step_name} thất bại: {resp.get_json()}"
        body = resp.get_json()
        assert body["ok"] is True
        assert not body.get("judge_skipped_reason"), (
            f"step={step_name} không được bỏ qua G-Eval khi Pro sẵn sàng: {body}"
        )
        st_now = FileWorkspace(cfg.work_dir, seed_docx).load_state()
        assert st_now["status"] == STATUS_DRAFT
        assert st_now["judge"] is not None and st_now["judge"]["average"] == 5.0
        judge_hits = [c for c in call_log if c[1] == "judge"]
        assert len(judge_hits) == 1, f"step={step_name} phải gọi đúng 1 lượt judge: {call_log}"
        assert judge_hits[0][0] in pro_urls, f"step={step_name} phải chuyển sang TK Pro khi Edu cooldown: {judge_hits}"
        assert judge_hits[0][2] == "gemini-deeper-analysis" and judge_hits[0][3] == "high"
        assert not any(ep == edu5 for ep, _, _, _ in call_log), f"Không được gọi TK Edu đang cooldown: {call_log}"

    # --- 2. Đánh giá động đúng thời điểm vào step_judge:
    #        Đầu lượt from_abstract cụm bận (surplus=0) và Edu còn khỏe -> giữa bước Biên soạn Edu vào cooldown
    #        -> khi vào step_judge lập tức re-evaluate và chuyển sang TK Pro! ---
    cli.reset_endpoint_refusal_cooldowns()
    edu_behavior["refuse_zero_think"] = True
    edu_behavior["trip_cooldown_on_abstract"] = True
    call_log.clear()
    # Giả lập cụm Pro đang bận trọn (2/2) khi bắt đầu from_abstract để chắc chắn đánh giá tại t=0 là False
    with mgr._slot_cv:
        mgr._pipeline_active = True
        mgr.running_stems = {"OTHER_1", "OTHER_2"}
    try:
        # Cho phép slot rerun (để tập trung kiểm tra nhánh live-eval của _should_use_all_accounts_judge)
        monkeypatch.setattr(mgr, "_allowed_workers_unlocked", lambda *_a, **_kw: 4)
        resp_dyn = tc.post(f"/api/file/{stem}/rerun", json={"step": "from_abstract", "async": False, "mock": False})
    finally:
        with mgr._slot_cv:
            mgr._pipeline_active = False
            mgr.running_stems.clear()
            mgr._slot_cv.notify_all()
    assert resp_dyn.status_code == 200 and resp_dyn.get_json()["ok"] is True
    assert not resp_dyn.get_json().get("judge_skipped_reason")
    judge_hits_dyn = [c for c in call_log if c[1] == "judge"]
    assert len(judge_hits_dyn) == 1 and judge_hits_dyn[0][0] in pro_urls and judge_hits_dyn[0][2] == "gemini-deeper-analysis"

    # --- 3a. Khi TK Edu khỏe & rảnh (dù bật allow_pro_judge_backfill=True): vẫn ưu tiên TK Edu trước ---
    cli.reset_endpoint_refusal_cooldowns()
    edu_behavior["refuse_zero_think"] = False
    call_log.clear()
    resp_edu_ok = tc.post(f"/api/file/{stem}/rerun", json={"step": "from_abstract", "async": False, "mock": False})
    assert resp_edu_ok.status_code == 200 and resp_edu_ok.get_json()["ok"] is True
    judge_hits_edu = [c for c in call_log if c[1] == "judge"]
    assert len(judge_hits_edu) == 1 and judge_hits_edu[0][0] == edu5 and judge_hits_edu[0][2] == "gemini-everyday-help"

    # --- 3b. Nếu TK Edu gặp từ chối 0-Thinking kích cooldown ngay trong lượt chấm (kể cả max_retries=0):
    #         tự động failover sang TK Pro ngay trong cùng lượt gọi! ---
    cli.reset_endpoint_refusal_cooldowns()
    edu_ep.refusal_stems_by_model["gemini-everyday-help"] = {"PREV_REFUSED_FILE"}
    edu_behavior["refuse_zero_think"] = True
    call_log.clear()
    resp_fo = tc.post(f"/api/file/{stem}/rerun", json={"step": "from_abstract", "async": False, "mock": False})
    assert resp_fo.status_code == 200 and resp_fo.get_json()["ok"] is True
    assert not resp_fo.get_json().get("judge_skipped_reason")
    judge_hits_fo = [c for c in call_log if c[1] == "judge"]
    assert len(judge_hits_fo) == 2, f"Phải thử Edu (refusal) rồi failover ngay sang Pro trong cùng lượt: {judge_hits_fo}"
    assert judge_hits_fo[0][0] == edu5
    assert judge_hits_fo[1][0] in pro_urls and judge_hits_fo[1][2] == "gemini-deeper-analysis"

    # --- 4. Biên opt-in (allow_pro_judge_backfill=False): dù TK Edu cooldown từ chối, tuyệt đối 0 lượt Pro chấm judge ---
    assert tc.post("/api/provider/proxy-judge-pro-backfill", json={"enabled": False}).status_code == 200
    edu_ep.refusal_cooldown_until_by_model["gemini-everyday-help"] = _time.monotonic() + 600.0
    edu_ep.refusal_cooldown_until_wall_by_model["gemini-everyday-help"] = _time.time() + 600.0
    edu_behavior["refuse_zero_think"] = True
    call_log.clear()
    resp_off = tc.post(f"/api/file/{stem}/rerun", json={"step": "from_abstract", "async": False, "mock": False})
    assert resp_off.status_code == 200 and resp_off.get_json()["ok"] is True
    judge_hits_off = [c for c in call_log if c[1] == "judge"]
    assert all(ep == edu5 for ep, _, _, _ in judge_hits_off), (
        f"Khi tắt allow_pro_judge_backfill tuyệt đối không được dùng TK Pro cho judge: {judge_hits_off}"
    )
    assert resp_off.get_json().get("judge_skipped_reason"), "Edu từ chối khi tắt Pro backfill phải bỏ qua G-Eval"


def test_bug_147_abstract_rewrite_without_rejudge_clears_old_judge_and_enqueues_backfill(tmp_path, monkeypatch):
    """BUG-147: Mọi đường dẫn tạo/sửa lại `abstract` thành công mà chưa có lượt chấm G-Eval mới
    (tự sửa vòng 2 `rewrite_once_if_below` nhưng re-judge lỗi/dừng, hoặc chạy riêng `abstract`/`extract_abstract`)
    PHẢI giữ bản biên soạn mới hợp lệ, xóa sạch `st["judge"] = None` cùng các cờ điểm cũ và tự động
    đủ điều kiện vào hàng đợi chấm bù G-Eval (`is_state_eligible_for_judge_backfill == True`)."""
    import threading
    import time as _time
    from tomtat.llm import LLMCancelledError, LLMError, LLMResult, MockClient
    from tomtat.pipeline import process_file
    from tomtat.pipeline.steps import JUDGE_REWRITE_REJECTED_PREFIX
    from tomtat.services.batch_service import BatchManager, is_state_eligible_for_judge_backfill
    from tomtat.state import STATUS_DRAFT, FileWorkspace

    def _low_judge_res():
        return LLMResult(
            data={
                "extract_ok": True,
                "extract_issue": "",
                "issues": ["[Nhất quán] Diễn đạt lại cho sát gốc hơn."],
                "summary": "Cần chỉnh độ nhất quán.",
                "relevance": 4.5,
                "coherence": 4.5,
                "consistency": 3.5,
                "fluency": 4.0,
            },
            text="{}",
            model="gemini-everyday-help",
            missing_reasoning=False,
        )

    def _make_rewritten_valid_abstract(base_text: str) -> str:
        # Đảo nhẹ thứ tự câu hoặc chỉnh nhẹ cuối câu cùng độ dài để vừa khác bản vòng 1 vừa đạt 0 lỗi cơ học
        parts = [p.strip() for p in base_text.split(".") if p.strip()]
        if len(parts) >= 2:
            reordered = [parts[1], parts[0], *parts[2:]]
            return ". ".join(reordered) + "."
        return base_text.rstrip(".") + " (đã biên tập lại)."

    # --- Case 1: Tự sửa `rewrite_once_if_below` thành công (0 lỗi) nhưng re-judge vòng 2 lỗi LLMError ---
    # Phải GIỮ bản biên soạn mới, XÓA `judge=None` & cờ điểm cũ, gắn cờ giải thích và vào danh sách chấm bù G-Eval!
    cfg1, inp1 = _setup_version_test_env(tmp_path / "b147_c1", monkeypatch)
    cfg1.root = tmp_path / "b147_c1"
    cfg1["judge"]["enabled"] = True
    cfg1["judge"]["only_if_checks_ok"] = True
    cfg1["judge"]["rewrite_once_if_below"] = True
    cfg1["judge"]["min_average"] = 4.25
    cfg1["judge"]["min_consistency"] = 4.25
    ws1 = FileWorkspace(cfg1.work_dir, inp1)

    c1_state = {"abs_n": 0, "judge_n": 0, "v1_abs": "", "v2_abs": ""}

    class _RejudgeFailClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                c1_state["abs_n"] += 1
                res = super().generate_json(step, system, prompt, schema, **kwargs)
                if c1_state["abs_n"] == 1:
                    c1_state["v1_abs"] = res.data["abstract"]
                    return res
                new_txt = _make_rewritten_valid_abstract(res.data["abstract"])
                c1_state["v2_abs"] = new_txt
                return LLMResult(
                    data={"abstract": new_txt, "note": "Đã sửa theo góp ý G-Eval"},
                    text="{}",
                    model="gemini-deeper-analysis",
                )
            if step == "judge":
                c1_state["judge_n"] += 1
                if c1_state["judge_n"] == 1:
                    return _low_judge_res()
                raise LLMError("HTTP 504: gemini stream stalled trên tài khoản chấm G-Eval")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out1 = process_file(inp1, cfg1, _RejudgeFailClient(cfg1), force=True, restart=True)
    st1 = ws1.load_state()
    assert c1_state["abs_n"] == 2 and c1_state["judge_n"] == 2
    assert st1["status"] == STATUS_DRAFT
    assert st1["abstract"]["text"].strip() == c1_state["v2_abs"].strip()
    assert st1["abstract"]["text"].strip() != c1_state["v1_abs"].strip()
    assert st1["judge"] is None, f"Phải xóa điểm G-Eval cũ khi bản mới chưa được chấm lại: {st1['judge']}"
    assert not any(str(f).startswith("Điểm G-Eval tự chấm (") for f in (st1.get("flags") or []))
    assert not any(str(f).startswith("Độ nhất quán G-Eval (") for f in (st1.get("flags") or []))
    assert any(
        str(f).startswith("Bỏ qua bước tự chấm G-Eval sau khi tự sửa lại bản biên soạn")
        for f in (st1.get("flags") or [])
    )
    assert out1.get("judge_skipped_reason")
    assert is_state_eligible_for_judge_backfill(st1) is True

    # --- Case 2: Tự sửa `rewrite_once_if_below` vi phạm lỗi cơ học (vd B/T > 70% như S101890) ---
    # Phải hoàn tác về bản nháp vòng 1 + giữ điểm vòng 1 (bảo vệ bất biến B/T <= 70%) VÀ gắn cờ giải thích rõ ràng!
    cfg2, inp2 = _setup_version_test_env(tmp_path / "b147_c2", monkeypatch)
    cfg2.root = tmp_path / "b147_c2"
    cfg2["judge"]["enabled"] = True
    cfg2["judge"]["only_if_checks_ok"] = True
    cfg2["judge"]["rewrite_once_if_below"] = True
    cfg2["judge"]["min_average"] = 4.25
    cfg2["judge"]["min_consistency"] = 4.25
    ws2 = FileWorkspace(cfg2.work_dir, inp2)
    c2_state = {"abs_n": 0, "v1_abs": ""}

    class _RewriteTooLongClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                c2_state["abs_n"] += 1
                res = super().generate_json(step, system, prompt, schema, **kwargs)
                if c2_state["abs_n"] == 1:
                    c2_state["v1_abs"] = res.data["abstract"]
                    return res
                # Quá dài (> 70% B/T) -> phát sinh lỗi cơ học
                bloated = " ".join([res.data["abstract"]] * 4)
                return LLMResult(data={"abstract": bloated, "note": "quá dài"}, text="{}", model="gemini-deeper-analysis")
            if step == "judge":
                return _low_judge_res()
            return super().generate_json(step, system, prompt, schema, **kwargs)

    process_file(inp2, cfg2, _RewriteTooLongClient(cfg2), force=True, restart=True)
    st2 = ws2.load_state()
    assert st2["status"] == STATUS_DRAFT
    assert st2["abstract"]["text"].strip() == c2_state["v1_abs"].strip()
    assert st2["judge"] is not None and st2["judge"]["consistency"] == 3.5
    assert any(str(f).startswith(JUDGE_REWRITE_REJECTED_PREFIX) for f in (st2.get("flags") or []))

    # --- Case 3: Chạy riêng `only_step="abstract"` và `only_step="extract_abstract"` trên file đã có điểm G-Eval ---
    # Phải xóa điểm G-Eval cũ (`judge=None`), giữ `stale_steps == []` và đưa vào danh sách chấm bù G-Eval!
    cfg3, inp3 = _setup_version_test_env(tmp_path / "b147_c3", monkeypatch)
    cfg3.root = tmp_path / "b147_c3"
    cfg3["judge"]["enabled"] = True
    cfg3["judge"]["rewrite_once_if_below"] = False
    ws3 = FileWorkspace(cfg3.work_dir, inp3)

    class _MockWithJudge(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "judge":
                return _low_judge_res()
            return super().generate_json(step, system, prompt, schema, **kwargs)

    cli3 = _MockWithJudge(cfg3)
    process_file(inp3, cfg3, cli3, force=True, restart=True)
    st3_before = ws3.load_state()
    assert st3_before["judge"] is not None and st3_before["judge"]["consistency"] == 3.5

    process_file(inp3, cfg3, cli3, only_step="abstract")
    st3_abs = ws3.load_state()
    assert st3_abs["judge"] is None
    assert st3_abs["stale_steps"] == []
    assert not any(str(f).startswith("Độ nhất quán G-Eval (") for f in (st3_abs.get("flags") or []))
    assert is_state_eligible_for_judge_backfill(st3_abs) is True

    # Chấm lại để có điểm, rồi chạy `only_step="extract_abstract"` -> cũng phải xóa điểm G-Eval cũ & vào chấm bù
    process_file(inp3, cfg3, cli3, only_step="judge")
    assert ws3.load_state()["judge"] is not None
    process_file(inp3, cfg3, cli3, only_step="extract_abstract")
    st3_ea = ws3.load_state()
    assert st3_ea["judge"] is None
    assert st3_ea["stale_steps"] == []
    assert is_state_eligible_for_judge_backfill(st3_ea) is True

    # --- Case 4: BatchManager._run_judge_all khi tự sửa vòng 2 thành công nhưng re-judge vòng 2 lỗi ---
    # KHÔNG hoàn tác bản mới, KHÔNG đánh dấu nhầm là đã hoàn thành trong `_judge_completed_stems`!
    cfg4, inp4 = _setup_version_test_env(tmp_path / "b147_c4", monkeypatch)
    cfg4.root = tmp_path / "b147_c4"
    cfg4["judge"]["enabled"] = False
    ws4 = FileWorkspace(cfg4.work_dir, inp4)
    process_file(inp4, cfg4, MockClient(cfg4), force=True, restart=True)
    orig_abs4 = ws4.load_state()["abstract"]["text"]
    assert ws4.load_state().get("judge") is None

    cfg4["judge"]["enabled"] = True
    cfg4["judge"]["only_if_checks_ok"] = True
    cfg4["judge"]["rewrite_once_if_below"] = True
    cfg4["judge"]["min_average"] = 4.25
    cfg4["judge"]["min_consistency"] = 4.25
    c4_state = {"judge_n": 0, "v2_abs": ""}

    class _BackfillRejudgeFailClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                res = super().generate_json(step, system, prompt, schema, **kwargs)
                new_txt = _make_rewritten_valid_abstract(res.data["abstract"])
                c4_state["v2_abs"] = new_txt
                return LLMResult(data={"abstract": new_txt, "note": "rewritten"}, text="{}", model="gemini-deeper-analysis")
            if step == "judge":
                c4_state["judge_n"] += 1
                if c4_state["judge_n"] == 1:
                    return _low_judge_res()
                raise LLMError("HTTP 504 timeout khi chấm lại vòng 2")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    mgr4 = BatchManager(
        cfg4,
        client_factory=lambda c, force_mock=False: _BackfillRejudgeFailClient(c),
        files_resolver=lambda _c: {inp4.stem: inp4},
    )
    start_res4 = mgr4.start(stems=[inp4.stem], use_mock=False, mode="judge")
    assert start_res4.get("ok") is True
    deadline = _time.monotonic() + 10.0
    while _time.monotonic() < deadline:
        st_j = mgr4.status()
        if not st_j.get("judge_active"):
            break
        _time.sleep(0.03)
    st_j_end = mgr4.status()
    assert not st_j_end.get("judge_active")
    st4 = ws4.load_state()
    assert st4["status"] == STATUS_DRAFT
    assert st4["abstract"]["text"].strip() == c4_state["v2_abs"].strip()
    assert st4["abstract"]["text"].strip() != orig_abs4.strip()
    assert st4["judge"] is None
    assert is_state_eligible_for_judge_backfill(st4) is True
    jb4 = st_j_end.get("judge_batch") or {}
    assert inp4.stem not in (jb4.get("completed") or [])
    assert jb4.get("done_count") == 0
    assert inp4.stem in (jb4.get("errors") or {})

    # --- Case 5: Bấm Dừng sau khi bản sửa vòng 2 đã xong hợp lệ (đang ở lượt re-judge vòng 2) ---
    # Giữ bản biên soạn mới, xóa điểm cũ `judge=None`, vào danh sách chấm bù G-Eval!
    cfg5, inp5 = _setup_version_test_env(tmp_path / "b147_c5", monkeypatch)
    cfg5.root = tmp_path / "b147_c5"
    cfg5["judge"]["enabled"] = True
    cfg5["judge"]["only_if_checks_ok"] = True
    cfg5["judge"]["rewrite_once_if_below"] = True
    cfg5["judge"]["min_average"] = 4.25
    cfg5["judge"]["min_consistency"] = 4.25
    ws5 = FileWorkspace(cfg5.work_dir, inp5)
    ev5 = threading.Event()
    c5_state = {"abs_n": 0, "judge_n": 0, "v2_abs": ""}

    class _CancelAtRejudgeClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                c5_state["abs_n"] += 1
                res = super().generate_json(step, system, prompt, schema, **kwargs)
                if c5_state["abs_n"] == 1:
                    return res
                new_txt = _make_rewritten_valid_abstract(res.data["abstract"])
                c5_state["v2_abs"] = new_txt
                return LLMResult(data={"abstract": new_txt, "note": "rewritten"}, text="{}", model="gemini-deeper-analysis")
            if step == "judge":
                c5_state["judge_n"] += 1
                if c5_state["judge_n"] == 1:
                    return _low_judge_res()
                ev5.set()
                raise LLMCancelledError("Dừng ở lượt chấm lại vòng 2")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out5 = process_file(inp5, cfg5, _CancelAtRejudgeClient(cfg5), force=True, restart=True, cancel_event=ev5)
    st5 = ws5.load_state()
    assert st5["status"] == STATUS_DRAFT
    assert out5.get("judge_cancelled") is True
    assert st5["abstract"]["text"].strip() == c5_state["v2_abs"].strip()
    assert st5["judge"] is None
    assert is_state_eligible_for_judge_backfill(st5) is True
    assert any("đã dừng thủ công" in str(f) for f in (st5.get("flags") or []))








