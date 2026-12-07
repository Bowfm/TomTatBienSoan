"""Kiểm thử hồi quy Hệ thống tự cập nhật Git/ZIP, Đồng bộ khuôn mẫu Proxy, Script .bat và Push Helper."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import re
import time
import zipfile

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




def test_bug_004_config_models_valid_and_consistent():
    """BUG-004: config.yaml không được chứa model khai tử (2.5/3.7/3.5-pro) và phải đủ hạn mức cho cả chain."""
    cfg = load_config()
    cfg.validate(raise_on_error=True)

    g = cfg["gemini"]
    chain = [g["model"]] + list(g.get("fallback_models") or [])
    assert len(chain) >= 2

    banned = ("gemini-2.5", "gemini-3.7", "gemini-3.5-pro")
    for model_name in chain:
        assert not any(model_name.startswith(b) for b in banned), f"Invalid/deprecated model: {model_name}"
        assert model_name in (g.get("rpd_limits") or {}), f"Missing rpd_limits for {model_name}"
        assert model_name in (g.get("rpm_limits") or {}), f"Missing rpm_limits for {model_name}"
        assert model_name in (g.get("min_interval_s") or {}), f"Missing min_interval_s for {model_name}"


def test_bug_005_updater_zip_protects_user_entries(tmp_path, monkeypatch):
    """BUG-005: Cập nhật qua ZIP (máy không có Git) phải giữ nguyên 100% PROTECTED_ENTRIES của người dùng."""
    # Tạo dữ liệu người dùng cần được bảo vệ
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "user_doc.docx").write_bytes(b"user-input")
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "done.docx").write_bytes(b"user-output")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "state.json").write_text('{"keep": true}', encoding="utf-8")
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    (tmp_path / ".venv" / "Scripts" / "python.exe").write_bytes(b"venv")
    (tmp_path / ".env").write_text("SECRET=user", encoding="utf-8")
    (tmp_path / "api_keys.txt").write_text("user_real_key\n", encoding="utf-8")
    (tmp_path / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")

    # Tạo archive ZIP giả lập bản mới từ GitHub có chứa cả file trùng tên trong PROTECTED_ENTRIES
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.comment = b"abcdef1234567890"
        zf.writestr("TomTatBienSoan-main/README.md", "updated readme")
        zf.writestr("TomTatBienSoan-main/input/user_doc.docx", "OVERWRITTEN")
        zf.writestr("TomTatBienSoan-main/output/done.docx", "OVERWRITTEN")
        zf.writestr("TomTatBienSoan-main/work/state.json", "OVERWRITTEN")
        zf.writestr("TomTatBienSoan-main/.venv/Scripts/python.exe", "OVERWRITTEN")
        zf.writestr("TomTatBienSoan-main/.env", "OVERWRITTEN")
        zf.writestr("TomTatBienSoan-main/api_keys.txt", "OVERWRITTEN")
    zip_data = buf.getvalue()

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(zip_data))

    ok, _msg = run_update(tmp_path)
    assert ok is True
    assert PROTECTED_ENTRIES == {"input", "output", "work", ".venv", ".env", "api_keys.txt"}
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "updated readme"
    assert (tmp_path / "input" / "user_doc.docx").read_bytes() == b"user-input"
    assert (tmp_path / "output" / "done.docx").read_bytes() == b"user-output"
    assert (tmp_path / "work" / "state.json").read_text(encoding="utf-8") == '{"keep": true}'
    assert (tmp_path / ".venv" / "Scripts" / "python.exe").read_bytes() == b"venv"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "SECRET=user"
    assert (tmp_path / "api_keys.txt").read_text(encoding="utf-8") == "user_real_key\n"


def test_bug_007_setup_bat_avoids_nested_paren_blocks_and_checks_paths():
    """BUG-007: setup.bat không được dùng khối `if (...)` bọc logic dò Python đa đường dẫn gây văng cmd.exe."""
    setup_text = (PROJECT_ROOT / "setup.bat").read_text(encoding="utf-8")

    # Vẫn giữ bước chống chạy trực tiếp bên trong ZIP chưa giải nén
    assert 'if exist "%~dp0requirements.txt" goto :has_requirements' in setup_text
    # Logic dò Python dùng goto nhãn tuyến tính thay vì lồng khối dấu ngoặc
    assert ":check_python_cmd" in setup_text
    assert ":check_default_paths" in setup_text
    assert not re.search(r"where\s+py\s+.*\n\s*if\s+not\s+errorlevel\s+1\s*\(", setup_text, re.IGNORECASE)


def test_bug_008_khoi_dong_bat_non_blocking_startup():
    """BUG-008: khoi_dong.bat không được chạy run_update() đồng bộ chặn lúc khởi động Web UI."""
    kd_text = (PROJECT_ROOT / "khoi_dong.bat").read_text(encoding="utf-8")
    assert "run_update(" not in kd_text
    assert "check_update(" in kd_text
    assert "tomtat.bat" in kd_text


def test_bug_009_updater_does_not_report_update_when_local_ahead(tmp_path, monkeypatch):
    """BUG-009: Khi commit local mới hơn GitHub (remote là tổ tiên của HEAD), check_update phải báo up_to_date."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("tomtat.updater.get_current_commit", lambda root=None: "2222222bbbbbbb")
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda root=None: "1111111aaaaaaa")
    monkeypatch.setattr(
        "tomtat.updater._is_git_ancestor",
        lambda root, ancestor, descendant: ancestor == "1111111aaaaaaa" and descendant == "2222222bbbbbbb",
    )

    res = check_update(tmp_path)
    assert res["has_update"] is False
    assert res["status"] == "up_to_date"
    assert "mới hơn GitHub" in res["message"]


