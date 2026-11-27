"""Quản lý thư mục đơn nhất `tools/gemini-web-proxy` (khởi tạo `proxy.env`, di trú cookie cũ và kiểm tra chống lộ cookie).

Nguồn chân lý duy nhất dùng chung cho:
- `tomtat.updater` (bảo vệ `proxy*.env`/`cookies*/` khi cập nhật ZIP/Git, tạo `proxy.env` mẫu và di trú dữ liệu cũ từ `work/gemini-web-proxy`)
- `tomtat.web.app` & `setup.bat` (đảm bảo `tools/gemini-web-proxy/proxy.env` luôn sẵn sàng)
- `.agents/push_helper.py` & `.agents/verify_guard.py` (chặn tuyệt đối đưa `proxy*.env`, `cookies*/`, `.git` hay file rác lên GitHub)
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

PROXY_DIR_REL = "tools/gemini-web-proxy"
PROXY_TEMPLATE_REL = PROXY_DIR_REL  # tương thích ngược
PROXY_LEGACY_WORK_REL = "work/gemini-web-proxy"
PROXY_WORK_REL = PROXY_LEGACY_WORK_REL  # tương thích ngược
PROXY_ENV_EXAMPLE_NAME = "proxy.env.example"
PROXY_SYNC_STATE_FILE = ".template_sync_state.json"

PROXY_ENV_FILE_RE = re.compile(r"^proxy\d*\.env$", re.IGNORECASE)
PROXY_COOKIES_DIR_RE = re.compile(r"^cookies\d*$", re.IGNORECASE)
PROXY_COOKIE_KEYS_RE = re.compile(
    r"^(\s*(?:export\s+)?(?:GEMINI_COOKIES|GEMINI_SECURE_1PSID|GEMINI_SECURE_1PSIDTS)\s*=)(.*)$",
    re.IGNORECASE,
)
PROXY_COOKIE_TOKEN_LEAK_RE = re.compile(
    r"(?:__Secure-1PSID|__Secure-1PSIDTS|__Secure-1PSIDCC|__Secure-3PSID|SAPISID|APISID|HSID|SSID)\s*=\s*[^\s;\"']+",
    re.IGNORECASE,
)

# Các thư mục/file upstream trong `src/` không dùng khi build Docker (Dockerfile chỉ cần mã Go)
PROXY_SKIPPED_DIR_NAMES = frozenset({".git", "__pycache__", ".cookies", "tmp", ".pytest_cache"})
PROXY_SRC_BLOAT_DIRS = frozenset({"assets", "examples", "docs", ".github"})
PROXY_SRC_BLOAT_FILES = frozenset({"readme.md", "taskfile.yml", ".air.toml"})


def is_proxy_env_rel(norm_rel: str) -> bool:
    """Trả về True cho `proxy.env`, `proxy2.env`..`proxy4.env` (không khớp `proxy.env.example`)."""
    clean = str(norm_rel or "").replace("\\", "/").lstrip("/")
    return "/" not in clean and bool(PROXY_ENV_FILE_RE.match(clean))


def is_proxy_user_data_rel(norm_rel: str) -> bool:
    """Trả về True nếu đường dẫn từ gốc repo là dữ liệu cục bộ/nhạy cảm trong `tools/gemini-web-proxy/`."""
    clean = str(norm_rel or "").replace("\\", "/").lstrip("/")
    prefix = f"{PROXY_DIR_REL}/"
    low = clean.lower()
    if low == PROXY_DIR_REL or not low.startswith(prefix):
        return False
    sub = clean[len(prefix) :]
    parts = [p for p in sub.split("/") if p]
    if not parts:
        return False
    if len(parts) == 1 and PROXY_ENV_FILE_RE.match(parts[0]):
        return True
    if PROXY_COOKIES_DIR_RE.match(parts[0]):
        return True
    if parts[0].lower() == PROXY_SYNC_STATE_FILE:
        return True
    if len(parts) >= 2 and parts[0].lower() == "src" and parts[1].lower() == ".git":
        return True
    return False


def is_skipped_proxy_rel(norm_rel: str) -> bool:
    """Trả về True nếu đường dẫn tương đối bên trong `tools/gemini-web-proxy/` bị cấm đưa lên GitHub."""
    parts = [p for p in str(norm_rel or "").replace("\\", "/").split("/") if p]
    if not parts:
        return True
    lower_parts = [p.lower() for p in parts]
    if len(parts) == 1 and PROXY_ENV_FILE_RE.match(parts[0]):
        return True
    if any(p in PROXY_SKIPPED_DIR_NAMES for p in lower_parts):
        return True
    if PROXY_COOKIES_DIR_RE.match(parts[0]):
        return True
    if lower_parts[0] == "src" and len(lower_parts) >= 2:
        if lower_parts[1] in PROXY_SRC_BLOAT_DIRS:
            return True
        if len(lower_parts) == 2 and lower_parts[1] in PROXY_SRC_BLOAT_FILES:
            return True
    base = lower_parts[-1]
    if base in {"pushed-session.json", PROXY_SYNC_STATE_FILE, ".env"}:
        return True
    if base.endswith((".exe", ".log", ".pyc", ".pyo", ".zip")):
        return True
    return False


def sanitize_proxy_env_text(text: str) -> str:
    """Đảm bảo mọi khóa cookie (`GEMINI_COOKIES`, ...) trong file mẫu luôn để trống."""
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        nl = ""
        if line.endswith("\r\n"):
            body, nl = line[:-2], "\r\n"
        elif line.endswith("\n"):
            body, nl = line[:-1], "\n"
        elif line.endswith("\r"):
            body, nl = line[:-1], "\r"
        else:
            body = line
        m = PROXY_COOKIE_KEYS_RE.match(body)
        if m:
            out_lines.append(m.group(1) + nl)
        else:
            out_lines.append(line)
    return "".join(out_lines)


def find_proxy_env_cookie_leaks(text: str) -> list[str]:
    """Kiểm tra xem nội dung file env có chứa giá trị cookie nhạy cảm hay không."""
    leaks: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = PROXY_COOKIE_KEYS_RE.match(line)
        if m and m.group(2).strip():
            key_name = m.group(1).strip().rstrip("=").strip()
            leaks.append(f"dong {lineno}: {key_name} khong de trong")
        elif PROXY_COOKIE_TOKEN_LEAK_RE.search(line):
            leaks.append(f"dong {lineno}: chua token cookie Google")
    return leaks


def _env_file_has_cookie(env_path: Path) -> bool:
    if not env_path.is_file():
        return False
    try:
        txt = env_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    return bool(find_proxy_env_cookie_leaks(txt))


def ensure_proxy_setup(
    root_dir: Path | str | None = None,
    *,
    cleanup_legacy: bool = True,
) -> dict:
    """Đảm bảo thư mục duy nhất `tools/gemini-web-proxy/` sẵn sàng hoạt động.

    1. Nếu máy người dùng vẫn còn dữ liệu cũ ở `work/gemini-web-proxy/` (từ bản `BUG-105`),
       tự động di trú 1 lần các file `proxy*.env` (giữ trọn cookie thật) và thư mục `cookies*/`
       sang `tools/gemini-web-proxy/`, tuyệt đối không ghi đè cookie đã có sẵn trong `tools/`.
       Sau khi xác nhận đã chép đủ dữ liệu và không có repo `work/gemini-web-proxy/src/.git`,
       dọn gọn thư mục `work/gemini-web-proxy/` trùng lặp (bỏ qua êm nếu đang bị khóa bởi Docker).
    2. Nếu chưa có `tools/gemini-web-proxy/proxy.env` nhưng có `proxy.env.example`, tự tạo
       `proxy.env` với `GEMINI_COOKIES=` để trống để người dùng điền cookie ngay.
    """
    empty_res = {
        "synced": False,
        "created_files": 0,
        "updated_files": 0,
        "removed_files": [],
        "created_env_files": [],
        "migrated_files": [],
        "legacy_removed": False,
    }
    root = Path(root_dir) if root_dir else Path.cwd()
    proxy_dir = root / PROXY_DIR_REL
    if not proxy_dir.is_dir():
        return empty_res

    migrated_files: list[str] = []
    created_env_files: list[str] = []
    legacy_removed = False

    legacy_dir = root / PROXY_LEGACY_WORK_REL
    if legacy_dir.is_dir():
        migration_ok = True
        # 1a. Di trú proxy*.env (không ghi đè file đã có cookie trong tools/)
        for entry in sorted(legacy_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and PROXY_ENV_FILE_RE.match(entry.name):
                dst_env = proxy_dir / entry.name
                need_copy = (not dst_env.exists()) or (
                    not _env_file_has_cookie(dst_env) and _env_file_has_cookie(entry)
                )
                if need_copy:
                    try:
                        dst_env.write_bytes(entry.read_bytes())
                        migrated_files.append(entry.name)
                    except OSError:
                        migration_ok = False

            # 1b. Di trú thư mục cookies*/ (chỉ chép file còn thiếu, không đè phiên mới hơn)
            elif entry.is_dir() and PROXY_COOKIES_DIR_RE.match(entry.name):
                dst_cdir = proxy_dir / entry.name
                try:
                    dst_cdir.mkdir(parents=True, exist_ok=True)
                    for cur_root, _dirs, files in os.walk(entry):
                        rel_sub = Path(cur_root).relative_to(entry)
                        for fname in sorted(files):
                            src_f = Path(cur_root) / fname
                            dst_f = dst_cdir / rel_sub / fname
                            if not dst_f.exists():
                                dst_f.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(src_f, dst_f)
                                migrated_files.append(f"{entry.name}/{(rel_sub / fname).as_posix()}".replace("/./", "/"))
                except OSError:
                    migration_ok = False

        # 1c. Dọn gọn thư mục trùng lặp cũ nếu đã an toàn và không phải repo dev có src/.git
        if cleanup_legacy and migration_ok and not (legacy_dir / "src" / ".git").exists():
            try:
                shutil.rmtree(legacy_dir)
                legacy_removed = not legacy_dir.exists()
            except OSError:
                legacy_removed = False

    # 2. Tự tạo proxy.env rỗng từ proxy.env.example nếu chưa có
    env_example = proxy_dir / PROXY_ENV_EXAMPLE_NAME
    env_main = proxy_dir / "proxy.env"
    if not env_main.exists() and env_example.is_file():
        try:
            raw = env_example.read_text(encoding="utf-8-sig", errors="replace")
            clean = sanitize_proxy_env_text(raw)
            env_main.write_text(clean, encoding="utf-8")
            created_env_files.append("proxy.env")
        except OSError:
            pass

    return {
        "synced": bool(migrated_files or created_env_files or legacy_removed),
        "created_files": len(created_env_files),
        "updated_files": len(migrated_files),
        "removed_files": [PROXY_LEGACY_WORK_REL] if legacy_removed else [],
        "created_env_files": created_env_files,
        "migrated_files": migrated_files,
        "legacy_removed": legacy_removed,
    }


def sync_gemini_web_proxy(
    root_dir: Path | str | None = None,
    *,
    force_update_code: bool = False,
) -> dict:
    """Wrapper tương thích ngược: chuẩn bị `tools/gemini-web-proxy/` và di trú dữ liệu cũ (nếu có)."""
    _ = force_update_code
    return ensure_proxy_setup(root_dir)
