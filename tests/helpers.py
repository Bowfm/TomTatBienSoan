"""Tiện ích dùng chung cho bộ kiểm thử (đọc mã nguồn frontend đã chia module)."""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_STATIC_DIR = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"


def read_frontend_source(kind: str, static_dir: Path | None = None) -> str:
    """Đọc toàn bộ mã nguồn của nhóm frontend (`editor`, `modals`, `css`) sau khi chia module."""
    base = static_dir or WEB_STATIC_DIR
    if kind == "editor":
        files = [base / "modules" / "editor.js", *sorted((base / "modules" / "editor").glob("*.js"))]
    elif kind == "modals":
        files = [base / "modules" / "modals.js", *sorted((base / "modules" / "modals").glob("*.js"))]
    elif kind == "css":
        files = [base / "app.css", *sorted((base / "styles").glob("*.css"))]
    else:
        raise ValueError(f"Unknown frontend source kind: {kind}")
    return "\n".join(p.read_text(encoding="utf-8") for p in files if p.is_file())