def test_bug_023_every_commit_detected_across_smart_http_bom_and_git(tmp_path, monkeypatch):
    """BUG-023: Mọi commit push lên GitHub phải được phát hiện ở thiết bị khác (cả Smart HTTP,
    REST API, version.json có UTF-8 BOM, và repo .git không bị làm bẩn version.json)."""
    import json
    import subprocess
    from tomtat.updater import _read_version_commit, get_remote_commit

    # 1. version.json có UTF-8 BOM (do PowerShell 5.1 tạo) vẫn phải đọc đúng commit
    (tmp_path / "version.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"commit": "1111111aaaaaaa"}).encode("utf-8")
    )
    assert _read_version_commit(tmp_path) == "1111111aaaaaaa"

    # 2. Git Smart HTTP (/info/refs?service=git-upload-pack) phân tích đúng SHA mới nhất không cần .git
    (tmp_path / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")

    def _pkt(payload: bytes) -> bytes:
        return f"{len(payload) + 4:04x}".encode("ascii") + payload

    pkt_body = (
        _pkt(b"# service=git-upload-pack\n")
        + b"0000"
        + _pkt(b"2222222222222222222222222222222222222222 HEAD\x00symref=HEAD:refs/heads/main\n")
        + _pkt(b"2222222222222222222222222222222222222222 refs/heads/main\n")
        + b"0000"
    )

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=5, context=None: FakeResp(pkt_body))
    rem_sha = get_remote_commit(tmp_path)
    assert rem_sha == "2222222222222222222222222222222222222222"

    res = check_update(tmp_path)
    assert res["has_update"] is True
    assert res["status"] == "update_available"
    assert res["current_commit"] == "1111111"
    assert res["latest_commit"] == "2222222"

    # 3. Khi phản hồi HTTP là HTML lỗi proxy (không phải SHA hợp lệ) -> không nhận nhầm làm commit SHA
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=5, context=None: FakeResp(b"<html>Blocked</html>"))
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert get_remote_commit(tmp_path) == ""

    # 4. Repo .git: run_update thành công qua git pull không được ghi đè bẩn version.json
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    orig_v = b'{\n  "commit": "1111111aaaaaaa"\n}'
    (tmp_path / "version.json").write_bytes(orig_v)
    monkeypatch.setattr("tomtat.updater.get_current_commit", lambda root=None: "1111111aaaaaaa")
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda root=None: "2222222bbbbbbb")
    monkeypatch.setattr("shutil.which", lambda name: "git.exe" if name == "git" else None)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["git", "merge-base"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "pull"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Updating 1111111..2222222", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    ok, msg = run_update(tmp_path)
    assert ok is True
    assert "[Git]" in msg
    assert any(c[:2] == ["git", "pull"] for c in calls)
    assert (tmp_path / "version.json").read_bytes() == orig_v


def test_bug_023_startup_only_update_notification_ignores_mid_session_commits(tmp_path, monkeypatch):
    """BUG-023: Thông báo cập nhật chỉ kiểm tra theo phiên khởi động; nếu có commit mới trong
    khi người dùng đang dùng thì không báo giữa phiên, chỉ báo ở phiên khởi động tiếp theo."""
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    state_commits = {"cur": "aaaa1110000000", "rem": "aaaa1110000000"}
    monkeypatch.setattr("tomtat.updater.get_current_commit", lambda root=None: state_commits["cur"])
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda root=None: state_commits["rem"])

    # Phiên 1: Khởi động khi local == GitHub -> không có thông báo cập nhật
    app1 = create_app(cfg, mock=True)
    tc1 = app1.test_client()
    r1 = tc1.get("/api/check-update").get_json()
    assert r1["has_update"] is False
    assert r1["status"] == "up_to_date"

    # Đang sử dụng phiên 1 thì có commit mới push lên GitHub -> làm mới trang vẫn KHÔNG báo
    state_commits["rem"] = "bbbb2220000000"
    r1_reload = tc1.get("/api/check-update").get_json()
    assert r1_reload["has_update"] is False
    assert r1_reload["status"] == "up_to_date"

    # Kiểm tra live thủ công (?live=1) thấy commit mới nhưng vẫn không làm lộ thông báo tự động giữa phiên
    r1_live = tc1.get("/api/check-update?live=1").get_json()
    assert r1_live["has_update"] is True
    assert r1_live["latest_commit"] == "bbbb222"
    r1_after_live = tc1.get("/api/check-update").get_json()
    assert r1_after_live["has_update"] is False

    # Phiên 2 (khởi động lại công cụ): phát hiện ngay commit mới từ GitHub
    app2 = create_app(cfg, mock=True)
    tc2 = app2.test_client()
    r2 = tc2.get("/api/check-update").get_json()
    assert r2["has_update"] is True
    assert r2["status"] == "update_available"
    assert r2["current_commit"] == "aaaa111"
    assert r2["latest_commit"] == "bbbb222"

    # Sau khi bấm cập nhật thành công -> trạng thái phiên chuyển sang up_to_date, reload không hiện lại banner
    def fake_run_update(_root=None):
        state_commits["cur"] = "bbbb2220000000"
        return True, "[GitHub Archive] Đã cập nhật thành công 3 files (phiên bản bbbb222) từ kho GitHub!"

    monkeypatch.setattr("tomtat.updater.run_update", fake_run_update)
    r_upd = tc2.post("/api/self-update", json={})
    assert r_upd.status_code == 200
    upd_data = r_upd.get_json()
    assert upd_data["ok"] is True
    assert upd_data["current_commit"] == "bbbb222"

    r2_after_upd = tc2.get("/api/check-update").get_json()
    assert r2_after_upd["has_update"] is False
    assert r2_after_upd["status"] == "up_to_date"
    assert r2_after_upd["current_commit"] == "bbbb222"


def test_bug_023_frontend_and_packaging_update_contract():
    """BUG-023: Frontend không polling cập nhật giữa phiên; kiểm tra thủ công dùng ?live=1;
    dong_goi_chia_se.bat ghi version.json vào $stage không BOM và cli cmd_review tiền kiểm tra lúc khởi động."""
    modals_js = read_frontend_source("modals")
    assert 'api("/api/check-update")' in modals_js
    assert 'api("/api/check-update?live=1")' in modals_js
    assert 'info.status === "offline"' in modals_js
    init_block = modals_js[modals_js.index("initUpdateChecker"):modals_js.index("openVersionsModal")]
    assert "setInterval" not in init_block

    pack_bat = (PROJECT_ROOT / "dong_goi_chia_se.bat").read_text(encoding="utf-8")
    assert "Join-Path $stage 'version.json'" in pack_bat
    assert "UTF8Encoding($false)" in pack_bat

    cli_py = (PROJECT_ROOT / "src" / "tomtat" / "cli.py").read_text(encoding="utf-8")
    assert "get_startup_update_info" in cli_py


