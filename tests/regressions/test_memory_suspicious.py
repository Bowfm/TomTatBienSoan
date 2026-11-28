"""Kiểm thử hồi quy Bộ nhớ tự học TF-IDF, Sổ tay quy tắc và Nhận diện/Hiệu chỉnh File nghi hủy."""
from __future__ import annotations

import importlib.util
import io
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




def test_bug_027_memory_and_semaphore_thread_safety(tmp_path):
    """BUG-027: Khóa semaphore toàn cục và memory.py phải an toàn khi gọi đồng thời từ nhiều luồng."""
    import threading
    from tomtat.llm.base import BaseClient
    from tomtat.memory import load_memory, record_approved_sample

    # 1. ensure_concurrency_limit đồng thời
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def _bump(n: int):
        try:
            barrier.wait()
            for _ in range(20):
                BaseClient.ensure_concurrency_limit(n)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ths = [threading.Thread(target=_bump, args=(i + 5,)) for i in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert errors == []
    assert BaseClient._sem_limit >= 8

    # 2. record_approved_sample đồng thời không làm mất dữ liệu / hỏng JSON
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    b2 = threading.Barrier(3)

    def _save_mem(i: int):
        b2.wait()
        units = {
            "file": f"S{i}.docx",
            "docs": [{"n": 1, "units": [{"id": 1, "text": f"Nội dung mẫu {i}."}]}],
            "budget": {"total_words": 100},
        }
        st = {
            "stem": f"S{i}",
            "label": {"value": "khoa học", "model_label": "báo chí - công luận", "confidence": "thap"},
            "abstract": {"text": f"Tóm tắt {i}."},
        }
        record_approved_sample(work_dir, units, st, "khoa học", f"Trích {i}.", f"Biên soạn {i}.")

    m_ths = [threading.Thread(target=_save_mem, args=(i,)) for i in range(3)]
    for t in m_ths:
        t.start()
    for t in m_ths:
        t.join()
    mem = load_memory(work_dir)
    assert mem["total_approved_learned"] == 3
    assert len(mem["label_corrections"]) == 3


def test_bug_047_suspicious_files_blocked_from_auto_run_until_user_decides_valid(
    tmp_path, monkeypatch, make_docx, capsys
):
    """BUG-047:
    1) Upload với run_now=true bỏ qua file nghi hủy nhưng vẫn chạy bình thường file hợp lệ.
    2) Batch (/api/batch/start, /api/process-batch), rerun (/api/file/<stem>/rerun),
       process_file (kể cả restart=True), và CLI `tomtat process` tuyệt đối KHÔNG chạy AI
       cho file nghi hủy khi suspicious_decision != 'valid' (kể cả file mới chưa inspect sẵn).
    3) Đánh dấu 'invalid' (hủy bài) vẫn chặn mọi luồng chạy AI.
    4) Sau khi người dùng xem và xác nhận 'valid' (/api/file/<stem>/suspicious-decision),
       file được phép chạy cả qua batch lẫn rerun (restart=True không làm mất quyết định 'valid').
    5) Upload ghi đè (overwrite=true) reset lại suspicious_decision về chờ xem xét.
    """
    import argparse
    import time as _time
    from pathlib import Path
    from tomtat.cli import cmd_process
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    # Tạo 1 file nghi hủy (URL dump >= 5 link nhưng đủ dài để sau khi duyệt valid vẫn chạy MockClient mượt)
    susp_sents = [
        f"Tài liệu tham khảo trực tuyến số {i} phục vụ kiểm tra dữ liệu tại đường dẫn https://example.com/item/{i} trong hệ thống lưu trữ."
        for i in range(1, 9)
    ]
    susp_src = make_docx(
        tmp_path / "S90001_src.docx",
        ["", " ".join(susp_sents), "AI ext", "AI abs"],
    )
    susp_bytes = susp_src.read_bytes()

    # File hợp lệ từ samples/M54629.docx
    good_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()

    # File nghi hủy thả thẳng vào input/ (chưa inspect trước)
    raw_susp_inp = make_docx(
        tmp_path / "input" / "S90003.docx",
        ["", "Nội dung quá ngắn cần hủy bài.", "AI ext", "AI abs"],
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Upload cả 2 file với run_now=true: M90002 chạy ngay, S90001 bị giữ lại chờ duyệt!
    r_up = tc.post(
        "/api/upload",
        data={
            "files": [
                (io.BytesIO(susp_bytes), "S90001.docx"),
                (io.BytesIO(good_bytes), "M90002.docx"),
            ],
            "run_now": "true",
            "mock": "true",
        },
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200
    up_json = r_up.get_json()
    assert up_json["ok"] is True
    assert "S90001" in up_json["suspicious_stems"]
    assert "S90001" in up_json["skipped_suspicious"]
    assert "M90002" not in up_json["suspicious_stems"]

    d_good = tc.get("/api/file/M90002").get_json()
    d_susp = tc.get("/api/file/S90001").get_json()
    assert d_good["state"]["status"] == "da_co_nhap"
    assert d_susp["state"]["status"] == "chua_xu_ly"
    assert d_susp["state"]["is_suspicious"] is True
    assert d_susp["state"]["suspicious_decision"] == ""
    assert d_susp["state"]["label"]["value"] == ""
    assert not (tmp_path / "work" / "S90001" / "logs").exists() or not list(
        (tmp_path / "work" / "S90001" / "logs").glob("*.json")
    )

    # /api/files phản ánh đúng cờ nghi hủy và quyền chạy
    rows_by_file = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows_by_file["S90001.docx"]["is_suspicious"] is True
    assert rows_by_file["S90001.docx"]["suspicious_decision"] == ""
    assert rows_by_file["S90001.docx"]["suspicious_blocked"] is True
    assert rows_by_file["S90001.docx"]["suspicious_needs_review"] is True
    assert rows_by_file["M90002.docx"]["suspicious_blocked"] is False

    # 2. Chặn tuyệt đối qua /api/batch/start, /api/process-batch, /api/file/<stem>/rerun, process_file, CLI
    r_b_only = tc.post("/api/batch/start", json={"stems": ["S90001"], "mock": True})
    b_only_json = r_b_only.get_json()
    assert b_only_json["ok"] is False
    assert b_only_json["all_suspicious_blocked"] is True
    assert "S90001" in b_only_json["skipped_suspicious"]

    # Batch gồm S90001 (đã inspect) + S90003 (chưa inspect trước) -> đều không chạy AI
    class SpyMockClient(MockClient):
        def __init__(self, cfg_):
            super().__init__(cfg_)
            self.calls: list[str] = []

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls.append(step)
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    spy = SpyMockClient(cfg)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    orig_factory = mgr._client_factory
    mgr._client_factory = lambda _c, force_mock=False: spy

    r_b_raw = tc.post("/api/batch/start", json={"stems": ["S90001", "S90003"], "concurrency": 1, "mock": True})
    assert r_b_raw.get_json()["ok"] is True
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if not bst["active"]:
            break
        _time.sleep(0.03)
    assert bst["done_count"] == 0
    assert bst["err_count"] == 0
    assert set(bst["skipped_suspicious"]) == {"S90001", "S90003"}
    assert spy.calls == [], f"Không được gọi AI cho file nghi hủy: {spy.calls}"

    r_pb = tc.post("/api/process-batch", json={"stems": ["S90001", "S90003"], "force": True, "mock": True}).get_json()
    assert r_pb["ran"] == []
    assert set(r_pb["skipped_suspicious"]) == {"S90001.docx", "S90003.docx"}
    assert spy.calls == []

    r_rr_block = tc.post("/api/file/S90001/rerun", json={"step": "all", "mock": True})
    assert r_rr_block.status_code == 400
    assert r_rr_block.get_json()["suspicious_blocked"] is True

    # process_file với skip_suspicious=True (kể cả restart=True) không được gọi AI và không xóa dữ liệu hiện có
    ws_s1 = FileWorkspace(cfg.work_dir, tmp_path / "input" / "S90001.docx")
    st_before = ws_s1.load_state()
    st_before["label"]["value"] = "khoa học"
    ws_s1.save_state(st_before)
    res_pf = process_file(
        tmp_path / "input" / "S90001.docx",
        cfg,
        spy,
        force=True,
        restart=True,
        skip_suspicious=True,
    )
    assert res_pf["skipped"] is True
    assert res_pf["suspicious_blocked"] is True
    assert spy.calls == []
    assert ws_s1.load_state()["label"]["value"] == "khoa học"

    # CLI `tomtat process` bỏ qua file nghi hủy nếu không có --allow-suspicious
    rc_cli = cmd_process(
        argparse.Namespace(
            target=str(raw_susp_inp),
            only=None,
            force=True,
            mock=True,
            workers=1,
            ignore_mismatch=False,
        ),
        cfg,
    )
    assert rc_cli == 0
    cli_out = capsys.readouterr().out
    assert "BỎ QUA TỰ ĐỘNG (NGHI HỦY" in cli_out

    # 3. Đánh dấu 'invalid' (hủy bài) -> tiếp tục chặn
    r_inv = tc.post("/api/file/S90001/suspicious-decision", json={"decision": "invalid"})
    assert r_inv.status_code == 200
    assert r_inv.get_json()["suspicious_decision"] == "invalid"
    assert tc.post("/api/file/S90001/rerun", json={"step": "all", "mock": True}).status_code == 400
    assert tc.post("/api/batch/start", json={"stems": ["S90001"], "mock": True}).get_json()["ok"] is False

    # 4. Người dùng xem xong và xác nhận 'valid' -> được phép chạy qua batch và rerun (kể cả restart=True)
    mgr._client_factory = orig_factory
    r_val = tc.post("/api/file/S90001/suspicious-decision", json={"decision": "valid"})
    assert r_val.status_code == 200
    val_json = r_val.get_json()
    assert val_json["suspicious_decision"] == "valid"
    assert val_json["state"]["suspicious_decision"] == "valid"

    rows_after_val = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows_after_val["S90001.docx"]["suspicious_blocked"] is False
    assert rows_after_val["S90001.docx"]["suspicious_needs_review"] is False

    r_b_ok = tc.post("/api/batch/start", json={"stems": ["S90001"], "concurrency": 1, "mock": True})
    assert r_b_ok.get_json()["ok"] is True
    deadline = _time.time() + 6.0
    while _time.time() < deadline:
        bst2 = tc.get("/api/batch/status").get_json()
        if not bst2["active"]:
            break
        _time.sleep(0.03)
    assert bst2["done_count"] == 1
    assert "S90001" in bst2["completed"]

    r_rr_ok = tc.post("/api/file/S90001/rerun", json={"step": "all", "mock": True})
    assert r_rr_ok.status_code == 200
    assert r_rr_ok.get_json()["state"]["suspicious_decision"] == "valid"
    assert r_rr_ok.get_json()["state"]["abstract"]["words"] > 0

    # 5. Upload ghi đè (overwrite=true) phải reset lại quyết định về chờ xem xét
    r_reup = tc.post(
        "/api/upload",
        data={
            "files": (io.BytesIO(susp_bytes), "S90001.docx"),
            "run_now": "true",
            "overwrite": "true",
            "mock": "true",
        },
        content_type="multipart/form-data",
    )
    assert r_reup.status_code == 200
    reup_json = r_reup.get_json()
    assert "S90001" in reup_json["suspicious_stems"]
    assert "S90001" in reup_json["skipped_suspicious"]
    d_reset = tc.get("/api/file/S90001").get_json()
    assert d_reset["state"]["suspicious_decision"] == ""
    assert d_reset["state"]["status"] == "chua_xu_ly"

    # Giá trị quyết định sai -> 400
    r_bad_dec = tc.post("/api/file/S90001/suspicious-decision", json={"decision": "bogus"})
    assert r_bad_dec.status_code == 400


def test_bug_047_frontend_suspicious_manual_review_contract():
    """BUG-047: Kiểm tra hợp đồng giao diện (HTML/CSS/JS) và hành vi lọc/gating file nghi hủy trên frontend."""
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    css = read_frontend_source("css")
    sidebar_js = (static_dir / "modules" / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (static_dir / "modules" / "batch.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")

    for token in ("suspicious-review-banner", "cnt-suspicious-wrap", "__suspicious_pending__", "__suspicious_invalid__"):
        assert token in html, f"Thiếu {token} trong index.html"
    for cls in (".suspicious-review-banner", ".badge-suspicious-valid", ".badge-suspicious-invalid", ".st-suspicious-pending", ".st-suspicious-invalid"):
        assert cls in css, f"Thiếu {cls} trong app.css"
    assert "export function isRowSuspiciousBlocked" in sidebar_js
    assert "isRowSuspiciousBlocked" in batch_js
    assert "skipped_suspicious" in batch_js
    assert "renderSuspiciousBanner" in editor_js
    assert "submitSuspiciousDecision" in editor_js
    assert "/suspicious-decision" in editor_js
    assert "valid-and-run" in editor_js
    assert "isCurrentSuspiciousBlocked" in editor_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elems = new Map([
  ["filter-status", {{ value: "" }}],
]);
globalThis.document = {{
  getElementById: (id) => elems.get(id) || null,
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ isRowSuspiciousBlocked, pendingFiles }} = await import("{modules_dir}/sidebar.js");

store.FILES = [
  {{ file: "S1.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "" }},
  {{ file: "S2.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "valid" }},
  {{ file: "S3.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "invalid" }},
  {{ file: "S4.docx", status: "chua_xu_ly", is_suspicious: false, suspicious_decision: "" }},
];

assert.equal(isRowSuspiciousBlocked(store.FILES[0]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[1]), false);
assert.equal(isRowSuspiciousBlocked(store.FILES[2]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[3]), false);

elems.get("filter-status").value = "__suspicious_pending__";
assert.deepEqual(pendingFiles().map((r) => r.file), ["S1.docx"]);

elems.get("filter-status").value = "__suspicious_invalid__";
assert.deepEqual(pendingFiles().map((r) => r.file), ["S3.docx"]);
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test thất bại:\n{proc.stderr}\n{proc.stdout}"


def test_bug_054_confirmed_valid_suspicious_file_clears_warning_across_checks_api_and_ui(
    tmp_path, make_docx
):
    """BUG-054:
    1) Khi suspicious_decision != 'valid': run_checks, /api/file/<stem>, /check, /assemble,
       /api/files phải giữ cảnh báo `suspicious_file` ([CẢNH BÁO HỦY BÀI]).
    2) Sau khi người duyệt xác nhận 'valid' (/api/file/<stem>/suspicious-decision):
       - Không còn issue `suspicious_file` / `[CẢNH BÁO HỦY BÀI]` trong state.checks,
         /api/file/<stem>, /check, /assemble, /save, /rerun và /api/files (n_warnings không tính nó).
       - approve_and_export(..., confirmed_warnings=False) KHÔNG hỏi xác nhận cảnh báo oan
         chỉ vì `[CẢNH BÁO HỦY BÀI]`.
       - collect_rows (/api/files) tự lọc cả state.json cũ trên đĩa vốn có checks cũ chứa suspicious_file.
    3) Đặt lại quyết định về '' -> cảnh báo `suspicious_file` xuất hiện trở lại.
    4) Frontend `renderChecks` (editor.js) không hiển thị banner hay dòng `[CẢNH BÁO HỦY BÀI]`
       khi `suspicious_decision === 'valid'`.
    """
    import shutil
    import subprocess
    from tomtat.checks import run_checks
    from tomtat.services import FileService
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    # Tạo file nghi hủy (URL dump >= 5 link) đủ dài để tạo bản nháp hoàn toàn sạch lỗi & cảnh báo khác
    topics = [
        "chính sách giáo dục đại học năm 2026 tập trung nâng cao chuẩn đầu ra sinh viên",
        "hệ thống phòng thí nghiệm trọng điểm quốc gia được đầu tư thiết bị đo đạc hiện đại",
        "chương trình học bổng nghiên cứu sinh khuyến khích công bố quốc tế chất lượng cao",
        "mạng lưới hợp tác doanh nghiệp hỗ trợ thực tập kỹ thuật cho kỹ sư trẻ ra trường",
        "thư viện số liên thông giúp giảng viên truy cập tài liệu chuyên ngành thuận tiện",
        "quỹ phát triển khoa học công nghệ ưu tiên dự án ứng dụng nông nghiệp thông minh",
        "hội đồng kiểm định độc lập đánh giá minh bạch năng lực đào tạo từng học viện",
        "trung tâm khởi nghiệp đổi mới sáng tạo kết nối cố vấn chuyên môn với nhóm tác giả",
    ]
    sents = [
        f"Báo cáo chuyên đề về {t} được lưu trữ đầy đủ tại https://example.org/doc/{i} cho bạn đọc tra cứu."
        for i, t in enumerate(topics, start=1)
    ]
    inp = make_docx(
        tmp_path / "input" / "S87115.docx",
        ["", " ".join(sents), "AI ext", "AI abs"],
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()
    svc = FileService(cfg)
    ws, _, units = svc.inspect_file(inp, force=True)

    # 1. Trước khi xác nhận hợp lệ -> run_checks & GET /api/file phải có cảnh báo suspicious_file
    chk_pending = run_checks(units, "", "", "", cfg)
    assert any(i.code == "suspicious_file" for i in chk_pending.warnings)

    d_before = tc.get("/api/file/S87115").get_json()
    assert d_before["state"]["is_suspicious"] is True
    assert d_before["state"]["suspicious_decision"] == ""
    assert any(i["code"] == "suspicious_file" for i in d_before["state"]["checks"]["issues"])

    # 2. Xác nhận hợp lệ ('valid') -> cảnh báo suspicious_file phải biến mất hoàn toàn ở mọi endpoint
    r_val = tc.post("/api/file/S87115/suspicious-decision", json={"decision": "valid"})
    assert r_val.status_code == 200
    val_body = r_val.get_json()
    assert val_body["state"]["is_suspicious"] is True
    assert val_body["state"]["suspicious_decision"] == "valid"
    assert not any(i["code"] == "suspicious_file" for i in val_body["state"]["checks"]["issues"])

    # /api/file/<stem>, /check, /assemble, /save đều không sinh lại cảnh báo suspicious_file
    d_after = tc.get("/api/file/S87115").get_json()
    assert not any(i["code"] == "suspicious_file" for i in d_after["state"]["checks"]["issues"])

    ext_ids = {"1": [1, 2, 3]}
    r_asm = tc.post(
        "/api/file/S87115/assemble",
        json={"selections": ext_ids, "style": "báo chí - công luận", "abstract": ""},
    ).get_json()
    assert not any(i["code"] == "suspicious_file" for i in r_asm["checks"]["issues"])

    # Tạo bản biên soạn đạt chuẩn (không lỗi, không cảnh báo nào khác)
    ext_txt = r_asm["extract"]
    abs_txt = (
        "Báo cáo chuyên đề tổng hợp định hướng nâng cao chuẩn đầu ra giáo dục đại học năm 2026, "
        "đầu tư thiết bị đo đạc phòng thí nghiệm trọng điểm quốc gia và mở rộng học bổng nghiên cứu sinh "
        "khuyến khích công bố quốc tế chất lượng cao."
    )
    r_chk = tc.post(
        "/api/file/S87115/check",
        json={"style": "báo chí - công luận", "extract": ext_txt, "abstract": abs_txt},
    ).get_json()
    assert not any(i["code"] == "suspicious_file" for i in r_chk["checks"]["issues"])
    assert r_chk["checks"]["n_warnings"] == 0
    assert r_chk["checks"]["ok"] is True

    r_save = tc.post(
        "/api/file/S87115/save",
        json={
            "style": "báo chí - công luận",
            "extract": ext_txt,
            "abstract": abs_txt,
            "selections": ext_ids,
            "create_version": True,
        },
    ).get_json()
    assert r_save["ok"] is True
    assert r_save["checks"]["n_warnings"] == 0
    assert not any(i["code"] == "suspicious_file" for i in r_save["checks"]["issues"])

    # /api/files (collect_rows) cũng phải có n_warnings == 0 và không chứa [CẢNH BÁO HỦY BÀI]
    row_valid = next(r for r in tc.get("/api/files").get_json()["files"] if r["file"] == "S87115.docx")
    assert row_valid["n_warnings"] == 0
    assert "[CẢNH BÁO HỦY BÀI]" not in row_valid["warnings"]

    # Duyệt & ghi .docx với confirm_warnings=False phải thành công ngay, KHÔNG hỏi cảnh báo oan
    r_app = tc.post(
        "/api/file/S87115/approve",
        json={
            "style": "báo chí - công luận",
            "extract": ext_txt,
            "abstract": abs_txt,
            "confirm_warnings": False,
        },
    ).get_json()
    assert r_app["ok"] is True
    assert not r_app.get("need_confirm")

    # Giả lập state.json cũ trên đĩa có suspicious_decision='valid' nhưng checks cũ vẫn còn suspicious_file
    st_legacy = ws.load_state()
    st_legacy["checks"] = run_checks(units, "báo chí - công luận", ext_txt, abs_txt, cfg).to_dict()
    assert st_legacy["checks"]["n_warnings"] >= 1
    ws.save_state(st_legacy)
    row_legacy = next(r for r in tc.get("/api/files").get_json()["files"] if r["file"] == "S87115.docx")
    assert row_legacy["n_warnings"] == 0
    assert "[CẢNH BÁO HỦY BÀI]" not in row_legacy["warnings"]

    # 3. Đặt lại quyết định về '' -> cảnh báo suspicious_file xuất hiện trở lại
    r_reset = tc.post("/api/file/S87115/suspicious-decision", json={"decision": ""})
    assert r_reset.status_code == 200
    assert any(i["code"] == "suspicious_file" for i in r_reset.get_json()["state"]["checks"]["issues"])

    # 4. Kiểm tra hành vi renderChecks ở frontend (editor.js) bằng Node
    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

function makeEl(id = "") {{
  const el = {{
    id,
    textContent: "",
    innerHTML: "",
    className: "",
    disabled: false,
    style: {{}},
    children: [],
    appendChild(child) {{ this.children.push(child); }},
  }};
  return el;
}}

const ids = [
  "m-total", "m-ext", "ext-word-inline", "m-compress", "m-abs", "abs-word-inline",
  "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio", "m-edit-cov",
  "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve",
];
const elems = new Map(ids.map((id) => [id, makeEl(id)]));
globalThis.document = {{
  getElementById: (id) => elems.get(id) || null,
  createElement: () => makeEl(),
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ renderChecks }} = await import("{modules_dir}/editor.js");

store.CURRENT_STEM = "S87115";
store.CURRENT_STATE = {{
  stem: "S87115",
  is_suspicious: true,
  suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  suspicious_decision: "valid",
}};

// Trường hợp 1: Đã xác nhận valid + không có lỗi khác (kể cả checks cũ sót suspicious_file)
renderChecks({{
  metrics: {{
    total_words: 100,
    extract_words: 30,
    compress: 0.3,
    abstract_words: 18,
    is_suspicious: true,
    suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  }},
  extract_sentences: [],
  issues: [
    {{ level: "warning", level_vi: "CẢNH BÁO", code: "suspicious_file", message: "[CẢNH BÁO HỦY BÀI] File có độ đa dạng từ vựng quá thấp (13.9%)" }},
  ],
  n_errors: 0,
}});
const listValid = elems.get("issues-list");
assert.equal(listValid.children.length, 0);
assert.ok(listValid.innerHTML.includes("Không có lỗi hay cảnh báo cơ học"));

// Trường hợp 2: Chưa xác nhận ('') -> vẫn hiển thị banner + cảnh báo nghi hủy
store.CURRENT_STATE.suspicious_decision = "";
renderChecks({{
  metrics: {{
    total_words: 100,
    extract_words: 30,
    compress: 0.3,
    abstract_words: 18,
    is_suspicious: true,
    suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  }},
  extract_sentences: [],
  issues: [
    {{ level: "warning", level_vi: "CẢNH BÁO", code: "suspicious_file", message: "[CẢNH BÁO HỦY BÀI] File có độ đa dạng từ vựng quá thấp (13.9%)" }},
  ],
  n_errors: 0,
}});
const listPending = elems.get("issues-list");
assert.equal(listPending.children.length, 2);
assert.equal(listPending.children[0].className, "alert-suspicious");
assert.ok(listPending.children[1].textContent.includes("[CẢNH BÁO HỦY BÀI]"));
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test thất bại:\n{proc.stderr}\n{proc.stdout}"


def test_bug_063_dynamic_few_shot_retrieval_large_history_and_backfill(tmp_path):
    """BUG-063 (1):
    - Lưu kho lịch sử vượt mốc cũ 15 ca sửa nhãn / 2 mẫu biên soạn (`approved_history` & `label_corrections`).
    - `format_label_memory` và `format_style_memory` dùng TF-IDF tiếng Việt chọn bài tương đồng nhất
      (không tự rò rỉ `exclude_stem`), vẫn giữ cấu trúc doc-first (BUG-059).
    - `backfill_memory_from_workspace` nạp bài cũ từ `work/` mà không cộng trùng `total_approved_learned`.
    """
    from tomtat.memory import (
        backfill_memory_from_workspace,
        format_label_memory,
        format_style_memory,
        load_memory,
        record_approved_sample,
    )
    from tomtat.prompts import PromptRenderer
    from tomtat.state import write_json_atomic

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Tạo 2 bài y tế/dinh dưỡng cũ nằm sâu ở đầu lịch sử (sẽ bị đẩy khỏi top 15 nếu dùng cửa sổ trượt cũ)
    old_health_samples = [
        (
            "S63_HEALTH_1",
            "báo chí - công luận",
            "khoa học",
            "Cơ chế chuyển hóa insulin và đường huyết ở bệnh nhân tiểu đường tuýp hai phụ thuộc vào chế độ dinh dưỡng giàu chất xơ hòa tan.",
            "Cơ chế chuyển hóa insulin và đường huyết ở bệnh nhân tiểu đường tuýp hai phụ thuộc chất xơ hòa tan.",
            "Chuyển hóa insulin ở bệnh nhân tiểu đường tuýp hai gắn chặt với chất xơ hòa tan.",
        ),
        (
            "S63_HEALTH_2",
            "sinh hoạt hằng ngày",
            "khoa học",
            "Nghiên cứu lâm sàng về huyết áp tâm thu, cholesterol máu và chuyển hóa đường huyết cho thấy vai trò thiết yếu của chế độ ăn Địa Trung Hải.",
            "Nghiên cứu lâm sàng về huyết áp tâm thu và đường huyết khẳng định vai trò chế độ ăn Địa Trung Hải.",
            "Chế độ ăn Địa Trung Hải cải thiện huyết áp tâm thu và đường huyết theo nghiên cứu lâm sàng.",
        ),
    ]
    for stem, ai_lbl, hum_lbl, body, ext, ab in old_health_samples:
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 40, "units": [{"id": 1, "para": 1, "text": body, "words": 40}]}],
            "budget": {"total_words": 40},
        }
        st = {
            "stem": stem,
            "label": {"value": hum_lbl, "model_label": ai_lbl, "confidence": "trung_binh"},
            "abstract": {"text": ab + " (bản AI cũ)"},
        }
        record_approved_sample(work_dir, units, st, hum_lbl, ext, ab)

    # 2. Ghi thêm 20 bài thể thao / công nghệ mới hơn hoàn toàn khác chủ đề
    for i in range(1, 21):
        stem = f"S63_SPORT_{i:02d}"
        body = (
            f"Giải bóng đá ngoại hạng vòng {i} chứng kiến bàn thắng phút bù giờ trên sân vận động "
            f"cùng bản hợp đồng chuyển nhượng tiền đạo và huấn luyện viên trưởng."
        )
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 35, "units": [{"id": 1, "para": 1, "text": body, "words": 35}]}],
            "budget": {"total_words": 35},
        }
        st = {
            "stem": stem,
            "label": {"value": "báo chí - công luận", "model_label": "chính luận", "confidence": "thap"},
            "abstract": {"text": f"Tóm tắt bóng đá vòng {i}."},
        }
        record_approved_sample(
            work_dir,
            units,
            st,
            "báo chí - công luận",
            body,
            f"Vòng {i} giải bóng đá ngoại hạng có bàn thắng phút bù giờ.",
        )

    # 3. Thêm 3 bài khoa học về vật lý thiên văn mới hơn (không liên quan y tế)
    for i in range(1, 4):
        stem = f"S63_ASTRO_{i:02d}"
        body = (
            f"Kính thiên văn không gian quan sát hố đen siêu khối lượng và sóng hấp dẫn trong thiên hà xa xôi lần {i}."
        )
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 28, "units": [{"id": 1, "para": 1, "text": body, "words": 28}]}],
            "budget": {"total_words": 28},
        }
        st = {
            "stem": stem,
            "label": {"value": "khoa học", "model_label": "khoa học", "confidence": "cao"},
            "abstract": {"text": f"Hố đen và sóng hấp dẫn lần {i}."},
        }
        record_approved_sample(work_dir, units, st, "khoa học", body, f"Kính thiên văn quan sát hố đen lần {i}.")

    mem = load_memory(work_dir)
    assert mem["total_approved_learned"] == 25
    assert len(mem["approved_history"]) == 25
    assert len(mem["label_corrections"]) == 22  # vượt mốc cũ 15 ca

    # 4. Truy xuất cho văn bản y tế mới -> PHẢI kéo được S63_HEALTH_1 & S63_HEALTH_2 lên đầu!
    health_query = (
        "Cơ chế chuyển hóa insulin, đường huyết và huyết áp tâm thu ở người bệnh tiểu đường tuýp hai "
        "khi áp dụng chế độ dinh dưỡng giàu chất xơ hòa tan."
    )
    lbl_mem = format_label_memory(work_dir, query_text=health_query, exclude_stem="S63_NEW")
    assert "S63_HEALTH_1" in lbl_mem
    assert "S63_HEALTH_2" in lbl_mem
    # Không tự rò rỉ exclude_stem khi chạy lại chính bài đó
    lbl_mem_excl = format_label_memory(work_dir, query_text=health_query, exclude_stem="S63_HEALTH_1")
    assert "S63_HEALTH_1" not in lbl_mem_excl

    # format_style_memory cho phong cách 'khoa học' với query y tế phải chọn đúng 2 bài y tế thay vì 2 bài thiên văn mới hơn!
    st_mem = format_style_memory(work_dir, "khoa học", query_text=health_query, exclude_stem="S63_NEW", n_docs=1)
    assert "S63_HEALTH_1" in st_mem
    assert "S63_HEALTH_2" in st_mem
    assert "S63_ASTRO_03" not in st_mem

    # Kiểm tra bất biến BUG-059 (doc-first) khi render label.md có learned_label_memory
    cfg = load_config()
    renderer = PromptRenderer(cfg.prompts_dir)
    rendered_lbl = renderer.render(
        "label.md",
        docs=[{"n": 1, "words": 30}],
        source_text=health_query,
        learned_label_memory=lbl_mem,
    )
    assert rendered_lbl.index(health_query[:40]) < rendered_lbl.index("S63_HEALTH_1")

    # 5. Backfill từ thư mục work/<stem>/ cũ
    old_dir = work_dir / "S63_LEGACY_DONE"
    old_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(old_dir / "units.json", {
        "file": "S63_LEGACY_DONE.docx",
        "docs": [{"n": 1, "words": 45, "units": [{"id": 1, "para": 1, "text": "Quyết định ban hành nội quy quy chế làm việc tại cơ quan hành chính nhà nước theo đúng thẩm quyền.", "words": 20}]}],
        "budget": {"total_words": 45},
    })
    write_json_atomic(old_dir / "state.json", {
        "stem": "S63_LEGACY_DONE",
        "status": "da_xuat",
        "label": {"value": "hành chính - công vụ", "model_label": "khoa học", "confidence": "cao"},
        "extract": {"text": "Quyết định ban hành nội quy làm việc tại cơ quan hành chính nhà nước."},
        "abstract": {"text": "Cơ quan hành chính ban hành nội quy làm việc theo thẩm quyền."},
    })
    bf1 = backfill_memory_from_workspace(work_dir)
    assert bf1["imported_approved"] == 1
    assert bf1["summary"]["history_count"] == 26
    # Tổng total_approved_learned không cộng đúp sai lệch (vẫn >= 26)
    bf2 = backfill_memory_from_workspace(work_dir)
    assert bf2["imported_approved"] == 0
    assert bf2["summary"]["history_count"] == 26


def test_bug_063_manual_discard_and_adaptive_suspicious_learning_and_calibration(tmp_path, make_docx):
    """BUG-063 (2):
    1) Đánh dấu hủy thủ công trên file bình thường (`is_suspicious=False`):
       - Lưu bền `suspicious_decision='invalid'` & `suspicious_note` qua `sync_suspicious_state` / API.
       - Chặn chạy AI (rerun, batch), chặn `approve_and_export`, phản ánh đúng ở `/api/files`.
       - Hoàn tác (`decision=''`) mở khóa trở lại và xóa khỏi lịch sử học nghi hủy.
    2) Tự học đối chiếu (Contrastive Similarity):
       - Sau khi đánh dấu hủy 2 file rác kiểu mới (không dính luật cứng), file mới cùng kiểu tự động bị gắn cờ
         `[Học từ bài đã hủy]` và chặn tự động; trong khi bài trading/tài chính bình thường vẫn sạch (BUG-001).
    3) Hiệu chỉnh luật mềm (Calibration):
       - Đánh dấu `valid` 6 lần cho luật mềm `url_dump` -> lần thứ 7 tự động hạ luật mềm (hết báo oan).
       - Luật cứng `too_short` (< 35 từ) TUYỆT ĐỐI không bao giờ bị hạ dù bấm `valid` 6 lần.
       - Gọi `/api/memory/suspicious/reset-calibration` -> luật mềm bật lại bình thường.
    """
    from tomtat.memory import load_memory
    from tomtat.services import FileService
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    normal_text = (
        "Hầu hết các trader chuyên nghiệp không giao dịch với áp lực tâm lý quá lớn vì họ luôn tuân thủ kỷ luật quản lý vốn. "
        "Bạn cần tích lũy một lịch sử giao dịch đủ dài trên thị trường tài chính trước khi nâng quy mô đầu tư thực tế. "
        "Việc ghi chép nhật ký phân tích thị trường giúp giảm thiểu sai lầm cảm tính trong các phiên biến động mạnh."
    )
    make_docx(tmp_path / "input" / "S63001.docx", ["", normal_text, "AI ext", "AI abs"])

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. File bình thường ban đầu KHÔNG nghi hủy
    d0 = tc.get("/api/file/S63001").get_json()
    assert d0["state"]["is_suspicious"] is False
    assert d0["state"]["suspicious_decision"] == ""

    # Đánh dấu hủy thủ công kèm lý do
    r_inv = tc.post(
        "/api/file/S63001/suspicious-decision",
        json={"decision": "invalid", "note": "Quảng cáo / Spam / Biên lai"},
    )
    assert r_inv.status_code == 200
    inv_body = r_inv.get_json()
    assert inv_body["suspicious_decision"] == "invalid"
    assert inv_body["manual_discard"] is True
    assert inv_body["state"]["suspicious_decision"] == "invalid"
    assert inv_body["state"]["suspicious_note"] == "Quảng cáo / Spam / Biên lai"

    # Reload lại file vẫn bảo toàn quyết định hủy thủ công
    d1 = tc.get("/api/file/S63001").get_json()
    assert d1["state"]["is_suspicious"] is False
    assert d1["state"]["suspicious_decision"] == "invalid"
    assert d1["state"]["suspicious_note"] == "Quảng cáo / Spam / Biên lai"

    rows = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows["S63001.docx"]["suspicious_decision"] == "invalid"
    assert rows["S63001.docx"]["manual_discard"] is True
    assert rows["S63001.docx"]["suspicious_blocked"] is True

    # Chặn chạy AI (rerun + batch) và chặn duyệt xuất
    assert tc.post("/api/file/S63001/rerun", json={"step": "all", "mock": True}).status_code == 400
    b_res = tc.post("/api/batch/start", json={"stems": ["S63001"], "mock": True}).get_json()
    assert b_res["ok"] is False
    assert b_res["all_suspicious_blocked"] is True

    svc = FileService(cfg)
    app_res = svc.approve_and_export(
        "S63001", "sinh hoạt hằng ngày", normal_text[:100], "Quản lý vốn và kỷ luật tâm lý khi giao dịch."
    )
    assert app_res["ok"] is False
    assert "HỦY BÀI" in app_res["error"]

    # Đã lưu vào suspicious_history
    assert any(h["stem"] == "S63001" and h["decision"] == "invalid" for h in load_memory(cfg.work_dir)["suspicious_history"])

    # Hoàn tác (bỏ đánh dấu hủy) -> mở khóa hoàn toàn và xóa khỏi suspicious_history
    r_undo = tc.post("/api/file/S63001/suspicious-decision", json={"decision": ""})
    assert r_undo.status_code == 200
    assert r_undo.get_json()["suspicious_decision"] == ""
    assert not any(h["stem"] == "S63001" for h in load_memory(cfg.work_dir)["suspicious_history"])
    rows_undo = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows_undo["S63001.docx"]["suspicious_blocked"] is False

    # 2. Tự học đối chiếu (Contrastive Similarity): dạy 2 bài spam quảng cáo mới không dính luật cứng
    spam_1 = (
        "Xả kho siêu khuyến mãi giảm giá sốc cuối tuần cho toàn bộ khách hàng đặt mua combo mỹ phẩm dưỡng trắng da cao cấp. "
        "Inbox ngay số điện thoại để nhận mã giảm giá freeship toàn quốc và quà tặng kèm theo đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu phát hiện hàng giả hàng nhái, số lượng ưu đãi có hạn dành cho khách đăng ký sớm."
    )
    spam_2 = (
        "Siêu khuyến mãi xả kho giảm giá sốc cuối tuần cho khách hàng đặt mua combo mỹ phẩm dưỡng trắng da chính hãng. "
        "Nhắn tin inbox số điện thoại để nhận mã giảm giá freeship toàn quốc cùng nhiều quà tặng hấp dẫn trong hôm nay. "
        "Hoàn tiền gấp đôi nếu phát hiện hàng nhái, số lượng ưu đãi có hạn chỉ áp dụng cho khách chốt đơn sớm nhất."
    )
    spam_new = (
        "Khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da cao cấp chính hãng. "
        "Inbox để lại số điện thoại nhận ngay mã freeship toàn quốc và quà tặng đi kèm cho mọi đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu hàng giả, số lượng ưu đãi rất có hạn cho khách đặt mua sớm."
    )
    make_docx(tmp_path / "input" / "S63010.docx", ["", spam_1, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63011.docx", ["", spam_2, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63012.docx", ["", spam_new, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63022.docx", ["", normal_text, "AI ext", "AI abs"])

    # Trước khi dạy, S63012 chưa dính luật cứng
    assert tc.get("/api/file/S63012").get_json()["state"]["is_suspicious"] is False

    # Đánh dấu hủy thủ công S63010 & S63011
    tc.post("/api/file/S63010/suspicious-decision", json={"decision": "invalid", "note": "Quảng cáo / Spam"})
    tc.post("/api/file/S63011/suspicious-decision", json={"decision": "invalid", "note": "Quảng cáo / Spam"})

    # Bây giờ S63012 tự động bị phát hiện bởi tầng tự học `[Học từ bài đã hủy]` và chặn chạy AI!
    d_spam_new = tc.get("/api/file/S63012").get_json()
    assert d_spam_new["state"]["is_suspicious"] is True
    assert any("[Học từ bài đã hủy]" in r for r in d_spam_new["state"]["suspicious_reasons"])
    assert tc.post("/api/file/S63012/rerun", json={"step": "all", "mock": True}).status_code == 400

    # Bài trading/tài chính bình thường S63022 vẫn hoàn toàn sạch (không báo oan - BUG-001)
    d_clean = tc.get("/api/file/S63022").get_json()
    assert d_clean["state"]["is_suspicious"] is False
    assert d_clean["state"]["suspicious_reasons"] == []

    # 3. Hiệu chỉnh luật mềm `url_dump` (>= 6 lần báo nhầm -> tự hạ) và bảo vệ luật cứng `too_short`
    for idx in range(1, 7):
        url_doc = " ".join(
            f"Nguồn tư liệu tham khảo học thuật số {j} cho chuyên đề {idx} tại https://edu.example.org/doc/{idx}/{j} trình bày chi tiết."
            for j in range(1, 7)
        )
        stem = f"S63U{idx:02d}"
        make_docx(tmp_path / "input" / f"{stem}.docx", ["", url_doc, "AI ext", "AI abs"])
        assert tc.get(f"/api/file/{stem}").get_json()["state"]["is_suspicious"] is True
        r_v = tc.post(f"/api/file/{stem}/suspicious-decision", json={"decision": "valid", "enqueue_batch": False})
        assert r_v.status_code == 200
        assert r_v.get_json()["suspicious_decision"] == "valid"

    # File thứ 7 cùng dạng `url_dump` -> luật mềm đã tự hạ nên KHÔNG còn chặn oan!
    url_doc_7 = " ".join(
        f"Nguồn tư liệu tham khảo học thuật số {j} cho chuyên đề mới tại https://edu.example.org/doc/7/{j} trình bày chi tiết."
        for j in range(1, 7)
    )
    make_docx(tmp_path / "input" / "S63U07.docx", ["", url_doc_7, "AI ext", "AI abs"])
    d_u7 = tc.get("/api/file/S63U07").get_json()
    assert d_u7["state"]["is_suspicious"] is False

    # Kiểm tra luật cứng `too_short` (< 35 từ): dù đánh dấu valid 6 lần vẫn KHÔNG BAO GIỜ bị tắt!
    for idx in range(1, 7):
        stem = f"S63T{idx:02d}"
        make_docx(tmp_path / "input" / f"{stem}.docx", ["", f"Câu ngắn số {idx} chỉ vài từ.", "AI ext", "AI abs"])
        tc.post(f"/api/file/{stem}/suspicious-decision", json={"decision": "valid", "enqueue_batch": False})
    make_docx(tmp_path / "input" / "S63T07.docx", ["", "Đoạn siêu ngắn bảy từ thôi.", "AI ext", "AI abs"])
    assert tc.get("/api/file/S63T07").get_json()["state"]["is_suspicious"] is True

    # Reset hiệu chỉnh -> S63U07 bị phát hiện lại bởi `url_dump`
    r_rst = tc.post("/api/memory/suspicious/reset-calibration", json={})
    assert r_rst.status_code == 200
    assert tc.get("/api/file/S63U07").get_json()["state"]["is_suspicious"] is True


def test_bug_063_distill_rules_flash_lite_only_api_and_prompt_injection(tmp_path, monkeypatch):
    """BUG-063 (3):
    - `config.yaml` khóa cứng `distill_rules` vào `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`
      (0 RPD lên Hydrogen / 3.8 / 3.6 kể cả khi `reserve_lite_until_non_lite_exhausted=True`).
    - API `/api/memory`, `/api/memory/distill`, `/api/memory/rules`, `/api/memory/suspicious/delete`
      hoạt động đầy đủ và chèn quy tắc vào `format_label_memory` & `format_style_memory` theo cờ `enabled`.
    """
    import yaml
    from tomtat.llm import GeminiClient
    from tomtat.memory import format_label_memory, format_style_memory, record_approved_sample
    from tomtat.web import create_app

    # 1. Hợp đồng config.yaml & định tuyến GeminiClient
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["model_by_step"]["distill_rules"] == "gemini-3.5-flash-lite"
    assert g_raw["fallback_models_by_step"]["distill_rules"] == ["gemini-3.1-flash-lite"]
    # Không phá vỡ assertion BUG-036 / BUG-051 trên thinking_level
    assert g_raw["thinking_level"] == {
        "label": "low",
        "extract": "medium",
        "label_extract": "medium",
        "abstract": "medium",
        "judge": "low",
    }

    keys = ["AIzaBug63Key_0001", "AIzaBug63Key_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    client = GeminiClient(cfg, keys)
    assert client.models_chain_for_step("distill_rules") == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    # Kể cả khi reserve_lite_until_non_lite_exhausted=True và Hydrogen còn full RPD,
    # bước distill_rules chỉ chạy trên Flash-Lite, tuyệt đối không đụng Hydrogen/3.8/3.6
    ordered = client._ordered_models_for_call("distill_rules")
    assert ordered == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # 2. Luồng Web API đầy đủ với mock client
    units = {
        "file": "S63D01.docx",
        "docs": [{"n": 1, "words": 30, "units": [{"id": 1, "para": 1, "text": "Mình chia sẻ kinh nghiệm cá nhân khi học ngoại ngữ mỗi buổi sáng ở nhà.", "words": 15}]}],
        "budget": {"total_words": 30},
    }
    st = {
        "stem": "S63D01",
        "label": {"value": "sinh hoạt hằng ngày", "model_label": "báo chí - công luận", "confidence": "trung_binh"},
        "abstract": {"text": "Bản AI cũ hơi dài dòng."},
    }
    record_approved_sample(
        cfg.work_dir,
        units,
        st,
        "sinh hoạt hằng ngày",
        "Mình chia sẻ kinh nghiệm cá nhân khi học ngoại ngữ mỗi sáng.",
        "Chia sẻ kinh nghiệm học ngoại ngữ buổi sáng tại nhà.",
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_info = tc.get("/api/memory")
    assert r_info.status_code == 200
    info_json = r_info.get_json()
    assert info_json["distill_model_chain"] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert info_json["history_count"] == 1

    r_dist = tc.post("/api/memory/distill", json={"mock": True})
    assert r_dist.status_code == 200
    dist_json = r_dist.get_json()
    assert dist_json["ok"] is True
    assert len(dist_json["summary"]["distilled_rules"]["label_rules"]) >= 1
    assert len(dist_json["summary"]["distilled_rules"]["abstract_rules"]) >= 1

    # Chỉnh sửa quy tắc thủ công & bật áp dụng -> phải xuất hiện trong format_label_memory & format_style_memory
    r_save = tc.post(
        "/api/memory/rules",
        json={
            "enabled": True,
            "label_rules": ["Quy tắc nhãn tùy chỉnh 63: bài tâm sự xưng mình/tôi -> sinh hoạt hằng ngày."],
            "abstract_rules": ["Quy tắc biên soạn tùy chỉnh 63: giữ nguyên số liệu gốc."],
        },
    )
    assert r_save.status_code == 200
    lbl_prompt_mem = format_label_memory(cfg.work_dir, query_text="Mình tâm sự chuyện học tập")
    abs_prompt_mem = format_style_memory(cfg.work_dir, "sinh hoạt hằng ngày", query_text="kinh nghiệm học tập")
    assert "Quy tắc nhãn tùy chỉnh 63" in lbl_prompt_mem
    assert "Quy tắc biên soạn tùy chỉnh 63" in abs_prompt_mem

    # Tắt cờ enabled -> quy tắc ngừng chèn vào prompt
    tc.post("/api/memory/rules", json={"enabled": False})
    assert "Quy tắc nhãn tùy chỉnh 63" not in format_label_memory(cfg.work_dir, query_text="Mình tâm sự")
    assert "Quy tắc biên soạn tùy chỉnh 63" not in format_style_memory(cfg.work_dir, "sinh hoạt hằng ngày")


def test_bug_063_frontend_manual_discard_and_memory_modal_contract():
    """BUG-063 (4): Kiểm tra hợp đồng HTML/CSS/JS cho nút Đánh dấu hủy thủ công & Hộp thoại Bộ nhớ học,
    bảo toàn 4 nút `.ai-rerun-bar` (BUG-057) và kiểm thử runtime Node ESM trên `sidebar.js`."""
    import re
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    css = read_frontend_source("css")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    modals_js = read_frontend_source("modals")

    # Giữ nguyên bất biến BUG-057 (đúng 4 nút data-rerun trong .ai-rerun-bar)
    rerun_btns = re.findall(r'data-rerun="([^"]+)"', html)
    assert rerun_btns == ["all", "from_extract", "from_abstract", "judge"]

    for token in ("btn-manual-discard", "btn-memory-modal", "mode-badge-clickable"):
        assert token in html, f"Thiếu {token} trong index.html"
    for cls in (".discard-modal-box", ".discard-chip", ".mem-modal-wrap", ".mem-rules-grid", ".mem-table"):
        assert cls in css, f"Thiếu {cls} trong app.css"
    assert "openManualDiscardModal" in app_js and "openManualDiscardModal" in editor_js
    assert "openMemoryModal" in app_js and "openMemoryModal" in modals_js
    assert "/api/memory/distill" in modals_js
    assert "/api/memory/backfill" in modals_js
    assert "/api/memory/rules" in modals_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elems = new Map([["filter-status", {{ value: "" }}]]);
globalThis.document = {{
  getElementById: (id) => elems.get(id) || null,
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ isRowSuspiciousBlocked, pendingFiles }} = await import("{modules_dir}/sidebar.js");

store.FILES = [
  {{ file: "S1.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "" }},
  {{ file: "S2.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "valid" }},
  {{ file: "S3.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "invalid" }},
  {{ file: "S4.docx", status: "chua_xu_ly", is_suspicious: false, suspicious_decision: "" }},
  {{ file: "S5.docx", status: "chua_xu_ly", is_suspicious: false, suspicious_decision: "invalid", manual_discard: true }},
];

assert.equal(isRowSuspiciousBlocked(store.FILES[0]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[1]), false);
assert.equal(isRowSuspiciousBlocked(store.FILES[2]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[3]), false);
assert.equal(isRowSuspiciousBlocked(store.FILES[4]), true);

elems.get("filter-status").value = "__suspicious_invalid__";
assert.deepEqual(pendingFiles().map((r) => r.file).sort(), ["S3.docx", "S5.docx"]);
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test thất bại:\n{proc.stderr}\n{proc.stdout}"


def test_bug_084_learned_suspicious_indexed_exact_equivalence_and_cache_invalidation(tmp_path, monkeypatch):
    """BUG-084 (1):
    - Chỉ mục TF-IDF dựng sẵn trong `evaluate_learned_suspicious` phải cho kết quả toán học
      trùng khớp hoàn toàn với bản tính toàn bộ `_compute_tfidf_cosine_batch` trên cả bài sạch,
      bài trùng mẫu hủy, bài trùng bài hợp lệ (margin), và trường hợp `exclude_stem` nằm trong corpus.
    - `evaluate_suspicious_rules` cache theo digest nội dung, không bị nhiễm khi sửa dict trả về
      và tự tính lại ngay khi nội dung `units` thay đổi.
    - Ghi cập nhật `learned_memory.json` (duyệt bài / phản hồi nghi hủy / reset hiệu chỉnh) phải
      vô hiệu hóa cache chỉ mục ngay lập tức (kể cả trong cùng 1 tick thời gian tệp).
    """
    from tomtat.checks import suspicious as susp_mod
    from tomtat import memory as mem_mod

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    def _mk_units(stem: str, text: str) -> dict:
        w = len(text.split())
        return {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": w, "units": [{"id": 1, "words": w, "text": text}]}],
            "budget": {"total_words": w},
        }

    # Tạo 120 bài đã duyệt + 3 bài valid + 2 bài invalid trong learned_memory.json
    approved_hist = []
    for i in range(120):
        txt = (
            f"Báo cáo kinh tế xã hội số {i} phân tích tăng trưởng xuất khẩu nông sản, công nghiệp chế biến, "
            f"hạ tầng giao thông vùng đồng bằng sông Cửu Long và kế hoạch chuyển đổi số năm {2020 + (i % 7)}. "
            f"Các chuyên gia nhận định chính sách tín dụng xanh sẽ thúc đẩy doanh nghiệp mở rộng sản xuất bền vững."
        )
        u_i = _mk_units(f"APP{i:03d}", txt)
        approved_hist.append({
            "stem": f"APP{i:03d}",
            "n_docs": 1,
            "human_approved": "báo chí - công luận",
            "snippet": txt,
            "features": mem_mod.extract_document_features(u_i),
        })

    spam_1 = (
        "Xả kho siêu khuyến mãi giảm giá sốc cuối tuần cho khách hàng đặt mua combo mỹ phẩm dưỡng trắng da cao cấp. "
        "Inbox ngay số điện thoại để nhận mã freeship toàn quốc và quà tặng kèm đơn hàng trong hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu phát hiện hàng giả hàng nhái, số lượng ưu đãi rất có hạn."
    )
    spam_2 = (
        "Siêu khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da chính hãng. "
        "Nhắn tin inbox số điện thoại để nhận ngay mã freeship toàn quốc cùng quà tặng hấp dẫn hôm nay. "
        "Hoàn tiền gấp đôi nếu hàng nhái, số lượng ưu đãi có hạn dành riêng cho khách chốt đơn sớm."
    )
    valid_special = (
        "Chính phủ ban hành nghị quyết mới về phát triển hạ tầng năng lượng tái tạo điện gió ngoài khơi "
        "và lưới truyền tải điện quốc gia giai đoạn 2026 đến 2035 nhằm đảm bảo an ninh năng lượng."
    )

    susp_hist = [
        {
            "stem": "INV001",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": mem_mod.extract_document_features(_mk_units("INV001", spam_1)),
            "snippet": spam_1,
        },
        {
            "stem": "INV002",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": mem_mod.extract_document_features(_mk_units("INV002", spam_2)),
            "snippet": spam_2,
        },
        {
            "stem": "VAL001",
            "decision": "valid",
            "source": "auto_flagged",
            "user_reason": "",
            "triggered_rules": ["url_dump"],
            "features": mem_mod.extract_document_features(_mk_units("VAL001", valid_special)),
            "snippet": valid_special,
        },
    ]

    mem_data = mem_mod._default_memory()
    mem_data["approved_history"] = approved_hist
    mem_data["suspicious_history"] = susp_hist
    mem_data["suspicious_rule_stats"] = mem_mod.recompute_suspicious_rule_stats(susp_hist)
    with mem_mod._MEMORY_LOCK:
        mem_mod._save_memory_unlocked(work_dir, mem_data)

    # Hàm tham chiếu tính trực tiếp toàn bộ corpus bằng _compute_tfidf_cosine_batch
    def _ref_eval(units_data: dict, excl: str) -> dict:
        m = mem_mod.load_memory(work_dir)
        cal_dis = bool(m.get("suspicious_calibration_disabled", False))
        rstats = m.get("suspicious_rule_stats") or {}
        supp = set() if cal_dis else {
            rid for rid, info in rstats.items()
            if isinstance(info, dict) and info.get("suppressed") and rid not in mem_mod.HARD_SUSPICIOUS_RULES
        }
        sh = list(m.get("suspicious_history") or [])
        ah = list(m.get("approved_history") or [])
        invs = [h for h in sh if isinstance(h, dict) and h.get("decision") == "invalid" and str(h.get("stem") or "") != excl and h.get("snippet")]
        if not invs:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        q_txt = mem_mod._full_text_from_units(units_data, max_chars=1200)
        q_toks = mem_mod._tokenize_vi(q_txt)
        if len(q_toks) < 6:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        q_feat = mem_mod.extract_document_features(units_data)
        vals, seen_v = [], set()
        for h in sh:
            if not isinstance(h, dict) or h.get("decision") != "valid":
                continue
            sn = str(h.get("stem") or "")
            if not sn or sn == excl or sn in seen_v or not h.get("snippet"):
                continue
            seen_v.add(sn)
            vals.append(h)
        for h in ah[:300]:
            if not isinstance(h, dict):
                continue
            sn = str(h.get("stem") or "")
            if not sn or sn == excl or sn in seen_v or not h.get("snippet"):
                continue
            seen_v.add(sn)
            vals.append(h)
        sims = mem_mod._compute_tfidf_cosine_batch(q_toks, [mem_mod._tokenize_vi(it.get("snippet")) for it in (invs + vals)])
        n_inv = len(invs)
        inv_m = []
        for it, ts in zip(invs, sims[:n_inv]):
            if ts < mem_mod.LEARNED_SUSP_MIN_TEXT_SIM:
                continue
            ss = mem_mod._structural_similarity(q_feat, it.get("features"))
            inv_m.append((0.75 * ts + 0.25 * ss, ts, it))
        if not inv_m:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        v_sc = []
        for it, ts in zip(vals, sims[n_inv:]):
            if ts <= 0.0:
                continue
            ss = mem_mod._structural_similarity(q_feat, it.get("features"))
            v_sc.append(0.75 * ts + 0.25 * ss)
        bv = max(v_sc, default=0.0)
        inv_m.sort(key=lambda x: (-x[0], -x[1]))
        tc_v, tt_v, ti = inv_m[0]
        trig, ms = False, tc_v
        if tc_v >= mem_mod.LEARNED_SUSP_SINGLE_THRESHOLD and tc_v >= bv + mem_mod.LEARNED_SUSP_VALID_MARGIN:
            trig = True
        elif len(inv_m) >= 2:
            sc_v = inv_m[1][0]
            avg2 = (tc_v + sc_v) / 2.0
            if sc_v >= mem_mod.LEARNED_SUSP_CLUSTER_SECOND_MIN and avg2 >= mem_mod.LEARNED_SUSP_CLUSTER_AVG_THRESHOLD and avg2 >= bv + mem_mod.LEARNED_SUSP_VALID_MARGIN:
                trig, ms = True, avg2
        reasons, bm = [], None
        if trig:
            rs = str(ti.get("stem") or "")
            rr = str(ti.get("user_reason") or "").strip()
            suf = f", lý do trước đó: {rr}" if rr else ""
            reasons.append(f"[Học từ bài đã hủy] Nội dung & cấu trúc rất giống bài đã hủy `{rs}` (độ tương đồng {int(round(ms*100))}%{suf}).")
            bm = {"ref_stem": rs, "score": round(ms, 3), "text_sim": round(tt_v, 3), "best_valid_sim": round(bv, 3), "user_reason": rr}
        return {"suppressed_rules": supp, "learned_reasons": reasons, "best_invalid_match": bm}

    spam_new = (
        "Khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da cao cấp chính hãng. "
        "Inbox ngay số điện thoại nhận mã freeship toàn quốc và quà tặng kèm đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu hàng giả, số lượng ưu đãi có hạn cho khách đặt mua sớm."
    )
    clean_new = (
        "Bệnh viện tuyến trung ương triển khai kỹ thuật phẫu thuật nội soi ít xâm lấn giúp bệnh nhân hồi phục "
        "nhanh chóng, giảm thời gian nằm viện và tiết kiệm chi phí điều trị đáng kể cho người dân."
    )

    test_cases = [
        ("NEW_CLEAN", _mk_units("NEW_CLEAN", clean_new)),
        ("NEW_SPAM", _mk_units("NEW_SPAM", spam_new)),
        ("APP010", _mk_units("APP010", approved_hist[10]["snippet"])),
        ("INV001", _mk_units("INV001", spam_1)),
        ("VAL001", _mk_units("VAL001", valid_special)),
    ]
    for stem, u_case in test_cases:
        got = mem_mod.evaluate_learned_suspicious(work_dir, u_case, exclude_stem=stem)
        exp = _ref_eval(u_case, stem)
        assert got == exp, f"Lệch kết quả với stem={stem}: got={got} != exp={exp}"

    assert mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")["learned_reasons"]
    assert not mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_CLEAN", clean_new), exclude_stem="NEW_CLEAN")["learned_reasons"]

    # Cache hit: gọi lại không chạy lại _tokenize_vi
    orig_tok = mem_mod._tokenize_vi
    tok_calls = []
    monkeypatch.setattr(mem_mod, "_tokenize_vi", lambda txt: (tok_calls.append(txt), orig_tok(txt))[1])
    _ = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_CLEAN", clean_new), exclude_stem="NEW_CLEAN")
    _ = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")
    assert len(tok_calls) == 0, f"Cache hit không được chạy lại _tokenize_vi, nhưng đã chạy {len(tok_calls)} lần"

    # Kiểm tra vô hiệu hóa cache ngay khi xóa mẫu invalid khỏi bộ nhớ
    monkeypatch.setattr(mem_mod, "_tokenize_vi", orig_tok)
    mem_mod.delete_suspicious_history_item(work_dir, "INV001")
    mem_mod.delete_suspicious_history_item(work_dir, "INV002")
    after_del = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")
    assert after_del["learned_reasons"] == []

    # Kiểm tra cache evaluate_suspicious_rules theo content digest và chống đột biến
    uncached_calls = []
    orig_uncached = susp_mod._evaluate_suspicious_rules_uncached
    monkeypatch.setattr(
        susp_mod,
        "_evaluate_suspicious_rules_uncached",
        lambda d: (uncached_calls.append(1), orig_uncached(d))[1],
    )
    u_mut = _mk_units("MUT01", "Đoạn quá ngắn chỉ năm từ.")
    hits_1 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert len(hits_1) == 1 and hits_1[0]["rule_id"] == "too_short"
    hits_1[0]["rule_id"] = "corrupted_by_caller"
    hits_2 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert hits_2[0]["rule_id"] == "too_short", "Đột biến kết quả trả về không được làm hỏng cache"
    assert len(uncached_calls) == 1, "Lần gọi thứ 2 với nội dung không đổi phải trúng cache"
    # Đổi nội dung in-place -> digest đổi -> bắt buộc tính lại
    u_mut["docs"][0]["units"][0]["text"] = clean_new
    u_mut["docs"][0]["units"][0]["words"] = len(clean_new.split())
    hits_3 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert hits_3 == []
    assert len(uncached_calls) == 2


def test_bug_084_fast_file_switch_files_list_and_approve_with_large_memory(tmp_path, make_docx, monkeypatch):
    """BUG-084 (2):
    Với 50 file trong input/ + 180 bài duyệt và 2 bài hủy trong learned_memory.json:
    - GET /api/files (warm) và ngay sau POST /approve phải phản hồi nhanh (< 600ms, không quét lại
      toàn bộ 180 snippet corpus trên mỗi file).
    - GET /api/file/<stem> không gọi trùng sync_suspicious_state qua inspect_file và phản hồi < 150ms.
    """
    import time as _time
    from tomtat import memory as mem_mod
    from tomtat.services.file_service import FileService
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)

    # Tạo 50 file .docx có nháp đạt chuẩn sẵn để chuyển file và duyệt thử
    base_sents = [
        "Ngành công nghệ thông tin Việt Nam ghi nhận mức tăng trưởng ổn định trong năm nay nhờ nhu cầu chuyển đổi số mạnh mẽ từ doanh nghiệp vừa và nhỏ.",
        "Nhiều đơn vị đã đầu tư xây dựng hạ tầng dữ liệu tập trung nhằm nâng cao hiệu quả vận hành và phục vụ khách hàng tốt hơn.",
        "Các chương trình đào tạo nhân lực kỹ thuật số tại trường đại học được mở rộng để đáp ứng yêu cầu thực tiễn của thị trường lao động.",
        "Chuyên gia dự báo doanh thu xuất khẩu phần mềm và dịch vụ công nghệ sẽ tiếp tục duy trì đà tăng tích cực trong các quý tới.",
        "Bên cạnh đó, việc chuẩn hóa an toàn thông tin và bảo vệ dữ liệu cá nhân được xem là nền tảng quan trọng để phát triển bền vững.",
    ]
    base_text = " ".join(base_sents)
    sample_extract = " ".join(base_sents[:2])
    sample_abstract = "Công nghệ thông tin Việt Nam tăng trưởng ổn định nhờ chuyển đổi số và đầu tư hạ tầng dữ liệu."

    svc = FileService(cfg)
    for i in range(1, 51):
        stem = f"S84{i:03d}"
        p = tmp_path / "input" / f"{stem}.docx"
        txt_i = f"Bản tin số {i}. {base_text}"
        make_docx(p, ["", txt_i, "AI ext", "AI abs"])
        ws, st, units = svc.inspect_file(p)
        st["status"] = "da_co_nhap"
        st["label"] = {"value": "báo chí - công luận", "confidence": "cao", "model_used": "mock"}
        st["extract"] = {"text": sample_extract, "words": len(sample_extract.split()), "selections": {"1": [2, 3]}, "model_used": "mock"}
        st["abstract"] = {"text": sample_abstract, "words": len(sample_abstract.split()), "model_used": "mock"}
        ws.save_state(st)

    # Nạp 180 bài đã duyệt + 2 bài hủy vào learned_memory.json
    mem_data = mem_mod._default_memory()
    for i in range(180):
        snip = (
            f"Tin tức thị trường số {i} ghi nhận xu hướng tiêu dùng xanh, tối ưu chuỗi cung ứng "
            f"và cải tiến quy trình sản xuất công nghiệp sạch tại nhiều khu công nghiệp trọng điểm."
        )
        mem_data["approved_history"].append({
            "stem": f"HIST{i:03d}",
            "n_docs": 1,
            "human_approved": "báo chí - công luận",
            "snippet": snip,
            "features": {"total_words": 40, "n_docs": 1, "n_units": 2},
        })
    mem_data["suspicious_history"] = [
        {
            "stem": "BAD01",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": {"total_words": 45, "n_docs": 1, "n_units": 3},
            "snippet": "Xả kho siêu khuyến mãi giảm giá sốc combo mỹ phẩm trắng da inbox số điện thoại freeship hoàn tiền gấp đôi.",
        },
        {
            "stem": "BAD02",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Rác",
            "triggered_rules": [],
            "features": {"total_words": 45, "n_docs": 1, "n_units": 3},
            "snippet": "Nhận voucher giảm giá cực sốc mua một tặng một toàn bộ sản phẩm đặt hàng ngay hôm nay miễn phí giao hàng.",
        },
    ]
    mem_data["total_approved_learned"] = 180
    with mem_mod._MEMORY_LOCK:
        mem_mod._save_memory_unlocked(cfg.work_dir, mem_data)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # Làm ấm cache lần đầu
    r0 = tc.get("/api/files")
    assert r0.status_code == 200
    assert len(r0.get_json()["files"]) == 50

    # Đếm số lần gọi _tokenize_vi trong lúc chạy warm /api/files và /api/file/<stem>
    orig_tok = mem_mod._tokenize_vi
    tok_calls = []
    monkeypatch.setattr(mem_mod, "_tokenize_vi", lambda txt: (tok_calls.append(txt), orig_tok(txt))[1])

    t0 = _time.perf_counter()
    r_list = tc.get("/api/files")
    dt_list = _time.perf_counter() - t0
    assert r_list.status_code == 200
    assert len(tok_calls) == 0, f"Warm GET /api/files không được chạy lại _tokenize_vi, nhưng chạy {len(tok_calls)} lần"
    assert dt_list < 0.6, f"Warm GET /api/files quá chậm ({dt_list:.3f}s)"

    # Chuyển giữa 5 file liên tiếp phải rất nhanh và không chạy lại _tokenize_vi
    for idx in range(1, 6):
        t0 = _time.perf_counter()
        r_det = tc.get(f"/api/file/S84{idx:03d}")
        dt_det = _time.perf_counter() - t0
        assert r_det.status_code == 200
        assert dt_det < 0.25, f"GET /api/file/S84{idx:03d} quá chậm ({dt_det:.3f}s)"
    assert len(tok_calls) == 0

    # Duyệt 1 file -> cập nhật learned_memory.json -> tải lại /api/files + mở file tiếp theo
    # Chỉ được phép tokenize tối đa số ít snippet mới (<= 3), tuyệt đối không tokenize lại 180 bài cũ!
    t_app = _time.perf_counter()
    r_app = tc.post(
        "/api/file/S84001/approve",
        json={
            "style": "báo chí - công luận",
            "extract": sample_extract,
            "abstract": sample_abstract,
            "confirm_warnings": True,
            "allow_overwrite_content": True,
        },
    )
    assert r_app.status_code == 200 and r_app.get_json()["ok"] is True
    r_list_after = tc.get("/api/files")
    assert r_list_after.status_code == 200
    r_next = tc.get("/api/file/S84002")
    assert r_next.status_code == 200
    dt_approve_flow = _time.perf_counter() - t_app

    assert len(tok_calls) <= 3, (
        f"Sau khi duyệt bài, chỉ nên tokenize snippet mới vừa ghi; nhưng đã gọi _tokenize_vi {len(tok_calls)} lần"
    )
    assert dt_approve_flow < 1.5, f"Toàn luồng Duyệt + tải danh sách + chuyển file tiếp quá chậm ({dt_approve_flow:.3f}s)"


def test_bug_084_frontend_approve_parallel_switch_and_no_redundant_current_reload():
    """BUG-084 (3):
    Khi bấm Duyệt & Ghi .docx trên frontend:
    - Chống bấm đúp khi đang gửi request (`_approvingInFlight`).
    - Gọi `loadFileList(true, { skipCurrentSync: true })` và `selectFile(nextStem)` SONG SONG
      (không tải lại `/api/file/<approvedStem>` rồi mới chuyển sang file tiếp theo).
    - Giữ đúng highlight `.active` trên `nextStem` kể cả khi `/api/files` trả về sau `/api/file/<nextStem>`.
    """
    import shutil
    import subprocess
    import textwrap

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = textwrap.dedent(f"""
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
        classList: null,
        get className() {{ return _className; }},
        set className(v) {{ _className = String(v || ""); el.classList._syncFromStr(_className); }},
        get innerHTML() {{ return _innerHTML; }},
        set innerHTML(v) {{
          _innerHTML = String(v || "");
          if (_innerHTML === "") el.children = [];
        }},
        appendChild(child) {{
          if (child && child.__isFrag) {{
            for (const c of child.children) el.children.push(c);
          }} else {{
            el.children.push(child);
          }}
          return child;
        }},
        addEventListener() {{}},
        setAttribute() {{}},
        removeAttribute() {{}},
        scrollIntoView() {{}},
        querySelector(sel) {{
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
      "cnt-suspicious", "cnt-suspicious-wrap", "cnt-approved", "badge-pending", "done-count",
      "cnt-unprocessed-wrap", "btn-clear-pending", "btn-clear-approved", "empty-state", "editor-pane",
      "cur-filename", "cur-meta", "cur-status", "flags-box", "suspicious-review-banner", "btn-manual-discard",
      "label-stale-prompt", "abstract-stale-prompt", "card-extract", "card-abstract", "stale-badge-extract",
      "stale-badge-abstract", "stale-badge-judge", "query-box", "budget-hint", "ai-extract-ref",
      "ai-abstract-ref", "model-badge-label", "model-badge-extract", "model-badge-abstract", "model-badge-judge",
      "sel-style", "label-conf", "label-reason", "label-per-doc", "txt-extract", "txt-abstract",
      "version-note", "ai-note", "btn-clear-ai-note", "sel-rerun-model", "btn-reset-rerun-model",
      "docs-container", "m-total", "m-ext", "ext-word-inline", "m-compress",
      "m-abs", "abs-word-inline", "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio",
      "m-edit-cov", "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve",
      "judge-card", "judge-content", "versions-list", "cur-version-badge", "version-dirty-badge",
      "versions-count", "versions-count-btn", "btn-save", "btn-rollback-prev", "btn-stop-file-ai",
      "batch-progress", "btn-stop-batch", "btn-run-pending", "btn-memory-modal", "mode-badge", "toast",
      "rpd-models-list", "sel-concurrency"
    ]) {{
      els.set(id, makeEl(id));
    }}

    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      createDocumentFragment: () => ({{ __isFrag: true, children: [], appendChild(c) {{ this.children.push(c); return c; }} }}),
      querySelector: (sel) => {{
        if (sel === "#file-list .file-item.active") {{
          return els.get("file-list").children.find((c) => c.classList.contains("active")) || null;
        }}
        return null;
      }},
      querySelectorAll: () => [],
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const requests = [];
    let releaseFilesList = null;
    const filesListPending = new Promise((resolve) => {{ releaseFilesList = resolve; }});
    let nextFileRequestedBeforeFilesListFinished = false;
    let filesListResolved = false;

    globalThis.fetch = async (url) => {{
      const u = String(url);
      requests.push(u);
      if (u === "/api/file/S84002/approve") {{
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            ok: true,
            fill: {{ output: "output/S84002.docx" }},
            state: {{
              stem: "S84002", file: "S84002.docx", status: "da_xuat", status_vi: "đã xuất",
              updated_at: "2026-11-26T04:00:01", current_version: 2,
              label: {{ value: "báo chí - công luận" }}, extract: {{ text: "e", words: 1, selections: {{}} }},
              abstract: {{ text: "a", words: 1 }}, checks: {{ n_errors: 0, n_warnings: 0, metrics: {{}}, issues: [] }},
              flags: [], stale_steps: [],
            }},
            versions: [],
          }}),
        }};
      }}
      if (u === "/api/files") {{
        await filesListPending;
        filesListResolved = true;
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            files: [
              {{ file: "S84002.docx", status: "da_xuat", status_vi: "đã xuất", label: "báo chí - công luận", updated_at: "2026-11-26T04:00:01", n_errors: 0, n_warnings: 0 }},
              {{ file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", updated_at: "2026-11-26T03:00:00", n_errors: 0, n_warnings: 0 }},
            ],
            llm_provider: "openai_compat",
            provider_info: {{ base_url: "http://127.0.0.1:4981/openai/v1", primary_model: "gemini-pro" }},
            rpd_status: [],
            running_stems: [],
          }}),
        }};
      }}
      if (u === "/api/file/S84001") {{
        if (!filesListResolved) nextFileRequestedBeforeFilesListFinished = true;
        // Nhả /api/files sau khi /api/file/S84001 đã được yêu cầu song song
        releaseFilesList();
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            state: {{
              stem: "S84001", file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp",
              updated_at: "2026-11-26T03:00:00", current_version: 1,
              label: {{ value: "báo chí - công luận" }}, extract: {{ text: "e1", words: 1, selections: {{}} }},
              abstract: {{ text: "a1", words: 1 }}, checks: {{ n_errors: 0, n_warnings: 0, metrics: {{}}, issues: [] }},
              flags: [], stale_steps: [],
            }},
            units: {{
              query: "q",
              budget: {{ total_words: 100, extract_min: 10, extract_max: 50, extract_target_low: 20, extract_target_high: 40, extract_target_mid: 30 }},
              docs: [{{ n: 1, words: 100, units: [{{ id: 1, words: 10, text: "Câu 1." }}] }}],
              ai_extract: "", ai_abstract: "",
            }},
            versions: [],
          }}),
        }};
      }}
      throw new Error("Unexpected URL: " + u);
    }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderFileList }} = await import("{modules_dir}/sidebar.js");
    const {{ approveAndExport }} = await import("{modules_dir}/editor.js");

    store.SORT_ORDER = "desc";
    store.FILES = [
      {{ file: "S84002.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", n_errors: 0, n_warnings: 0 }},
      {{ file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", n_errors: 0, n_warnings: 0 }},
    ];
    store.CURRENT_STEM = "S84002";
    store.CURRENT_STATE = {{ stem: "S84002", status: "da_co_nhap", checks: {{ n_errors: 0 }} }};
    els.get("sel-style").value = "báo chí - công luận";
    els.get("txt-extract").value = "e";
    els.get("txt-abstract").value = "a";
    renderFileList();

    // Gọi đồng thời 2 lần để kiểm tra chống bấm đúp
    await Promise.all([approveAndExport(false), approveAndExport(false)]);

    assert.equal(requests.filter((u) => u.endsWith("/approve")).length, 1, "Chống bấm đúp chỉ được gửi 1 request /approve");
    assert.equal(requests.includes("/api/file/S84002"), false, "Không được gọi lại GET /api/file/S84002 sau khi duyệt");
    assert.equal(nextFileRequestedBeforeFilesListFinished, true, "Phải gọi GET /api/file/S84001 song song với GET /api/files");
    assert.equal(store.CURRENT_STEM, "S84001");
    const activeLi = els.get("file-list").children.find((c) => c.dataset.stem === "S84001");
    assert.ok(activeLi && activeLi.classList.contains("active"), "File kế tiếp S84001 phải được đánh dấu .active");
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


def test_bug_113_memory_distill_provider_aware_api_and_ui(tmp_path):
    """BUG-113:
    - Ở chế độ Proxy Web (`llm.provider: openai_compat`), `/api/memory` phải trả đầy đủ
      `llm_provider`, `distill_primary_model`, `distill_model_chain` (tôn trọng cả
      `fallback_models_by_step.distill_rules: []`) và `distill_reasoning_effort` khớp
      `OpenAICompatClient._reasoning_effort_for_step`.
    - Ở chế độ Google AI Studio (`gemini`), `/api/memory` giữ nguyên khóa cứng Flash-Lite
      (`gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`) theo bất biến `BUG-063`.
    - Giao diện (`modals/memory.js::buildDistillUiMeta`, `index.html`, `provider.js::syncProviderBarUI`)
      hiển thị đúng model Proxy (vd `gemini-deeper-analysis`, Thinking `medium`) thay vì nhãn
      tĩnh `(Flash-Lite)` / `0 RPD lên model chính (Hydrogen / 3.8 / 3.6)`.
    """
    import shutil
    import subprocess
    import textwrap
    import yaml

    from tomtat.llm import OpenAICompatClient
    from tomtat.web import create_app

    # 1. Thiết lập workspace tạm có config.yaml + config.local.yaml dùng Proxy Web + gemini-deeper-analysis
    base_cfg_txt = (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8")
    (tmp_path / "config.yaml").write_text(base_cfg_txt, encoding="utf-8")
    for sub in ("input", "output", "work"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    local_override = {
        "paths": {
            "input": str(tmp_path / "input"),
            "output": str(tmp_path / "output"),
            "work": str(tmp_path / "work"),
            "prompts": str(PROJECT_ROOT / "prompts"),
            "report": str(tmp_path / "output" / "baocao.xlsx"),
        },
        "llm": {"provider": "openai_compat"},
        "openai_compat": {
            "base_url": "http://127.0.0.1:4981/openai/v1",
            "model": "gemini-deeper-analysis",
            "fallback_models": ["gemini-everyday-help"],
            "model_by_step": {
                "judge": "gemini-auto",
                "distill_rules": "gemini-deeper-analysis",
            },
            "reasoning_effort": {
                "distill_rules": "low",
            },
            "reasoning_effort_by_model": {
                "gemini-deeper-analysis": {
                    "distill_rules": "medium",
                },
                "gemini-everyday-help": {
                    "distill_rules": "high",
                },
            },
        },
    }
    (tmp_path / "config.local.yaml").write_text(
        yaml.safe_dump(local_override, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    cfg = load_config(root=tmp_path, include_local=True)
    oc_client = OpenAICompatClient(cfg)
    assert oc_client.models_chain_for_step("distill_rules") == [
        "gemini-deeper-analysis",
        "gemini-everyday-help",
    ]
    assert oc_client._reasoning_effort_for_step("distill_rules", "gemini-deeper-analysis") == "medium"
    assert oc_client._reasoning_effort_for_step("distill_rules", "gemini-everyday-help") == "high"

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_mem = tc.get("/api/memory")
    assert r_mem.status_code == 200
    mem_json = r_mem.get_json()
    assert mem_json["llm_provider"] == "openai_compat"
    assert mem_json["distill_primary_model"] == "gemini-deeper-analysis"
    assert mem_json["distill_model_chain"] == ["gemini-deeper-analysis", "gemini-everyday-help"]
    assert mem_json["distill_reasoning_effort"] == "medium"

    r_home = tc.get("/")
    assert r_home.status_code == 200
    home_html = r_home.get_data(as_text=True)
    assert 'id="btn-memory-modal"' in home_html
    assert "đúc kết sổ tay quy tắc (Proxy Web)" in home_html
    assert "đúc kết sổ tay quy tắc (Flash-Lite" not in home_html

    # 2. Kiểm tra fallback_models_by_step.distill_rules = [] không bị ghi đè bởi fallback_models chung
    local_override["openai_compat"]["fallback_models_by_step"] = {"distill_rules": []}
    (tmp_path / "config.local.yaml").write_text(
        yaml.safe_dump(local_override, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    r_mem_no_fb = tc.get("/api/memory")
    assert r_mem_no_fb.status_code == 200
    no_fb_json = r_mem_no_fb.get_json()
    assert no_fb_json["distill_model_chain"] == ["gemini-deeper-analysis"]

    # 3. Chuyển về Google AI Studio (`gemini`) -> vẫn giữ khóa cứng Flash-Lite (BUG-063)
    local_override["llm"]["provider"] = "gemini"
    (tmp_path / "config.local.yaml").write_text(
        yaml.safe_dump(local_override, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    r_mem_gem = tc.get("/api/memory")
    assert r_mem_gem.status_code == 200
    gem_json = r_mem_gem.get_json()
    assert gem_json["llm_provider"] == "gemini"
    assert gem_json["distill_primary_model"] == "gemini-3.5-flash-lite"
    assert gem_json["distill_model_chain"] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert gem_json["distill_reasoning_effort"] == ""

    r_home_gem = tc.get("/")
    assert r_home_gem.status_code == 200
    assert "đúc kết sổ tay quy tắc (Flash-Lite, 0 RPD model chính)" in r_home_gem.get_data(as_text=True)

    # 4. Kiểm thử runtime Node ESM trên `buildDistillUiMeta` & `syncProviderBarUI`
    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = textwrap.dedent(f"""
    import assert from "node:assert/strict";

    const mkEl = () => ({{
      textContent: "",
      title: "",
      innerHTML: "",
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined) {{ if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }} else if (on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      dataset: {{}},
      addEventListener() {{}},
    }});
    const els = new Map([
      ["btn-provider-gemini", mkEl()],
      ["btn-provider-proxy", mkEl()],
      ["rpd-gemini-section", mkEl()],
      ["rpd-proxy-section", mkEl()],
      ["btn-memory-modal", mkEl()],
      ["proxy-status-pill", mkEl()],
      ["proxy-health-pill", mkEl()],
      ["proxy-live-accounts", mkEl()],
    ]);
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      querySelectorAll: () => [],
      createElement: () => mkEl(),
    }};
    globalThis.window = {{}};

    const {{ buildDistillUiMeta }} = await import("{modules_dir}/modals.js");
    const {{ syncProviderBarUI }} = await import("{modules_dir}/provider.js");

    const proxyUi = buildDistillUiMeta({{
      llm_provider: "openai_compat",
      distill_primary_model: "gemini-deeper-analysis",
      distill_model_chain: ["gemini-deeper-analysis", "gemini-everyday-help"],
      distill_reasoning_effort: "medium",
    }});
    assert.equal(proxyUi.isProxy, true);
    assert.equal(proxyUi.buttonLabel, "✨ Đúc kết quy tắc mới (gemini-deeper-analysis)");
    assert.ok(!proxyUi.buttonLabel.includes("Flash-Lite"));
    assert.ok(proxyUi.buttonTitle.includes("Proxy Web"));
    assert.ok(!proxyUi.buttonTitle.includes("Flash-Lite"));
    assert.ok(proxyUi.noteLeadHtml.includes("Proxy Web"));
    assert.ok(proxyUi.noteLeadHtml.includes("gemini-deeper-analysis → gemini-everyday-help"));
    assert.ok(proxyUi.noteLeadHtml.includes("Thinking: <strong>medium</strong>"));
    assert.ok(!proxyUi.noteLeadHtml.includes("0 RPD"));
    assert.ok(!proxyUi.noteLeadHtml.includes("Hydrogen"));
    assert.ok(!proxyUi.noteLeadHtml.includes("khóa cứng"));
    assert.ok(proxyUi.runningTitle.includes("gemini-deeper-analysis"));
    assert.ok(!proxyUi.runningTitle.includes("Flash-Lite"));
    assert.equal(proxyUi.doneFallbackModel, "gemini-deeper-analysis");

    const gemUi = buildDistillUiMeta({{
      llm_provider: "gemini",
      distill_primary_model: "gemini-3.5-flash-lite",
      distill_model_chain: ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
      distill_reasoning_effort: "",
    }});
    assert.equal(gemUi.isProxy, false);
    assert.equal(gemUi.buttonLabel, "✨ Đúc kết quy tắc mới (Flash-Lite)");
    assert.ok(gemUi.noteLeadHtml.includes("Model đúc kết khóa cứng"));
    assert.ok(gemUi.noteLeadHtml.includes("0 RPD"));
    assert.ok(gemUi.noteLeadHtml.includes("Hydrogen / 3.8 / 3.6"));
    assert.equal(gemUi.doneFallbackModel, "Flash-Lite");

    syncProviderBarUI("openai_compat", {{ primary_model: "gemini-deeper-analysis", base_url: "http://127.0.0.1:4981/openai/v1" }}, null);
    assert.ok(els.get("btn-memory-modal").title.includes("Proxy Web"));
    assert.ok(!els.get("btn-memory-modal").title.includes("Flash-Lite"));

    syncProviderBarUI("gemini", null, null);
    assert.ok(els.get("btn-memory-modal").title.includes("Flash-Lite"));
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}\n{proc.stdout}"
