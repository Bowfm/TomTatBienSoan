"""Fixtures and shared helpers for tomtat tests."""
from __future__ import annotations

from pathlib import Path
import sys
from docx import Document
import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
_REPO_ROOT = _TESTS_DIR.parent.resolve()


@pytest.fixture(autouse=True)
def _isolate_repo_local_config(monkeypatch):
    """Cô lập bộ test khỏi file cá nhân `config.local.yaml` tại thư mục gốc repo (BUG-078).

    Các test dùng `root=tmp_path` vẫn nạp `tmp_path/config.local.yaml` bình thường.
    """
    import tomtat.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "_IGNORE_LOCAL_CONFIG_ROOT", _REPO_ROOT)
    cfg_mod._YAML_PARSE_CACHE.clear()


@pytest.fixture
def make_docx():
    """Fixture tạo file docx giả lập với bảng 1 cột chứa danh sách cell_texts."""
    def _make(path: Path, cell_texts: list[str]) -> Path:
        doc = Document()
        table = doc.add_table(rows=len(cell_texts), cols=1)
        for i, t in enumerate(cell_texts):
            table.rows[i].cells[0].text = t
        doc.save(str(path))
        return path
    return _make