def test_bug_024_zip_update_cleans_obsolete_files_and_protects_local_config(tmp_path, monkeypatch):
    """BUG-024: Cập nhật ZIP qua run_update_detailed phải:
    1) Xóa các file mã nguồn/prompt cũ không còn trong ZIP mới (theo .updater_manifest.json).
    2) Theo dõi chính xác changed_python (True khi .py đổi/xóa, False khi chỉ sửa prompt).
    3) Bảo vệ tuyệt đối PROTECTED_ENTRIES và config.local.yaml."""
    from tomtat.updater import run_update_detailed

    (tmp_path / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "user_state.json").write_text('{"keep": 1}', encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text("workers: 1\nreview:\n  port: 8766\n", encoding="utf-8")

    def _make_zip(comment: bytes, files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.comment = comment
            for rel, content in files.items():
                zf.writestr(f"TomTatBienSoan-main/{rel}", content)
        return buf.getvalue()

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # Lần 1: Cài bản v1 gồm old_mod.py + keep_mod.py + prompts/old.md + config.local.yaml giả trong ZIP
    z1 = _make_zip(
        b"1111111111111111111111111111111111111111",
        {
            "src/tomtat/old_mod.py": "x = 1\n",
            "src/tomtat/keep_mod.py": "y = 1\n",
            "prompts/old.md": "old prompt\n",
            "prompts/keep.md": "keep v1\n",
            "config.local.yaml": "workers: 99\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z1))
    d1 = run_update_detailed(tmp_path)
    assert d1["ok"] is True
    assert d1["changed_python"] is True
    assert (tmp_path / "src" / "tomtat" / "old_mod.py").exists()
    assert (tmp_path / "prompts" / "old.md").exists()
    # config.local.yaml của máy người dùng không bị ghi đè
    assert "port: 8766" in (tmp_path / "config.local.yaml").read_text(encoding="utf-8")

    # Lần 2: Bản v2 bỏ old_mod.py và prompts/old.md, chỉ cập nhật prompts/keep.md + xóa old_mod.py
    z2 = _make_zip(
        b"2222222222222222222222222222222222222222",
        {
            "src/tomtat/keep_mod.py": "y = 1\n",
            "prompts/keep.md": "keep v2\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z2))
    d2 = run_update_detailed(tmp_path)
    assert d2["ok"] is True
    assert not (tmp_path / "src" / "tomtat" / "old_mod.py").exists()
    assert not (tmp_path / "prompts" / "old.md").exists()
    assert "src/tomtat/old_mod.py" in d2["removed_files"]
    assert "prompts/old.md" in d2["removed_files"]
    assert d2["changed_python"] is True  # vì old_mod.py bị xóa

    # Lần 3: Bản v3 chỉ sửa prompt (không đụng .py) -> changed_python phải là False
    z3 = _make_zip(
        b"3333333333333333333333333333333333333333",
        {
            "src/tomtat/keep_mod.py": "y = 1\n",
            "prompts/keep.md": "keep v3\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z3))
    d3 = run_update_detailed(tmp_path)
    assert d3["ok"] is True
    assert d3["updated"] is True
    assert d3["changed_python"] is False
    assert (tmp_path / "work" / "user_state.json").read_text(encoding="utf-8") == '{"keep": 1}'
    assert "port: 8766" in (tmp_path / "config.local.yaml").read_text(encoding="utf-8")


def test_bug_024_config_local_yaml_deep_merge_and_reload(tmp_path):
    """BUG-024: config.local.yaml phải ghi đè từng khóa lồng nhau (deep merge) lên config.yaml
    mà không làm mất các khóa khác trong cùng mục, và reload() phải nạp lại được."""
    import shutil
    shutil.copy2(PROJECT_ROOT / "config.yaml", tmp_path / "config.yaml")
    (tmp_path / "config.local.yaml").write_text(
        "workers: 1\nreview:\n  port: 8766\n",
        encoding="utf-8-sig",
    )

    cfg = load_config(root=tmp_path)
    assert cfg["workers"] == 1
    assert cfg["review"]["port"] == 8766
    assert cfg["review"]["host"] == "127.0.0.1"
    assert cfg["gemini"]["model"]

    (tmp_path / "config.local.yaml").write_text(
        "workers: 2\nreview:\n  port: 8799\n",
        encoding="utf-8",
    )
    cfg.reload()
    assert cfg["workers"] == 2
    assert cfg["review"]["port"] == 8799


def test_bug_024_update_summary_and_startup_cache_handoff(tmp_path, monkeypatch):
    """BUG-024: check_update(cache_for_startup=True, include_details=True) lấy nội dung commit mới
    và truyền cache cho server khi khởi động để không gọi mạng GitHub 2 lần liên tiếp."""
    import json
    from tomtat.web import create_app
    from tomtat.web.app import get_startup_update_info

    (tmp_path / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")
    cur_sha = "1111111111111111111111111111111111111111"
    rem_sha = "2222222222222222222222222222222222222222"
    monkeypatch.setattr("tomtat.updater.get_current_commit", lambda root=None: cur_sha)
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda root=None: rem_sha)

    cmp_payload = json.dumps({
        "ahead_by": 2,
        "commits": [
            {"commit": {"message": "Commit 1"}},
            {"commit": {"message": "Toi uu co che cap nhat\nChi tiet dong 2"}},
        ],
    }).encode("utf-8")

    class FakeResp:
        def read(self):
            return cmp_payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=3, context=None: FakeResp())
    info = check_update(tmp_path, cache_for_startup=True, include_details=True)
    assert info["has_update"] is True
    assert info["ahead_by"] == 2
    assert info["latest_message"] == "Toi uu co che cap nhat"
    cache_file = tmp_path / "work" / ".startup_update_cache.json"
    assert cache_file.exists()

    # Server khởi động ngay sau đó phải tiêu thụ cache (không gọi lại check_update)
    cfg = load_config()
    cfg.root = tmp_path
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    monkeypatch.setattr(
        "tomtat.updater.check_update",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Không được gọi lại check_update khi đã có startup cache!")),
    )
    app = create_app(cfg, mock=True)
    got = get_startup_update_info(app)
    assert got["has_update"] is True
    assert got["latest_message"] == "Toi uu co che cap nhat"
    assert not cache_file.exists()


def test_bug_024_self_update_ai_lock_restart_flags_and_scripts(tmp_path, monkeypatch):
    """BUG-024: POST /api/self-update phải chặn 409 khi có AI đang chạy, trả restart_required /
    restarting đúng khi file Python thay đổi, và các file .bat/.gitignore/.js giữ đúng hợp đồng."""
    import threading
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Đang chạy AI -> chặn cập nhật 409
    app.config["TOMTAT_BATCH_MGR"].running_stems.add("M54629")
    r_busy = tc.post("/api/self-update", json={})
    assert r_busy.status_code == 409
    assert r_busy.get_json()["ok"] is False
    app.config["TOMTAT_BATCH_MGR"].running_stems.clear()

    # 2. Khi testing=True và có thay đổi Python -> trả restart_required=True, không thoát tiến trình
    monkeypatch.setattr(
        "tomtat.updater.run_update_detailed",
        lambda _root=None: {
            "ok": True,
            "message": "[Git] Đã cập nhật thành công",
            "method": "git",
            "updated": True,
            "changed_python": True,
            "current_commit": "abcdef1234567",
            "removed_files": [],
        },
    )
    app.testing = True
    r_req = tc.post("/api/self-update", json={}).get_json()
    assert r_req["ok"] is True
    assert r_req["changed_python"] is True
    assert r_req["restarting"] is False
    assert r_req["restart_required"] is True

    # 3. Khi chạy qua khoi_dong.bat (TOMTAT_RESTART_ON_EXIT=1) và không ở chế độ testing -> hẹn thoát mã 42
    scheduled: list[tuple] = []

    class FakeTimer:
        def __init__(self, interval, fn, args=()):
            self.interval = interval
            self.fn = fn
            self.args = args
            self.daemon = False

        def start(self):
            scheduled.append((self.interval, self.fn, self.args))

    monkeypatch.setenv("TOMTAT_RESTART_ON_EXIT", "1")
    monkeypatch.setattr(threading, "Timer", FakeTimer)
    app.testing = False
    r_auto = tc.post("/api/self-update", json={}).get_json()
    assert r_auto["ok"] is True
    assert r_auto["restarting"] is True
    assert r_auto["restart_required"] is False
    assert scheduled and scheduled[0][2] == (42,)

    # 4. Kiểm tra hợp đồng tĩnh các file script và frontend
    kd_bat = (PROJECT_ROOT / "khoi_dong.bat").read_text(encoding="utf-8")
    assert "TOMTAT_RESTART_ON_EXIT=1" in kd_bat
    assert "errorlevel 42" in kd_bat
    assert "--no-browser" in kd_bat
    assert "cache_for_startup=True" in kd_bat

    push_bat = (PROJECT_ROOT / "day_cap_nhat.bat").read_text(encoding="utf-8")
    assert "verify_guard.py" in push_bat
    assert "pytest.exe" in push_bat
    assert "pyproject.toml" in push_bat

    pack_bat = (PROJECT_ROOT / "dong_goi_chia_se.bat").read_text(encoding="utf-8")
    assert ".updater_manifest.json" in pack_bat
    assert "pyproject.toml" in pack_bat

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config.local.yaml" in gitignore

    modals_js = read_frontend_source("modals")
    assert "res.restarting" in modals_js
    assert "res.restart_required" in modals_js
    assert "info.latest_message" in modals_js


def test_bug_033_push_helper_staged_safety_and_commit_message(tmp_path):
    """BUG-033: push_helper.py phải chặn mọi file bí mật/dữ liệu cá nhân đang stage
    và tự động tạo commit message ASCII rõ ràng từ thay đổi thực tế."""
    import importlib.util
    import json
    import subprocess

    helper_path = PROJECT_ROOT / ".agents" / "push_helper.py"
    spec = importlib.util.spec_from_file_location("push_helper", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    # 1. Kiểm tra bộ lọc đường dẫn nhạy cảm
    for forbidden in (
        "api_keys.txt",
        ".env",
        "config.local.yaml",
        "work/quota_exhausted.json",
        "work/S89769/state.json",
        "input/S89769.docx",
        "output/S89769.docx",
        "TomTatBienSoan_ChiaSe.zip",
        "docs/~$HUONG_DAN.docx",
    ):
        assert helper.is_forbidden_staged_path(forbidden) is not None, f"Phải chặn {forbidden}"

    for allowed in (
        "src/tomtat/pipeline.py",
        "config.yaml",
        "day_cap_nhat.bat",
        ".agents/push_helper.py",
        "work/learned_memory.json",
        "work/.gitkeep",
        "input/.gitkeep",
        "samples/M54629.docx",
        "docs/KNOWN_BUGS.md",
    ):
        assert helper.is_forbidden_staged_path(allowed) is None, f"Không được chặn nhầm {allowed}"

    # 2. Kiểm tra sinh commit message trên repo git thật trong tmp_path
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)

    (repo / "docs").mkdir()
    (repo / "work").mkdir()
    (repo / "docs" / "KNOWN_BUGS.md").write_text("### BUG-001: Cu\n", encoding="utf-8")
    (repo / "work" / "learned_memory.json").write_text(json.dumps({"total_approved_learned": 97}), encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Trường hợp A: chỉ cập nhật learned_memory.json
    (repo / "work" / "learned_memory.json").write_text(json.dumps({"total_approved_learned": 98}), encoding="utf-8")
    subprocess.run(["git", "add", "work/learned_memory.json"], cwd=str(repo), check=True)
    ok_mem, bad_mem = helper.check_staged(repo)
    assert ok_mem is True and bad_mem == []
    msg_mem = helper.build_commit_message(repo)
    assert "bo nho hoc tap" in msg_mem
    assert "98 bai" in msg_mem

    # Trường hợp B: thêm mục BUG mới vào docs/KNOWN_BUGS.md
    (repo / "docs" / "KNOWN_BUGS.md").write_text(
        "### BUG-001: Cu\n### BUG-033: Nang cap day cap nhat GitHub\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "docs/KNOWN_BUGS.md"], cwd=str(repo), check=True)
    msg_bug = helper.build_commit_message(repo)
    assert "BUG-033" in msg_bug
    assert "learned_memory" in msg_bug
    assert msg_bug.isascii()

    # Trường hợp C: lỡ stage file nhạy cảm -> check_staged phải chặn
    (repo / "api_keys.txt").write_text("AIzaSySECRET", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "api_keys.txt"], cwd=str(repo), check=True)
    ok_bad, bad_list = helper.check_staged(repo)
    assert ok_bad is False
    assert any(p == "api_keys.txt" for p, _ in bad_list)


def test_bug_033_day_cap_nhat_bat_contract_and_e2e(tmp_path, monkeypatch):
    """BUG-033: day_cap_nhat.bat phải giữ đúng hợp đồng tĩnh (CRLF, thuần ASCII, không *.txt,
    chạy verify_guard/pytest, đồng bộ nhánh main) và đẩy thành công kể cả khi remote có commit mới."""
    import os
    import shutil
    import subprocess

    bat_path = PROJECT_ROOT / "day_cap_nhat.bat"
    raw = bat_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"\n") == raw.count(b"\r\n")
    assert all(b < 128 for b in raw), "day_cap_nhat.bat phải thuần ASCII"

    bat_text = raw.decode("ascii")
    for required in (
        "verify_guard.py",
        "pytest.exe",
        "pyproject.toml",
        "push_helper.py",
        "work\\learned_memory.json",
        "git fetch origin main",
        "git pull --rebase",
        "--no-pause",
    ):
        assert required in bat_text
    assert "*.txt" not in bat_text

    # Mô phỏng chạy thật bằng cmd.exe với bare remote cục bộ
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-B", "main"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Seed"], cwd=str(seed), check=True)
    subprocess.run(["git", "config", "user.email", "seed@example.com"], cwd=str(seed), check=True)
    (seed / "src").mkdir()
    (seed / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
    (seed / "work").mkdir()
    (seed / "work" / "learned_memory.json").write_text('{"total_approved_learned": 1}\n', encoding="utf-8")
    (seed / ".github_repo_url").write_text(f"{bare}\n", encoding="utf-8")
    (seed / ".gitignore").write_text(".env\napi_keys.txt\nconfig.local.yaml\nwork/\ninput/*.docx\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "work/learned_memory.json"], cwd=str(seed), check=True)
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    # Clone bản làm việc từ bare remote
    local_repo = tmp_path / "local_repo"
    subprocess.run(["git", "clone", "-b", "main", str(bare), str(local_repo)], check=True, capture_output=True)
    shutil.copy2(bat_path, local_repo / "day_cap_nhat.bat")
    (local_repo / ".agents").mkdir(exist_ok=True)
    shutil.copy2(PROJECT_ROOT / ".agents" / "push_helper.py", local_repo / ".agents" / "push_helper.py")

    # Tạo commit mới trên bare remote (giả lập máy khác vừa push trước)
    (seed / "README.md").write_text("# Remote newer commit\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "remote commit"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    # Ở máy local: sửa code + learned_memory + đặt file bí mật (tuyệt đối không được đẩy)
    (local_repo / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
    (local_repo / "work" / "learned_memory.json").write_text('{"total_approved_learned": 2}\n', encoding="utf-8")
    (local_repo / "api_keys.txt").write_text("AIzaSyDO_NOT_PUSH\n", encoding="utf-8")
    (local_repo / ".env").write_text("GEMINI_API_KEY=SECRET\n", encoding="utf-8")
    (local_repo / "config.local.yaml").write_text("workers: 1\n", encoding="utf-8")
    (local_repo / "input").mkdir(exist_ok=True)
    (local_repo / "input" / "doc.docx").write_bytes(b"secret")

    url_before = (local_repo / ".github_repo_url").read_bytes()
    env = os.environ.copy()
    env["TOMTAT_PUSH_REPO"] = str(bare)
    res = subprocess.run(
        ["cmd.exe", "/c", "day_cap_nhat.bat", "--no-pause"],
        cwd=str(local_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "[THANH CONG]" in res.stdout
    assert (local_repo / ".github_repo_url").read_bytes() == url_before

    # Kiểm tra nội dung đã lên bare remote
    ls_remote = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "refs/heads/main"],
        cwd=str(bare),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "src/app.py" in ls_remote
    assert "work/learned_memory.json" in ls_remote
    assert "README.md" in ls_remote
    for secret in ("api_keys.txt", ".env", "config.local.yaml", "input/doc.docx"):
        assert secret not in ls_remote


def test_bug_105_updater_syncs_gemini_web_proxy_with_empty_cookies_and_preserves_user_cookies(
    tmp_path: Path,
    monkeypatch,
):
    """BUG-105 -> BUG-109 (kiến trúc 1 thư mục duy nhất `tools/gemini-web-proxy/`):
    1. Cập nhật ZIP qua `run_update_detailed()` cập nhật trực tiếp `tools/gemini-web-proxy/`,
       tự tạo `tools/gemini-web-proxy/proxy.env` rỗng từ `proxy.env.example` (không tạo bản
       trùng lặp `work/gemini-web-proxy/`), bảo vệ nguyên vẹn `PROTECTED_ENTRIES`.
    2. Cập nhật lần sau (cả khi ZIP lỡ chứa `proxy.env` hay manifest cũ từng liệt kê `proxy.env`)
       cập nhật code/script và dọn file mã cũ, nhưng tuyệt đối KHÔNG ghi đè hay xóa
       `tools/gemini-web-proxy/proxy*.env` và `tools/gemini-web-proxy/cookies*/`.
    3. Di trú 1 lần từ bản `BUG-105` cũ (`work/gemini-web-proxy/`): khi `create_app(cfg)` hoặc
       `ensure_proxy_setup` chạy, tự chép nguyên vẹn cookie thật + `cookies*/` sang
       `tools/gemini-web-proxy/` và dọn gọn `work/gemini-web-proxy/` trùng lặp (bảo vệ nếu có `src/.git`)."""
    import io
    import shutil
    import subprocess
    import zipfile
    from tomtat.config import load_config
    from tomtat.updater import (
        PROTECTED_ENTRIES,
        ensure_proxy_setup,
        is_protected_update_path,
        run_update_detailed,
        sanitize_proxy_env_text,
    )
    from tomtat.web import create_app

    # 1. Kiểm tra sanitize_proxy_env_text làm sạch mọi khóa cookie, giữ nguyên cấu hình khác & CRLF
    dirty_env = (
        "GEMINI_COOKIES=SID=secret; __Secure-1PSID=tok1; __Secure-1PSIDTS=tok2\r\n"
        "GEMINI_SECURE_1PSID=tok1\r\n"
        "GEMINI_SECURE_1PSIDTS=tok2\r\n"
        "GEMINI_REFRESH_INTERVAL=1440\r\n"
        "RATE_LIMIT_MAX_REQUESTS=60\r\n"
    )
    cleaned_env = sanitize_proxy_env_text(dirty_env)
    assert "secret" not in cleaned_env and "tok1" not in cleaned_env and "tok2" not in cleaned_env
    assert "GEMINI_COOKIES=\r\n" in cleaned_env
    assert "GEMINI_SECURE_1PSID=\r\n" in cleaned_env
    assert "GEMINI_REFRESH_INTERVAL=1440\r\n" in cleaned_env
    assert "RATE_LIMIT_MAX_REQUESTS=60\r\n" in cleaned_env

    # 2. ZIP update lần 1 trên máy người dùng mới -> chỉ có 1 thư mục tools/gemini-web-proxy/
    zip_ws = tmp_path / "zip_user"
    zip_ws.mkdir()
    (zip_ws / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")
    (zip_ws / "work").mkdir()
    (zip_ws / "work" / "user_state.json").write_text('{"keep": true}', encoding="utf-8")

    def _make_zip(comment: bytes, files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.comment = comment
            for rel, content in files.items():
                zf.writestr(f"TomTatBienSoan-main/{rel}", content)
        return buf.getvalue()

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    z1 = _make_zip(
        b"1111111111111111111111111111111111111111",
        {
            "README.md": "v1\n",
            "work/user_state.json": '{"OVERWRITTEN": true}',
            "tools/gemini-web-proxy/start_proxy.bat": "@echo off\r\necho v1\r\n",
            "tools/gemini-web-proxy/khoi_dong_all.bat": "@echo off\r\necho all v1\r\n",
            "tools/gemini-web-proxy/proxy.env.example": "GEMINI_COOKIES=LEAKED_SHOULD_STRIP\nGEMINI_REFRESH_INTERVAL=1440\n",
            "tools/gemini-web-proxy/cookie-sync-extension/manifest.json": '{"version":"1.0.1"}\n',
            "tools/gemini-web-proxy/src/main.go": "package main // v1\n",
            "tools/gemini-web-proxy/src/old.go": "package main // old\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z1))
    d1 = run_update_detailed(zip_ws)
    assert d1["ok"] is True
    assert PROTECTED_ENTRIES == {"input", "output", "work", ".venv", ".env", "api_keys.txt"}
    assert (zip_ws / "work" / "user_state.json").read_text(encoding="utf-8") == '{"keep": true}'
    assert not (zip_ws / "work" / "gemini-web-proxy").exists(), "Không được tạo thư mục trùng work/gemini-web-proxy/"

    pdir = zip_ws / "tools" / "gemini-web-proxy"
    assert pdir.is_dir()
    assert "echo v1" in (pdir / "start_proxy.bat").read_text(encoding="utf-8")
    assert (pdir / "src" / "main.go").read_text(encoding="utf-8") == "package main // v1\n"
    assert (pdir / "src" / "old.go").exists()
    p1_txt = (pdir / "proxy.env").read_text(encoding="utf-8")
    assert "LEAKED_SHOULD_STRIP" not in p1_txt
    assert "GEMINI_COOKIES=\n" in p1_txt and "GEMINI_REFRESH_INTERVAL=1440" in p1_txt

    # 3. Người dùng điền cookie thật vào tools/gemini-web-proxy/proxy.env + cookies/
    #    (giả lập thêm manifest cũ từng liệt kê proxy.env & ZIP mới lỡ nhét proxy.env/cookies/) -> PHẢI giữ nguyên 100%
    user_cookie_env = "GEMINI_COOKIES=SID=my_real_sid; __Secure-1PSID=my_psid\nGEMINI_REFRESH_INTERVAL=1440\n"
    (pdir / "proxy.env").write_text(user_cookie_env, encoding="utf-8")
    (pdir / "proxy2.env").write_text(user_cookie_env, encoding="utf-8")
    (pdir / "cookies").mkdir()
    (pdir / "cookies" / "pushed-session.json").write_text('{"live": true}', encoding="utf-8")

    mf_path = zip_ws / "work" / ".updater_manifest.json"
    mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
    mf_data["files"].append("tools/gemini-web-proxy/proxy.env")
    mf_path.write_text(json.dumps(mf_data), encoding="utf-8")

    assert is_protected_update_path("tools/gemini-web-proxy/proxy.env") is True
    assert is_protected_update_path("tools/gemini-web-proxy/proxy4.env") is True
    assert is_protected_update_path("tools/gemini-web-proxy/cookies2/pushed-session.json") is True
    assert is_protected_update_path("tools/gemini-web-proxy/proxy.env.example") is False

    z2 = _make_zip(
        b"2222222222222222222222222222222222222222",
        {
            "README.md": "v2\n",
            "tools/gemini-web-proxy/start_proxy.bat": "@echo off\r\necho v2\r\n",
            "tools/gemini-web-proxy/khoi_dong_all.bat": "@echo off\r\necho all v2\r\n",
            "tools/gemini-web-proxy/proxy.env.example": "GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=9999\n",
            "tools/gemini-web-proxy/proxy.env": "GEMINI_COOKIES=OVERWRITTEN_BY_ZIP\n",
            "tools/gemini-web-proxy/cookies/pushed-session.json": '{"OVERWRITTEN": true}',
            "tools/gemini-web-proxy/cookie-sync-extension/manifest.json": '{"version":"1.0.2"}\n',
            "tools/gemini-web-proxy/src/main.go": "package main // v2\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z2))
    d2 = run_update_detailed(zip_ws)
    assert d2["ok"] is True
    assert "echo v2" in (pdir / "start_proxy.bat").read_text(encoding="utf-8")
    assert (pdir / "src" / "main.go").read_text(encoding="utf-8") == "package main // v2\n"
    assert not (pdir / "src" / "old.go").exists()  # dọn file mã nguồn cũ
    assert (pdir / "proxy.env").read_text(encoding="utf-8") == user_cookie_env  # bảo toàn cookie người dùng
    assert (pdir / "proxy2.env").read_text(encoding="utf-8") == user_cookie_env
    assert (pdir / "cookies" / "pushed-session.json").read_text(encoding="utf-8") == '{"live": true}'
    assert not (zip_ws / "work" / "gemini-web-proxy").exists()

    # 4. Di trú 1 lần từ bản BUG-105 cũ (còn work/gemini-web-proxy/ chứa cookie thật) khi create_app khởi động
    old_ws = tmp_path / "legacy_work_migration"
    old_ws.mkdir()
    shutil.copy2(PROJECT_ROOT / "config.yaml", old_ws / "config.yaml")
    (old_ws / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    (old_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").write_text("@echo off\r\n", encoding="utf-8")
    (old_ws / "tools" / "gemini-web-proxy" / "proxy.env.example").write_text("GEMINI_COOKIES=\nAPP_ENV=production\n", encoding="utf-8")
    (old_ws / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    (old_ws / "work" / "gemini-web-proxy" / "cookies").mkdir(parents=True)
    (old_ws / "work" / "gemini-web-proxy" / "proxy.env").write_text(user_cookie_env, encoding="utf-8")
    (old_ws / "work" / "gemini-web-proxy" / "cookies" / "pushed-session.json").write_text('{"migrated": true}', encoding="utf-8")

    cfg_old = load_config(root=old_ws)
    create_app(cfg_old, mock=True)
    assert (old_ws / "tools" / "gemini-web-proxy" / "proxy.env").read_text(encoding="utf-8") == user_cookie_env
    assert (old_ws / "tools" / "gemini-web-proxy" / "cookies" / "pushed-session.json").read_text(encoding="utf-8") == '{"migrated": true}'
    assert not (old_ws / "work" / "gemini-web-proxy").exists(), "Sau di trú an toàn phải dọn gọn work/gemini-web-proxy cũ"

    # 5. Nếu máy phát triển có work/gemini-web-proxy/src/.git -> chỉ chép cookie thiếu, không xóa repo dev
    dev_ws = tmp_path / "dev_git_preserve"
    (dev_ws / "tools" / "gemini-web-proxy").mkdir(parents=True)
    (dev_ws / "tools" / "gemini-web-proxy" / "proxy.env.example").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    (dev_ws / "work" / "gemini-web-proxy" / "src" / ".git").mkdir(parents=True)
    (dev_ws / "work" / "gemini-web-proxy" / "proxy.env").write_text(user_cookie_env, encoding="utf-8")
    ensure_proxy_setup(dev_ws)
    assert (dev_ws / "tools" / "gemini-web-proxy" / "proxy.env").read_text(encoding="utf-8") == user_cookie_env
    assert (dev_ws / "work" / "gemini-web-proxy" / "src" / ".git").is_dir()

    # 6. Git pull update path: giữ nguyên 1 thư mục tools/gemini-web-proxy/ và tự tạo proxy.env rỗng
    bare = tmp_path / "bare_proxy.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed_proxy"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-B", "main"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Seed"], cwd=str(seed), check=True)
    subprocess.run(["git", "config", "user.email", "seed@example.com"], cwd=str(seed), check=True)
    (seed / "README.md").write_text("v1\n", encoding="utf-8")
    (seed / ".github_repo_url").write_text(f"{bare}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    git_user = tmp_path / "git_user"
    subprocess.run(["git", "clone", "-b", "main", str(bare), str(git_user)], check=True, capture_output=True)

    (seed / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    (seed / "tools" / "gemini-web-proxy" / "proxy.env.example").write_text("GEMINI_COOKIES=\nAPP_ENV=production\n", encoding="utf-8")
    (seed / "tools" / "gemini-web-proxy" / "src" / "app.go").write_text("package main // git-v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "add proxy"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    remote_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(seed), capture_output=True, text=True, check=True
    ).stdout.strip()
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda _r=None: remote_head)
    g1 = run_update_detailed(git_user)
    assert g1["ok"] is True and g1["method"] == "git"
    assert (git_user / "tools" / "gemini-web-proxy" / "proxy.env").read_text(encoding="utf-8") == "GEMINI_COOKIES=\nAPP_ENV=production\n"
    assert (git_user / "tools" / "gemini-web-proxy" / "src" / "app.go").read_text(encoding="utf-8") == "package main // git-v1\n"
    assert not (git_user / "work" / "gemini-web-proxy").exists()


def test_bug_105_push_helper_sanitizes_and_blocks_cookie_leaks_and_repo_template_contract(tmp_path: Path):
    """BUG-105 -> BUG-109 (hợp đồng bảo mật & 1 thư mục duy nhất `tools/gemini-web-proxy/`):
    1. `push_helper.check_staged` cho phép `proxy.env.example` sạch và CHẶN TUYỆT ĐỐI mọi
       `proxy*.env`, `cookies*`, `src/.git` cũng như `proxy.env.example` bị lộ cookie.
    2. Hợp đồng tĩnh kho thật: `tools/gemini-web-proxy/` đủ mã nguồn/script/extension/`proxy.env.example`
       (để trống `GEMINI_COOKIES=`), `.gitignore` chặn `proxy*.env` & `cookies*/`, Git không track
       `proxy*.env`/`cookies*`, và kiểm tra thực thi `:env_has_cookie_or_session` trên `start_proxy.bat`."""
    import importlib.util
    import subprocess

    helper_path = PROJECT_ROOT / ".agents" / "push_helper.py"
    spec = importlib.util.spec_from_file_location("push_helper_bug109", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    # 1. Kiểm tra check_staged cho phép bản sạch (proxy.env.example) và CHẶN mọi proxy*.env / cookie leak
    repo = tmp_path / "repo"
    tpl = repo / "tools" / "gemini-web-proxy"
    (tpl / "src").mkdir(parents=True)
    (tpl / "cookie-sync-extension").mkdir(parents=True)
    (tpl / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    (tpl / "cookie-sync-extension" / "manifest.json").write_text("{}\n", encoding="utf-8")
    (tpl / "proxy.env.example").write_text("GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=1440\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "tools/gemini-web-proxy"], cwd=str(repo), check=True)
    ok_clean, bad_clean = helper.check_staged(repo)
    assert ok_clean is True and bad_clean == []

    # Cố tình chèn cookie vào proxy.env.example -> PHẢI CHẶN
    (tpl / "proxy.env.example").write_text("GEMINI_COOKIES=SID=real; __Secure-1PSID=leaked\n", encoding="utf-8")
    subprocess.run(["git", "add", "tools/gemini-web-proxy/proxy.env.example"], cwd=str(repo), check=True)
    ok_leak, bad_leak = helper.check_staged(repo)
    assert ok_leak is False
    assert any(p == "tools/gemini-web-proxy/proxy.env.example" for p, _ in bad_leak)

    # Cố tình stage proxy.env (kể cả rỗng) -> PHẢI CHẶN (vì proxy*.env là file cá nhân)
    (tpl / "proxy.env.example").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    (tpl / "proxy.env").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "tools/gemini-web-proxy/proxy.env.example", "tools/gemini-web-proxy/proxy.env"], cwd=str(repo), check=True)
    ok_env, bad_env = helper.check_staged(repo)
    assert ok_env is False
    assert any(p == "tools/gemini-web-proxy/proxy.env" for p, _ in bad_env)

    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/proxy.env") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/proxy4.env") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/cookies/abc.txt") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/cookies4/pushed-session.json") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/src/.git/HEAD") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/proxy.env.example") is None

    # 2. Hợp đồng tĩnh của thư mục duy nhất tools/gemini-web-proxy/ thật trên repo
    real_tpl = PROJECT_ROOT / "tools" / "gemini-web-proxy"
    assert real_tpl.is_dir()
    for req in (
        "start_proxy.bat",
        "khoi_dong_all.bat",
        "proxy.env.example",
        "cookie-sync-extension/manifest.json",
        "cookie-sync-extension/background.js",
        "src/Dockerfile",
    ):
        assert (real_tpl / req).exists(), f"Thiếu {req} trong tools/gemini-web-proxy"
    assert not (real_tpl / "src" / ".git").exists()
    for bloat in ("assets", "examples", "docs", ".github", "README.md", "taskfile.yml", ".air.toml"):
        assert not (real_tpl / "src" / bloat).exists(), f"Rác upstream không được nằm trong tools/gemini-web-proxy/src/{bloat}"

    ex_txt = (real_tpl / "proxy.env.example").read_text(encoding="utf-8")
    assert helper.find_proxy_env_cookie_leaks(ex_txt) == [], "proxy.env.example bị lộ cookie!"
    assert any(line.strip() == "GEMINI_COOKIES=" for line in ex_txt.splitlines())

    gi_txt = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "tools/gemini-web-proxy/proxy*.env" in gi_txt
    assert "tools/gemini-web-proxy/cookies*/" in gi_txt

    if (PROJECT_ROOT / ".git").exists():
        tracked = subprocess.run(
            ["git", "ls-files", "--", "tools/gemini-web-proxy"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert "tools/gemini-web-proxy/proxy.env.example" in tracked or not tracked
        for t in tracked:
            assert not re.fullmatch(r"tools/gemini-web-proxy/proxy\d*\.env", t), f"Không được track {t}"
            assert not re.match(r"tools/gemini-web-proxy/cookies\d*/", t), f"Không được track {t}"

    # 3. Hợp đồng script đẩy/cập nhật/đóng gói/cài đặt & hướng dẫn GitHub
    day_txt = (PROJECT_ROOT / "day_cap_nhat.bat").read_text(encoding="ascii")
    assert "tools" in day_txt
    assert "sync-proxy-template" not in day_txt, "Không cần đồng bộ 2 chiều trong day_cap_nhat.bat nữa"
    cap_txt = (PROJECT_ROOT / "cap_nhat.bat").read_text(encoding="utf-8")
    assert "tools/gemini-web-proxy" in cap_txt and "work\\gemini-web-proxy" not in cap_txt
    pack_txt = (PROJECT_ROOT / "dong_goi_chia_se.bat").read_text(encoding="utf-8")
    assert "proxy.env.example" in pack_txt and "work\\gemini-web-proxy" not in pack_txt
    setup_txt = (PROJECT_ROOT / "setup.bat").read_text(encoding="utf-8")
    assert "ensure_proxy_setup" in setup_txt and "tools\\gemini-web-proxy\\khoi_dong_all.bat" in setup_txt
    assert "choice /C 123" in setup_txt
    readme_txt = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Download ZIP" in readme_txt and "tools\\gemini-web-proxy\\khoi_dong_all.bat" in readme_txt
    assert "work\\gemini-web-proxy" not in readme_txt

    # 4. Kiểm tra thực thi logic :env_has_cookie_or_session của start_proxy.bat trên cmd.exe
    for bat_name in ("start_proxy.bat", "khoi_dong_all.bat"):
        raw_bat = (real_tpl / bat_name).read_bytes()
        assert raw_bat.count(b"\n") == raw_bat.count(b"\r\n"), f"{bat_name} phải dùng CRLF cho cmd.exe"
    start_bat_txt = (real_tpl / "start_proxy.bat").read_text(encoding="utf-8")
    assert "proxy.env.example" in start_bat_txt
    assert "work\\gemini-web-proxy" not in start_bat_txt
    marker = "\n:env_has_cookie_or_session"
    assert marker in start_bat_txt
    sub_code = start_bat_txt[start_bat_txt.index(marker) + 1 :]
    harness = tmp_path / "test_cookie_chk.bat"
    harness.write_bytes(
        (
            "@echo off\r\ncall :env_has_cookie_or_session \"%~1\" \"%~2\"\r\nexit /b %errorlevel%\r\n"
            + sub_code.replace("\r\n", "\n").replace("\n", "\r\n")
        ).encode("ascii")
    )
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("GEMINI_COOKIES=\r\nAPP_ENV=production\r\n", encoding="utf-8")
    filled_env = tmp_path / "filled.env"
    filled_env.write_text(
        "GEMINI_COOKIES=SID=abc; __Secure-1PSID=" + ("A" * 2900) + "; X=\"a&b|c\"\r\nAPP_ENV=production\r\n",
        encoding="utf-8",
    )
    no_cdir = tmp_path / "no_cookies"
    with_cdir = tmp_path / "with_cookies"
    with_cdir.mkdir()
    (with_cdir / "pushed-session.json").write_text("{}", encoding="utf-8")

    rc_empty = subprocess.run(["cmd.exe", "/c", str(harness), str(empty_env), str(no_cdir)], capture_output=True).returncode
    rc_filled = subprocess.run(["cmd.exe", "/c", str(harness), str(filled_env), str(no_cdir)], capture_output=True).returncode
    rc_session = subprocess.run(["cmd.exe", "/c", str(harness), str(empty_env), str(with_cdir)], capture_output=True).returncode
    assert rc_empty == 1, "proxy*.env có GEMINI_COOKIES= rỗng phải bị bỏ qua (errorlevel 1)"
    assert rc_filled == 0, "proxy*.env có cookie 3KB phải được nhận diện (errorlevel 0)"
    assert rc_session == 0, "proxy*.env rỗng nhưng có pushed-session.json phải được nhận diện (errorlevel 0)"


def test_bug_109_single_folder_proxy_protection_migration_push_guard_and_setup_contract(tmp_path: Path):
    """BUG-109: Xác minh `verify_guard.check_proxy_templates()` cho phép `proxy*.env` (có cookie thật)
    và `cookies*/` tồn tại cục bộ (untracked) trong `tools/gemini-web-proxy/`, nhưng chặn ngay nếu
    `proxy.env.example` bị lộ cookie, thiếu quy tắc `.gitignore` hoặc `proxy*.env` bị track trong Git."""
    import importlib.util

    vg_path = PROJECT_ROOT / ".agents" / "verify_guard.py"
    spec = importlib.util.spec_from_file_location("verify_guard_bug109", vg_path)
    assert spec is not None and spec.loader is not None
    vg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vg)

    # Repo giả lập có cookie thật + cookies*/ trên đĩa (untracked) + proxy.env.example sạch + .gitignore chuẩn -> PASS
    fake_root = tmp_path / "ws_ok"
    pdir = fake_root / "tools" / "gemini-web-proxy"
    (pdir / "src").mkdir(parents=True)
    (pdir / "cookie-sync-extension").mkdir(parents=True)
    (pdir / "cookies").mkdir(parents=True)
    (pdir / "start_proxy.bat").write_text("@echo off\r\n", encoding="utf-8")
    (pdir / "khoi_dong_all.bat").write_text("@echo off\r\n", encoding="utf-8")
    (pdir / "proxy.env.example").write_text("GEMINI_COOKIES=\nAPP_ENV=production\n", encoding="utf-8")
    (pdir / "proxy.env").write_text("GEMINI_COOKIES=SID=real_local_cookie; __Secure-1PSID=local_tok\n", encoding="utf-8")
    (pdir / "cookies" / "pushed-session.json").write_text('{"local": true}', encoding="utf-8")
    (pdir / "cookie-sync-extension" / "manifest.json").write_text("{}\n", encoding="utf-8")
    (pdir / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    (fake_root / ".gitignore").write_text(
        "tools/gemini-web-proxy/proxy*.env\ntools/gemini-web-proxy/cookies*/\n",
        encoding="utf-8",
    )

    orig_root = vg.ROOT
    try:
        vg.ROOT = fake_root
        assert vg.check_proxy_templates() == [], "verify_guard phải cho phép proxy*.env/cookies* cục bộ chưa track"

        # Lộ cookie trong proxy.env.example -> PHẢI báo lỗi
        (pdir / "proxy.env.example").write_text("GEMINI_COOKIES=SID=leak\n", encoding="utf-8")
        errs_leak = vg.check_proxy_templates()
        assert any("proxy.env.example" in e for e in errs_leak)

        # Khôi phục proxy.env.example nhưng xóa dòng bảo vệ trong .gitignore -> PHẢI báo lỗi
        (pdir / "proxy.env.example").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
        (fake_root / ".gitignore").write_text("work/\n", encoding="utf-8")
        errs_gi = vg.check_proxy_templates()
        assert any(".gitignore" in e for e in errs_gi)
    finally:
        vg.ROOT = orig_root


def test_bug_108_push_helper_check_staged_allows_deleting_forbidden_paths_but_blocks_acmr(tmp_path: Path):
    """BUG-108: `push_helper.check_staged` PHẢI cho phép stage thao tác XÓA (`D`) các file rác/cấm
    đã từng bị track trước đó (như rác upstream trong `tools/gemini-web-proxy/src/{examples,assets,.air.toml}`
    hoặc file bí mật cần gỡ khỏi Git), đồng thời vẫn CHẶN TUYỆT ĐỐI mọi thao tác thêm/sửa/đổi tên (`ACMRT`)
    đường dẫn bị cấm hoặc lộ cookie trong `proxy*.env`."""
    import importlib.util
    import subprocess

    helper_path = PROJECT_ROOT / ".agents" / "push_helper.py"
    spec = importlib.util.spec_from_file_location("push_helper_bug108", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    repo = tmp_path / "repo_bug108"
    (repo / "tools" / "gemini-web-proxy" / "src" / "examples").mkdir(parents=True)
    (repo / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    (repo / "tools" / "gemini-web-proxy" / "src" / ".air.toml").write_text("root = '.'\n", encoding="utf-8")
    (repo / "tools" / "gemini-web-proxy" / "src" / "examples" / "demo.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "tools" / "gemini-web-proxy" / "proxy.env").write_text("GEMINI_COOKIES=\n", encoding="utf-8")
    (repo / "api_keys.txt").write_text("OLD_ACCIDENTAL_KEY\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "legacy commit with bloat"], cwd=str(repo), check=True, capture_output=True)

    # 1. Stage XÓA (D) các file rác upstream và file bí mật -> check_staged PHẢI cho qua (an toàn)
    subprocess.run(
        [
            "git",
            "rm",
            "-q",
            "tools/gemini-web-proxy/src/.air.toml",
            "tools/gemini-web-proxy/src/examples/demo.py",
            "api_keys.txt",
        ],
        cwd=str(repo),
        check=True,
    )
    ok_del, bad_del = helper.check_staged(repo)
    assert ok_del is True and bad_del == [], f"Không được chặn thao tác xóa file cấm cũ: {bad_del}"

    # 2. Nhưng thêm mới (A) một file rác upstream khác -> PHẢI chặn ngay
    (repo / "tools" / "gemini-web-proxy" / "src" / "examples").mkdir(parents=True, exist_ok=True)
    (repo / "tools" / "gemini-web-proxy" / "src" / "examples" / "new_bloat.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "tools/gemini-web-proxy/src/examples/new_bloat.py"], cwd=str(repo), check=True)
    ok_add, bad_add = helper.check_staged(repo)
    assert ok_add is False
    assert any(p == "tools/gemini-web-proxy/src/examples/new_bloat.py" for p, _ in bad_add)

    # 3. Gỡ file rác mới thêm, nhưng sửa (M) proxy.env chứa cookie thật -> PHẢI chặn ngay
    subprocess.run(["git", "reset", "-q", "HEAD", "--", "tools/gemini-web-proxy/src/examples/new_bloat.py"], cwd=str(repo), check=True)
    (repo / "tools" / "gemini-web-proxy" / "proxy.env").write_text(
        "GEMINI_COOKIES=SID=secret; __Secure-1PSID=tok\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "tools/gemini-web-proxy/proxy.env"], cwd=str(repo), check=True)
    ok_cookie, bad_cookie = helper.check_staged(repo)
    assert ok_cookie is False
    assert any(p == "tools/gemini-web-proxy/proxy.env" for p, _ in bad_cookie)


def test_bug_144_batch_scripts_crlf_ascii_gitattributes_and_updater_normalization(tmp_path: Path, monkeypatch):
    """BUG-144: Ngăn lỗi cmd.exe cắt mất 2 ký tự đầu mỗi dòng ('cp', 'tlocal', 'et', 'ho'...)
    khi chạy khoi_dong_all.bat -> start_proxy.bat sau khi cập nhật từ GitHub ZIP:
    1. Toàn bộ .bat/.cmd trong repo phải thuần ASCII (không còn ký tự đa byte như '↻'), không BOM, chỉ dùng CRLF.
    2. .gitattributes ép `*.bat text eol=crlf` & `*.cmd text eol=crlf` để `git archive` (GitHub ZIP) xuất CRLF,
       và được khai báo trong day_cap_nhat.bat + dong_goi_chia_se.bat.
    3. updater.run_update_detailed (ZIP và Git) cùng cap_nhat.bat phải chuẩn hóa .bat/.cmd về CRLF không BOM
       (không làm đổi xuống dòng file .py).
    4. verify_guard.check_batch_scripts() phải phát hiện đủ mọi vi phạm (non-ASCII, LF, BOM, thiếu .gitattributes)."""
    import subprocess
    from tomtat.updater import _normalize_windows_batch_bytes, run_update_detailed

    # 1. Hợp đồng tĩnh trên toàn bộ .bat/.cmd và .gitattributes của repo thật
    skip_dirs = {".git", ".venv", "work", "input", "output", "__pycache__", "node_modules"}
    bat_files = [
        p
        for p in sorted(PROJECT_ROOT.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in {".bat", ".cmd"}
        and not any(part in skip_dirs for part in p.relative_to(PROJECT_ROOT).parts)
    ]
    assert bat_files, "Phải tìm thấy các file .bat của dự án"
    for bf in bat_files:
        raw = bf.read_bytes()
        rel = bf.relative_to(PROJECT_ROOT).as_posix()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} không được chứa UTF-8 BOM"
        crlf = raw.count(b"\r\n")
        assert raw.count(b"\n") == crlf and raw.count(b"\r") == crlf, f"{rel} phải dùng hoàn toàn CRLF"
        assert all(b < 128 for b in raw), f"{rel} phải thuần ASCII để tránh lỗi lệch byte cmd.exe với chcp 65001"

    start_proxy_txt = (PROJECT_ROOT / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_text(encoding="ascii")
    assert "(Reload)" in start_proxy_txt
    assert "\u21bb" not in start_proxy_txt

    ga_path = PROJECT_ROOT / ".gitattributes"
    assert ga_path.is_file()
    ga_txt = ga_path.read_text(encoding="utf-8")
    assert re.search(r"^\*\.bat\s+.*\beol=crlf\b", ga_txt, re.MULTILINE)
    assert re.search(r"^\*\.cmd\s+.*\beol=crlf\b", ga_txt, re.MULTILINE)
    assert ".gitattributes" in (PROJECT_ROOT / "day_cap_nhat.bat").read_text(encoding="ascii")
    assert ".gitattributes" in (PROJECT_ROOT / "dong_goi_chia_se.bat").read_text(encoding="ascii")
    cap_txt = (PROJECT_ROOT / "cap_nhat.bat").read_text(encoding="ascii")
    assert "TrimStart([char]0xFEFF)" in cap_txt and "[char]13 + [char]10" in cap_txt

    # 2. Kiểm tra git archive xuất CRLF khi repo có .gitattributes thật
    arch_repo = tmp_path / "arch_repo"
    arch_repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(arch_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(arch_repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(arch_repo), check=True)
    (arch_repo / ".gitattributes").write_bytes(ga_path.read_bytes())
    (arch_repo / "sample.bat").write_bytes(b"@echo off\r\nchcp 65001 >nul\r\necho OK\r\n")
    subprocess.run(["git", "add", "."], cwd=str(arch_repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(arch_repo), check=True, capture_output=True)
    arch_bytes = subprocess.run(
        ["git", "archive", "--format=zip", "HEAD"],
        cwd=str(arch_repo),
        capture_output=True,
        check=True,
    ).stdout
    with zipfile.ZipFile(io.BytesIO(arch_bytes)) as zf:
        bat_in_zip = zf.read("sample.bat")
    assert bat_in_zip == b"@echo off\r\nchcp 65001 >nul\r\necho OK\r\n"

    # 3. updater ZIP normalization: ép LF + BOM trong ZIP thành CRLF không BOM, giữ nguyên .py,
    #    và tự sửa file .bat bị LF sẵn trên đĩa
    assert _normalize_windows_batch_bytes(b"\xef\xbb\xbf@echo off\necho a\recho b\r\n") == b"@echo off\r\necho a\r\necho b\r\n"

    zip_ws = tmp_path / "zip_crlf_ws"
    (zip_ws / "tools" / "gemini-web-proxy").mkdir(parents=True)
    (zip_ws / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")
    # Giả lập máy chị người dùng đã có sẵn start_proxy.bat bị LF trên đĩa từ lần cập nhật cũ
    (zip_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").write_bytes(b"@echo off\nchcp 65001 >nul\necho OK\n")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.comment = b"3333333333333333333333333333333333333333"
        zf.writestr("TomTatBienSoan-main/tools/gemini-web-proxy/start_proxy.bat", b"\xef\xbb\xbf@echo off\nchcp 65001 >nul\necho OK\n")
        zf.writestr("TomTatBienSoan-main/khoi_dong.bat", b"@echo off\necho run\n")
        zf.writestr("TomTatBienSoan-main/src/sample.py", b"x = 1\ny = 2\n")
    zip_data = buf.getvalue()

    class FakeZipResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeZipResp(zip_data))

    res_zip = run_update_detailed(zip_ws)
    assert res_zip["ok"] is True
    assert (zip_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_bytes() == b"@echo off\r\nchcp 65001 >nul\r\necho OK\r\n"
    assert (zip_ws / "khoi_dong.bat").read_bytes() == b"@echo off\r\necho run\r\n"
    assert (zip_ws / "src" / "sample.py").read_bytes() == b"x = 1\ny = 2\n"

    # Nhánh Git đã up-to-date cũng phải tự sửa file .bat bị LF (vd. máy clone với core.autocrlf=false)
    git_ws = tmp_path / "git_crlf_ws"
    (git_ws / ".git").mkdir(parents=True)
    (git_ws / "tools" / "gemini-web-proxy").mkdir(parents=True)
    (git_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").write_bytes(b"@echo off\necho git_lf\n")
    monkeypatch.setattr("tomtat.updater.get_current_commit", lambda root=None: "aaaa111122223333")
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda root=None: "aaaa111122223333")
    res_git = run_update_detailed(git_ws)
    assert res_git["ok"] is True and res_git["method"] == "git"
    assert (git_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").read_bytes() == b"@echo off\r\necho git_lf\r\n"

    # 4. Chạy thật cmd.exe để chứng minh điều kiện gây lỗi gốc (LF + '↻' + chcp 65001) bị hỏng,
    #    còn bản đã sửa (thuần ASCII) an toàn tuyệt đối kể cả khi bị ép LF
    broken_bat = tmp_path / "broken_lf_utf8.bat"
    broken_bat.write_bytes(
        "@echo off\nchcp 65001 >nul\nsetlocal\necho Tai lai (\u21bb)\necho OK_DONE\n".encode("utf-8")
    )
    r_broken = subprocess.run(["cmd.exe", "/c", str(broken_bat)], capture_output=True)
    assert b"is not recognized" in r_broken.stderr

    fixed_lf_bat = tmp_path / "fixed_lf_ascii.bat"
    fixed_lf_bat.write_bytes(
        b"@echo off\nchcp 65001 >nul\nsetlocal\necho Tai lai (Reload)\necho OK_DONE\n"
    )
    r_fixed = subprocess.run(["cmd.exe", "/c", str(fixed_lf_bat)], capture_output=True)
    assert r_fixed.returncode == 0
    assert r_fixed.stderr == b""
    assert b"OK_DONE" in r_fixed.stdout

    # 5. verify_guard.check_batch_scripts() bắt đủ mọi vi phạm
    vg_path = PROJECT_ROOT / ".agents" / "verify_guard.py"
    spec = importlib.util.spec_from_file_location("verify_guard_bug144", vg_path)
    assert spec is not None and spec.loader is not None
    vg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vg)

    assert vg.check_batch_scripts() == []

    fake_root = tmp_path / "vg_bad"
    fake_root.mkdir()
    (fake_root / "lf.bat").write_bytes(b"@echo off\necho lf\n")
    (fake_root / "bom.bat").write_bytes(b"\xef\xbb\xbf@echo off\r\necho bom\r\n")
    (fake_root / "utf8.bat").write_bytes("@echo off\r\necho Tai lai (\u21bb)\r\n".encode("utf-8"))
    orig_root = vg.ROOT
    try:
        vg.ROOT = fake_root
        errs = vg.check_batch_scripts()
        assert any("lf.bat" in e and "CRLF" in e for e in errs)
        assert any("bom.bat" in e and "BOM" in e for e in errs)
        assert any("utf8.bat" in e and "non-ASCII" in e for e in errs)
        assert any(".gitattributes" in e for e in errs)
    finally:
        vg.ROOT = orig_root
