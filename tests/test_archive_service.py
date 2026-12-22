"""Tests for Daily Batch Archive, Auto-Archive on Delete, Grading Excel Analysis & Restore."""
from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import zipfile

import openpyxl
import pytest

from tomtat import cli
from tomtat.config import load_config
from tomtat.llm import MockClient
from tomtat.memory import load_memory, record_approved_sample, sync_eval_failed_flags
from tomtat.services import ArchiveService, FileService
from tomtat.state import STATUS_DRAFT, STATUS_EXPORTED, STATUS_PENDING, FileWorkspace
from tomtat.updater import PROTECTED_ENTRIES, is_protected_update_path, run_update_detailed
from tomtat.web import create_app


def _make_isolated_cfg(tmp_path: Path):
    cfg = load_config()
    inp = tmp_path / "input"
    out = tmp_path / "output"
    wrk = tmp_path / "work"
    arch = tmp_path / "archive"
    inp.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    wrk.mkdir(parents=True, exist_ok=True)
    cfg["paths"] = {
        "input": str(inp),
        "output": str(out),
        "work": str(wrk),
        "archive": str(arch),
        "prompts": str(cfg.prompts_dir),
        "report": str(out / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    return cfg


def _seed_sample_docx(cfg, stem: str) -> Path:
    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    p = cfg.input_dir / f"{stem}.docx"
    p.write_bytes(sample_bytes)
    return p


def _process_and_optionally_approve(cfg, stem: str, *, approve: bool = True) -> dict:
    svc = FileService(cfg)
    client = MockClient(cfg)
    p = _seed_sample_docx(cfg, stem)
    res = svc.process(p, client, force=True)
    # Create dummy logs/ and drafts/ files to ensure archive skips them
    ws = FileWorkspace(cfg.work_dir, p)
    (ws.dir / "logs").mkdir(parents=True, exist_ok=True)
    (ws.dir / "logs" / "001_test.json").write_text('{"raw":"big"}', encoding="utf-8")
    (ws.dir / "drafts").mkdir(parents=True, exist_ok=True)
    (ws.dir / "drafts" / "v001.json").write_text('{"draft":1}', encoding="utf-8")
    if approve:
        st = res["state"]
        appr = svc.approve_and_export(
            stem=stem,
            style=st["label"]["value"],
            extract=st["extract"]["text"],
            abstract=st["abstract"]["text"],
            confirmed_warnings=True,
        )
        assert appr["ok"] is True
        return appr
    return res


def _build_grading_xlsx(path: Path, don_rows: list[tuple], loi_rows: list[str] | None = None) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ĐƠN"
    ws.append([
        "stem", "eval", "p", "compress", "rouge", "edit",
        "bartscore", "geval", "failed_metrics",
        "bartscore_hint", "geval_bartscore_hint", "edit_bartscore_hint",
    ])
    for r in don_rows:
        ws.append(list(r))
    if loi_rows:
        ws_loi = wb.create_sheet("LỖI")
        for msg in loi_rows:
            ws_loi.append([msg])
    wb.save(path)
    wb.close()
    return path


def test_archive_batch_scope_sanitization_merge_multiversion_and_clear(tmp_path: Path):
    cfg = _make_isolated_cfg(tmp_path)
    cfg["openai_compat"]["api_key"] = "TOP_SECRET_KEY_SHOULD_NEVER_LEAK"

    # 1 approved, 1 draft, 1 pending untouched, 1 discarded (huy_bai)
    _process_and_optionally_approve(cfg, "M10001", approve=True)
    _process_and_optionally_approve(cfg, "M10002", approve=False)
    _seed_sample_docx(cfg, "M10003")  # untouched pending
    _seed_sample_docx(cfg, "M10004")
    FileService(cfg).set_suspicious_decision("M10004", "invalid", note="Bài rác test")

    arch = ArchiveService(cfg)

    # Default mode="approved" archives ONLY M10001 -> 2026-12-08-1file_dot_16
    res1 = arch.archive_batch(batch_date="2026-12-08", tag="đợt 16", note="Ca sáng")
    assert res1["ok"] is True
    assert res1["batch_id"] == "2026-12-08-1file_dot_16"
    assert res1["archived_stems"] == ["M10001"]

    bdir1 = cfg.archive_dir / "2026-12-08-1file_dot_16"
    assert (bdir1 / "input" / "M10001.docx").is_file()
    assert (bdir1 / "output" / "M10001.docx").is_file()
    assert (bdir1 / "work" / "M10001" / "units.json").is_file()
    assert (bdir1 / "work" / "M10001" / "state.json").is_file()
    # Must NOT copy raw logs/ or drafts/
    assert not (bdir1 / "work" / "M10001" / "logs").exists()
    assert not (bdir1 / "work" / "M10001" / "drafts").exists()

    # Must NOT leak secrets in batch_meta.json
    meta_txt = (bdir1 / "batch_meta.json").read_text(encoding="utf-8")
    assert "TOP_SECRET_KEY_SHOULD_NEVER_LEAK" not in meta_txt

    # Same-day merge with include_drafts=True + clear_after=True -> auto-renames 1file -> 2file!
    res2 = arch.archive_batch(
        batch_date="2026-12-08",
        tag="đợt 16",
        include_drafts=True,
        clear_after=True,
    )
    assert res2["batch_id"] == "2026-12-08-2file_dot_16"
    assert sorted(res2["archived_stems"]) == ["M10001", "M10002"]
    assert res2["total_in_batch"] == 2
    assert sorted(res2["cleared_stems"]) == ["M10001", "M10002"]
    assert not bdir1.exists()
    assert (cfg.archive_dir / "2026-12-08-2file_dot_16" / "input" / "M10001.docx").is_file()
    assert (cfg.archive_dir / "2026-12-08-2file_dot_16" / "input" / "M10002.docx").is_file()
    # Archived files are cleared from workspace; pending (M10003) and huy_bai (M10004) remain untouched!
    assert not (cfg.input_dir / "M10001.docx").exists()
    assert not (cfg.output_dir / "M10001.docx").exists()
    assert not (cfg.work_dir / "M10001").exists()
    assert not (cfg.input_dir / "M10002.docx").exists()
    assert (cfg.input_dir / "M10003.docx").is_file()
    assert (cfg.input_dir / "M10004.docx").is_file()

    # Redoing M10001 on a later date (no tag) -> 2026-12-10-1file, preserving older version in index.json
    _process_and_optionally_approve(cfg, "M10001", approve=True)
    res3 = arch.archive_batch(batch_date="2026-12-10", note="Làm lại sau chấm điểm")
    assert res3["batch_id"] == "2026-12-10-1file"
    assert res3["archived_stems"] == ["M10001"]

    lk = arch.lookup_stem("M10001")
    assert lk["count"] == 1
    hist = lk["matches"][0]["history"]
    assert len(hist) == 2
    assert hist[0]["batch_id"] == "2026-12-10-1file"
    assert hist[1]["batch_id"] == "2026-12-08-2file_dot_16"


def test_delete_files_auto_archives_safety_net_and_skips_untouched(tmp_path: Path):
    cfg = _make_isolated_cfg(tmp_path)
    svc = FileService(cfg)

    # Deleting untouched pending + discarded files must NOT pollute archive/
    _seed_sample_docx(cfg, "M20001")
    _seed_sample_docx(cfg, "M20002")
    svc.set_suspicious_decision("M20002", "invalid", note="Rác")
    res_skip = svc.delete_files_with_archive(["M20001", "M20002"], batch_date="2026-12-08")
    assert res_skip["count"] == 2
    assert res_skip["archived_count"] == 0
    assert not (cfg.archive_dir / "2026-12-08").exists()

    # Deleting approved + draft files automatically archives them before unlink
    _process_and_optionally_approve(cfg, "M20003", approve=True)
    _process_and_optionally_approve(cfg, "M20004", approve=False)

    # Backward-compatible delete_files() returns list[str] AND auto-archives
    deleted_names = svc.delete_files(["M20003", "M20004"])
    assert sorted(deleted_names) == ["M20003.docx", "M20004.docx"]
    assert not (cfg.input_dir / "M20003.docx").exists()
    assert not (cfg.output_dir / "M20003.docx").exists()

    arch = ArchiveService(cfg)
    batches = arch.list_batches()
    assert batches["total_batches"] == 1
    assert batches["total_unique_stems"] == 2
    assert batches["batches"][0]["batch_id"].endswith("-2file")
    assert arch.lookup_stem("M20003")["count"] == 1
    assert arch.lookup_stem("M20004")["count"] == 1


def test_updater_and_gitignore_protect_archive_dir(tmp_path: Path, monkeypatch):
    # Invariant: PROTECTED_ENTRIES stays unchanged while archive/ is protected
    assert PROTECTED_ENTRIES == {"input", "output", "work", ".venv", ".env", "api_keys.txt"}
    assert is_protected_update_path("archive/index.json") is True
    assert is_protected_update_path("archive/2026-12-08/input/S10001.docx") is True

    gitignore_txt = (Path(__file__).resolve().parents[1] / ".gitignore").read_text(encoding="utf-8")
    assert "archive/" in gitignore_txt.splitlines()

    # Simulate ZIP update trying to overwrite/delete archive/ files
    (tmp_path / "archive" / "2026-12-08").mkdir(parents=True)
    user_meta = tmp_path / "archive" / "2026-12-08" / "batch_meta.json"
    user_meta.write_text('{"keep":"mine"}', encoding="utf-8")
    (tmp_path / "work").mkdir(parents=True)
    (tmp_path / "work" / ".updater_manifest.json").write_text(
        json.dumps({"commit": "1111111", "files": ["archive/2026-12-08/batch_meta.json", "README.md"]}),
        encoding="utf-8",
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.comment = b"2222222222222222222222222222222222222222"
        zf.writestr("TomTatBienSoan-main/README.md", "new readme")
        zf.writestr("TomTatBienSoan-main/archive/2026-12-08/batch_meta.json", '{"OVERWRITTEN":true}')
    zip_bytes = buf.getvalue()

    class FakeResp:
        def read(self):
            return zip_bytes
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp())
    monkeypatch.setattr("tomtat.updater.ensure_proxy_setup", lambda root: {"synced": False, "created_files": 0, "updated_files": 0})
    res = run_update_detailed(tmp_path)
    assert res["ok"] is True
    assert user_meta.read_text(encoding="utf-8") == '{"keep":"mine"}'


def test_analyze_grading_report_sync_memory_and_restore_modes(tmp_path: Path):
    cfg = _make_isolated_cfg(tmp_path)
    _process_and_optionally_approve(cfg, "M30001", approve=True)
    _process_and_optionally_approve(cfg, "M30002", approve=True)
    _process_and_optionally_approve(cfg, "M30003", approve=True)

    # approve_and_export automatically recorded all 3 into learned_memory.json
    mem_init = load_memory(cfg.work_dir)
    assert len(mem_init["approved_history"]) >= 3

    arch = ArchiveService(cfg)
    arch.archive_batch(batch_date="2026-12-08", clear_after=True)
    assert not (cfg.input_dir / "M30001.docx").exists()

    # Build official-format grading Excel with ĐƠN + LỖI sheets + another user's file S99999
    excel_p = tmp_path / "grading_dot16.xlsx"
    _build_grading_xlsx(
        excel_p,
        don_rows=[
            ("M30001", "Đạt", 1.0, 0.28, 0.72, 0.65, 0.61, 4.3, "[]", None, None, None),
            ("M30002", "Không đạt", 1.0, 0.42, 0.41, 0.70, 0.48, 3.4, "['rouge', 'geval', 'bartscore']", "low", "low", None),
            ("S99999", "Không đạt", 1.0, 0.35, 0.40, 0.60, 0.50, 3.0, "['rouge']", None, None, None),
        ],
        loi_rows=["M30003 Hàng cuối không được bỏ trống."],
    )

    rep = arch.analyze_grading_report(
        excel_p,
        report_name="dot16_test",
        save_report=True,
        sync_memory=True,
    )
    assert rep["ok"] is True
    ov = rep["overview"]
    # Auto-matched ONLY user's archived stems (M30001, M30002, M30003), ignoring stranger S99999
    assert ov["matched_total"] == 3
    assert ov["passed_count"] == 1
    assert ov["failed_count"] == 2
    assert ov["archived_failed_count"] == 2
    assert rep["by_metric"]["rouge"] == 1
    assert rep["by_metric"]["geval"] == 1
    assert rep["by_metric"]["loi_sheet"] == 1
    assert Path(rep["saved_report_md"]).is_file()
    assert Path(rep["saved_report_json"]).is_file()
    assert Path(rep["saved_report_md"]).parent == tmp_path / "report"

    # Memory sync marked M30002 & M30003 as eval_failed=True, kept M30001 False
    mem = load_memory(cfg.work_dir)
    by_hist = {h["stem"]: h for h in mem["approved_history"]}
    assert by_hist["M30001"].get("eval_failed") is not True
    assert by_hist["M30002"].get("eval_failed") is True
    assert by_hist["M30003"].get("eval_failed") is True

    # Clear flag when M30002 passes in a later round
    sync_res = sync_eval_failed_flags(cfg.work_dir, passed_stems=["M30002"])
    assert sync_res["cleared_passed"] == 1
    mem2 = load_memory(cfg.work_dir)
    by_hist2 = {h["stem"]: h for h in mem2["approved_history"]}
    assert not by_hist2["M30002"].get("eval_failed")

    # Restore M30002 in clean mode with eval note
    r_clean = arch.restore_files(
        ["M30002"],
        mode="clean",
        eval_notes={"M30002": "ROUGE-2=0.410; G-Eval=3.40"},
    )
    assert r_clean["restored_count"] == 1
    assert (cfg.input_dir / "M30002.docx").is_file()
    ws2 = FileWorkspace(cfg.work_dir, cfg.input_dir / "M30002.docx")
    assert not ws2.units_path.exists()
    st2 = ws2.load_state()
    assert st2["status"] == STATUS_PENDING
    assert any("[Chấm điểm đợt trước]" in f and "ROUGE-2=0.410" in f for f in st2.get("flags") or [])

    # Blocking overwrite when file already exists in input/
    r_block = arch.restore_files(["M30002"], mode="with_draft", overwrite=False)
    assert r_block["restored_count"] == 0
    assert r_block["skipped_existing"] == ["M30002"]

    # Overwrite=True in with_draft mode restores units + draft state with cleared judge/output_path
    r_draft = arch.restore_files(
        ["M30002"],
        mode="with_draft",
        overwrite=True,
        eval_notes={"M30002": "Sửa lại trích chọn"},
    )
    assert r_draft["restored_count"] == 1
    assert ws2.units_path.is_file()
    st2_d = ws2.load_state()
    assert st2_d["status"] == STATUS_DRAFT
    assert st2_d["output_path"] is None
    assert st2_d["judge"] is None
    assert any("[Chấm điểm đợt trước]" in f for f in st2_d.get("flags") or [])


def test_archive_web_api_and_cli_end_to_end(tmp_path: Path, monkeypatch):
    cfg = _make_isolated_cfg(tmp_path)
    _process_and_optionally_approve(cfg, "M40001", approve=True)
    _process_and_optionally_approve(cfg, "M40002", approve=True)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Save via API
    r_save = tc.post(
        "/api/archive/save",
        json={"date": "2026-12-08", "tag": "dot16", "note": "Web save", "clear_after": False},
    )
    assert r_save.status_code == 200
    d_save = r_save.get_json()
    assert d_save["ok"] is True
    assert d_save["archived_count"] == 2
    bid = d_save["batch_id"]
    assert bid == "2026-12-08-2file_dot16"

    # 2. List & detail & lookup
    r_list = tc.get("/api/archive/batches")
    assert r_list.status_code == 200 and r_list.get_json()["total_batches"] == 1
    r_det = tc.get(f"/api/archive/batches/{bid}")
    assert r_det.status_code == 200 and r_det.get_json()["file_count"] == 2
    r_lk = tc.get("/api/archive/lookup?q=M40001")
    assert r_lk.status_code == 200 and r_lk.get_json()["count"] == 1

    # 3. Delete via /api/delete-files skips already-archived unchanged files (BUG-152: no duplicate batch!)
    r_del = tc.post("/api/delete-files", json={"mode": "all"})
    assert r_del.status_code == 200
    d_del = r_del.get_json()
    assert d_del["count"] == 2
    assert d_del["archived_count"] == 0
    assert d_del["already_archived_count"] == 2
    assert d_del["already_archived_batches"] == [bid]
    assert tc.get("/api/archive/batches").get_json()["total_batches"] == 1

    # 4. Multipart upload Excel to /api/archive/analyze
    excel_p = tmp_path / "web_eval.xlsx"
    _build_grading_xlsx(
        excel_p,
        don_rows=[
            ("M40001", "Đạt", 1.0, 0.25, 0.78, 0.60, 0.65, 4.5, "[]", None, None, None),
            ("M40002", "Không đạt", 1.0, 0.44, 0.42, 0.60, 0.55, 3.8, "['rouge']", None, None, None),
        ],
    )
    r_an = tc.post(
        "/api/archive/analyze",
        data={
            "excel": (io.BytesIO(excel_p.read_bytes()), "web_eval.xlsx"),
            "failed_file": (io.BytesIO(b"M40002\n"), "failed_files.txt"),
            "sync_memory": "true",
        },
        content_type="multipart/form-data",
    )
    assert r_an.status_code == 200
    d_an = r_an.get_json()
    assert d_an["overview"]["failed_count"] == 1
    assert d_an["failed_stems"] == ["M40002"]

    # 5. Restore via API
    r_rest = tc.post(
        "/api/archive/restore",
        json={"stems": ["M40002"], "mode": "clean", "eval_notes": {"M40002": "ROUGE thấp"}},
    )
    assert r_rest.status_code == 200
    assert r_rest.get_json()["restored_count"] == 1
    assert (cfg.input_dir / "M40002.docx").is_file()

    # 6. CLI archive commands
    monkeypatch.setattr("tomtat.config.load_config", lambda path=None: cfg)
    assert cli.main(["archive", "list"]) == 0
    assert cli.main(["archive", "lookup", "M40001"]) == 0
    assert cli.main(["archive", "analyze", str(excel_p), "--no-save"]) == 0
    assert cli.main(["archive", "restore", "M40001", "--mode", "with_draft"]) == 0
    assert (cfg.input_dir / "M40001.docx").is_file()

    # 7. Delete batch via API
    r_del_b = tc.delete(f"/api/archive/batches/{bid}")
    assert r_del_b.status_code == 200 and r_del_b.get_json()["ok"] is True


def test_bug_152_delete_skips_already_archived_unchanged_and_backs_up_only_edited(tmp_path: Path):
    """BUG-152: Đã lưu kho batch (kể cả có tag như dot18) rồi bấm Xóa hết KHÔNG được tạo thêm batch trùng;
    chỉ tự sao lưu các bài chưa lưu hoặc đã sửa nội dung sau lần lưu kho gần nhất."""
    cfg = _make_isolated_cfg(tmp_path)
    svc = FileService(cfg)
    arch = ArchiveService(cfg)

    _process_and_optionally_approve(cfg, "M50001", approve=True)
    _process_and_optionally_approve(cfg, "M50002", approve=True)

    # 1. Người dùng tự lưu kho với nhãn dot18 (không bật clear_after)
    save_res = arch.archive_batch(batch_date="2026-12-08", tag="dot18", clear_after=False)
    assert save_res["batch_id"] == "2026-12-08-2file_dot18"
    assert save_res["archived_count"] == 2

    # Giả lập batch cũ trên đĩa chưa có content_sha256 (tương thích ngược)
    bdir = cfg.archive_dir / "2026-12-08-2file_dot18"
    meta = json.loads((bdir / "batch_meta.json").read_text(encoding="utf-8"))
    for finfo in meta["files"].values():
        finfo.pop("content_sha256", None)
    (bdir / "batch_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    idx_p = cfg.archive_dir / "index.json"
    if idx_p.exists():
        idx_p.unlink()

    # 2. Bấm Xóa hết ngay sau đó -> KHÔNG tạo batch trùng thứ 2!
    del_res = svc.delete_files_with_archive([], mode="all", batch_date="2026-12-08")
    assert del_res["count"] == 2
    assert del_res["archived_count"] == 0
    assert del_res["already_archived_count"] == 2
    assert del_res["already_archived_batches"] == ["2026-12-08-2file_dot18"]
    assert arch.list_batches()["total_batches"] == 1
    assert not (cfg.archive_dir / "2026-12-08-2file").exists()

    # 3. Khôi phục kèm nháp, sửa nội dung M50002 nhưng giữ nguyên M50001 -> Xóa hết chỉ sao lưu đúng 1 bài đã sửa!
    arch.restore_files(["M50001", "M50002"], mode="with_draft", overwrite=True)
    # Khôi phục M50001 y nguyên trạng thái đã xuất giống bản trong kho
    shutil.copy2(bdir / "output" / "M50001.docx", cfg.output_dir / "M50001.docx")
    shutil.copy2(bdir / "work" / "M50001" / "state.json", cfg.work_dir / "M50001" / "state.json")
    # Sửa bản biên soạn M50002
    ws2 = FileWorkspace(cfg.work_dir, cfg.input_dir / "M50002.docx")
    st2 = ws2.load_state()
    svc.save_draft(
        stem="M50002",
        style=st2["label"]["value"],
        extract=st2["extract"]["text"],
        abstract=st2["abstract"]["text"] + " Đã chỉnh sửa bổ sung.",
    )

    del_res2 = svc.delete_files_with_archive([], mode="all", batch_date="2026-12-08")
    assert del_res2["count"] == 2
    assert del_res2["already_archived_count"] == 1
    assert del_res2["archived_count"] == 1
    assert del_res2["archived_stems"] == ["M50002"]
    assert del_res2["archive_batch_id"] == "2026-12-08-1file"
    assert arch.list_batches()["total_batches"] == 2


def test_archive_custom_name_and_rename_batch_api_cli(tmp_path: Path, monkeypatch):
    """Hỗ trợ chọn ngày/sửa tên thư mục trước khi lưu và đổi tên batch đã lưu (vd 11/12 -> 10/12)."""
    cfg = _make_isolated_cfg(tmp_path)
    arch = ArchiveService(cfg)

    _process_and_optionally_approve(cfg, "M60001", approve=True)
    _process_and_optionally_approve(cfg, "M60002", approve=True)

    # 1. Lưu lúc 1h sáng ngày 11/12 nhưng đặt thẳng tên tùy chỉnh cho ngày 10/12
    app = create_app(cfg, mock=True)
    tc = app.test_client()
    r_save = tc.post(
        "/api/archive/save",
        json={
            "date": "2026-12-11",
            "custom_name": "2026-12-10-2file_dot19",
            "note": "Làm xong lúc 1h sáng 11/12",
            "clear_after": False,
        },
    )
    assert r_save.status_code == 200
    d_save = r_save.get_json()
    assert d_save["batch_id"] == "2026-12-10-2file_dot19"
    assert d_save["batch"]["date"] == "2026-12-10"
    assert d_save["batch"]["tag"] == "dot19"

    # 2. Lưu thêm 1 batch mặc định ngày 11/12 rồi đổi tên qua API sang ngày 10/12 (khác nhãn)
    r_save2 = tc.post(
        "/api/archive/save",
        json={"date": "2026-12-11", "tag": "dot20", "clear_after": False},
    )
    assert r_save2.status_code == 200
    old_bid = r_save2.get_json()["batch_id"]
    assert old_bid == "2026-12-11-2file_dot20"

    # Chặn trùng tên với batch đã có & chặn path traversal
    r_dup = tc.post(
        f"/api/archive/batches/{old_bid}/rename",
        json={"new_batch_id": "2026-12-10-2file_dot19"},
    )
    assert r_dup.status_code == 400
    r_bad = tc.post(
        f"/api/archive/batches/{old_bid}/rename",
        json={"new_batch_id": "../evil"},
    )
    assert r_bad.status_code == 400

    # Đổi tên hợp lệ 2026-12-11-2file_dot20 -> 2026-12-10-2file_dot20 kèm cập nhật ghi chú
    r_ren = tc.post(
        f"/api/archive/batches/{old_bid}/rename",
        json={"new_batch_id": "2026-12-10-2file_dot20", "note": "Đã chỉnh về ngày 10/12"},
    )
    assert r_ren.status_code == 200
    d_ren = r_ren.get_json()
    assert d_ren["ok"] is True
    assert d_ren["old_batch_id"] == "2026-12-11-2file_dot20"
    assert d_ren["batch_id"] == "2026-12-10-2file_dot20"
    assert d_ren["date"] == "2026-12-10"
    assert d_ren["note"] == "Đã chỉnh về ngày 10/12"
    assert not (cfg.archive_dir / "2026-12-11-2file_dot20").exists()
    assert (cfg.archive_dir / "2026-12-10-2file_dot20" / "input" / "M60001.docx").is_file()

    # Index & lookup phải phản ánh ngay mã batch mới
    lk = arch.lookup_stem("M60001")
    hist_bids = {h["batch_id"] for h in lk["matches"][0]["history"]}
    assert "2026-12-10-2file_dot20" in hist_bids
    assert "2026-12-11-2file_dot20" not in hist_bids

    # 3. CLI rename + case-only rename an toàn trên Windows
    monkeypatch.setattr("tomtat.config.load_config", lambda path=None: cfg)
    assert cli.main(["archive", "rename", "2026-12-10-2file_dot20", "2026-12-10-2file_Dot20"]) == 0
    assert (cfg.archive_dir / "2026-12-10-2file_Dot20").is_dir()
    assert arch.get_batch_detail("2026-12-10-2file_Dot20")["file_count"] == 2

