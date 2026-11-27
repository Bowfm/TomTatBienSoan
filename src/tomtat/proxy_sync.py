"""Đồng bộ khuôn mẫu `tools/gemini-web-proxy` <-> `work/gemini-web-proxy` an toàn tuyệt đối.

Nguồn chân lý duy nhất dùng chung cho:
- `tomtat.updater` (đồng bộ template -> work khi cài/cập nhật/khởi động web)
- `.agents/push_helper.py` (đồng bộ work -> template sạch trước khi push GitHub)
- `.agents/verify_guard.py` (kiểm tra chống lộ cookie & file rác)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

PROXY_TEMPLATE_REL = "tools/gemini-web-proxy"
PROXY_WORK_REL = "work/gemini-web-proxy"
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
    return "/" not in norm_rel and bool(PROXY_ENV_FILE_RE.match(norm_rel))


def is_skipped_proxy_rel(norm_rel: str) -> bool:
    """Trả về True nếu đường dẫn tương đối trong proxy là runtime/secret hoặc rác upstream không cần đồng bộ."""
    parts = [p for p in norm_rel.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    lower_parts = [p.lower() for p in parts]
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
    """Đảm bảo mọi khóa cookie (GEMINI_COOKIES, ...) trong file proxy*.env luôn để trống."""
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
    """Kiểm tra xem nội dung file proxy*.env có còn sót giá trị cookie nhạy cảm hay không."""
    leaks: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = PROXY_COOKIE_KEYS_RE.match(line)
        if m and m.group(2).strip():
            key_name = m.group(1).strip().rstrip("=").strip()
            leaks.append(f"dong {lineno}: {key_name} khong de trong")
        elif PROXY_COOKIE_TOKEN_LEAK_RE.search(line):
            leaks.append(f"dong {lineno}: chua token cookie Google")
    return leaks


def _prune_walk_dirs(rel_dir: str, dirs: list[str]) -> list[str]:
    is_top = rel_dir == "."
    is_src = rel_dir.lower() == "src"
    kept: list[str] = []
    for d in sorted(dirs):
        dl = d.lower()
        if dl in PROXY_SKIPPED_DIR_NAMES:
            continue
        if is_top and PROXY_COOKIES_DIR_RE.match(d):
            continue
        if is_src and dl in PROXY_SRC_BLOAT_DIRS:
            continue
        kept.append(d)
    return kept


def iter_proxy_template_files(src_dir: Path) -> list[tuple[str, Path, int, int]]:
    items: list[tuple[str, Path, int, int]] = []
    for cur_root, dirs, files in os.walk(src_dir):
        rel_dir = Path(cur_root).relative_to(src_dir).as_posix()
        is_top = rel_dir == "."
        dirs[:] = _prune_walk_dirs(rel_dir, dirs)
        for fname in sorted(files):
            rel = fname if is_top else f"{rel_dir}/{fname}"
            if is_skipped_proxy_rel(rel):
                continue
            fpath = Path(cur_root) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            items.append((rel, fpath, st.st_size, st.st_mtime_ns))
    items.sort(key=lambda x: x[0])
    return items


def _read_proxy_sync_state(dst_dir: Path) -> dict:
    sf = dst_dir / PROXY_SYNC_STATE_FILE
    if not sf.exists():
        return {}
    try:
        data = json.loads(sf.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_proxy_sync_state(dst_dir: Path, payload: dict) -> None:
    try:
        sf = dst_dir / PROXY_SYNC_STATE_FILE
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def sync_gemini_web_proxy(
    root_dir: Path | str | None = None,
    *,
    force_update_code: bool = False,
) -> dict:
    """Đồng bộ thư mục `work/gemini-web-proxy` từ khuôn mẫu `tools/gemini-web-proxy`.

    - Luôn tạo thư mục `work/gemini-web-proxy/` cùng mã nguồn, script, extension và các file
      `proxy*.env` (với `GEMINI_COOKIES=` để trống) nếu máy người dùng chưa có.
    - Tuyệt đối KHÔNG BAO GIỜ ghi đè các file `proxy*.env` đã tồn tại (bảo toàn 100% cookie
      của người dùng), KHÔNG đụng thư mục `cookies*`, và KHÔNG ghi đè `src/` nếu máy cục bộ
      đang phát triển trực tiếp bằng repo `.git` bên trong `work/gemini-web-proxy/src/.git`.
    """
    empty_res = {
        "synced": False,
        "created_files": 0,
        "updated_files": 0,
        "removed_files": [],
        "created_env_files": [],
    }
    root = Path(root_dir) if root_dir else Path.cwd()
    src_dir = root / PROXY_TEMPLATE_REL
    if not src_dir.is_dir():
        return empty_res

    items = iter_proxy_template_files(src_dir)
    if not items:
        return empty_res

    dst_dir = root / PROXY_WORK_REL
    dst_existed = dst_dir.is_dir()
    prev_state = _read_proxy_sync_state(dst_dir) if dst_existed else {}

    stat_hasher = hashlib.sha256()
    for rel, _fpath, fsize, fmtime in items:
        stat_hasher.update(f"{rel}|{fsize}|{fmtime}\n".encode("utf-8"))
    stat_sig = stat_hasher.hexdigest()

    if not force_update_code and dst_existed and prev_state.get("stat_sig") == stat_sig:
        return empty_res

    content_hasher = hashlib.sha256()
    prepared: list[tuple[str, bytes, bool]] = []
    for rel, fpath, _fsize, _fmtime in items:
        is_env = is_proxy_env_rel(rel)
        try:
            raw_bytes = fpath.read_bytes()
        except OSError:
            continue
        if is_env:
            clean_text = sanitize_proxy_env_text(raw_bytes.decode("utf-8-sig", errors="replace"))
            data_bytes = clean_text.encode("utf-8")
        else:
            data_bytes = raw_bytes
        file_sha = hashlib.sha256(data_bytes).hexdigest()
        content_hasher.update(f"{rel}|{file_sha}\n".encode("utf-8"))
        prepared.append((rel, data_bytes, is_env))

    if not prepared:
        return empty_res

    template_digest = content_hasher.hexdigest()
    has_prev_state = bool(prev_state.get("template_digest"))
    template_changed = has_prev_state and prev_state.get("template_digest") != template_digest
    allow_overwrite_code = (not dst_existed) or force_update_code or template_changed

    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()
    dst_has_src_git = (dst_dir / "src" / ".git").exists()

    created_files = 0
    updated_files = 0
    created_env_files: list[str] = []
    managed_code_rels: set[str] = set()

    for norm_rel, data_bytes, is_env in prepared:
        dest_path = (dst_dir / norm_rel).resolve()
        if not dest_path.is_relative_to(dst_resolved):
            continue

        if is_env:
            # Tuyệt đối không ghi đè proxy*.env đã tồn tại để giữ nguyên cookie người dùng
            if not dest_path.exists():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes(data_bytes)
                created_files += 1
                created_env_files.append(norm_rel)
            continue

        managed_code_rels.add(norm_rel)
        if dst_has_src_git and (norm_rel == "src" or norm_rel.startswith("src/")):
            continue

        if not dest_path.exists():
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(data_bytes)
            created_files += 1
        elif allow_overwrite_code:
            try:
                old_bytes = dest_path.read_bytes()
            except OSError:
                old_bytes = None
            if old_bytes != data_bytes:
                dest_path.write_bytes(data_bytes)
                updated_files += 1

    removed_files: list[str] = []
    prev_managed = prev_state.get("managed_files")
    if allow_overwrite_code and isinstance(prev_managed, list):
        for raw_old in prev_managed:
            old_rel = str(raw_old or "").replace("\\", "/").lstrip("/")
            if not old_rel or old_rel in managed_code_rels:
                continue
            if is_proxy_env_rel(old_rel) or is_skipped_proxy_rel(old_rel):
                continue
            if dst_has_src_git and (old_rel == "src" or old_rel.startswith("src/")):
                continue
            old_path = (dst_dir / old_rel).resolve()
            if not old_path.is_relative_to(dst_resolved) or not old_path.is_file():
                continue
            try:
                old_path.unlink()
                removed_files.append(old_rel)
                parent = old_path.parent
                while parent != dst_resolved:
                    try:
                        parent.rmdir()
                        parent = parent.parent
                    except OSError:
                        break
            except Exception:
                pass

    _write_proxy_sync_state(
        dst_dir,
        {
            "template_digest": template_digest,
            "stat_sig": stat_sig,
            "managed_files": sorted(managed_code_rels),
        },
    )

    return {
        "synced": bool(created_files or updated_files or removed_files),
        "created_files": created_files,
        "updated_files": updated_files,
        "removed_files": removed_files,
        "created_env_files": created_env_files,
    }


def sync_proxy_template_from_work(root: Path) -> dict:
    """Đồng bộ sạch `work/gemini-web-proxy` -> `tools/gemini-web-proxy` (xóa rỗng cookie, bỏ cookies*/.git/rác)."""
    src_dir = root / PROXY_WORK_REL
    dst_dir = root / PROXY_TEMPLATE_REL
    if not src_dir.is_dir():
        return {"synced": False, "copied": 0, "updated": 0, "removed": 0, "sanitized_envs": []}

    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()
    seen_rels: set[str] = set()
    copied = 0
    updated = 0
    sanitized_envs: list[str] = []

    for cur_root, dirs, files in os.walk(src_dir):
        rel_dir = Path(cur_root).relative_to(src_dir).as_posix()
        is_top = rel_dir == "."
        dirs[:] = _prune_walk_dirs(rel_dir, dirs)
        for fname in sorted(files):
            rel = fname if is_top else f"{rel_dir}/{fname}"
            if is_skipped_proxy_rel(rel):
                continue
            src_file = Path(cur_root) / fname
            dest_file = (dst_dir / rel).resolve()
            if not dest_file.is_relative_to(dst_resolved):
                continue
            seen_rels.add(rel)

            is_env = is_top and bool(PROXY_ENV_FILE_RE.match(fname))
            if is_env:
                raw_text = src_file.read_text(encoding="utf-8-sig", errors="replace")
                clean_text = sanitize_proxy_env_text(raw_text)
                leaks = find_proxy_env_cookie_leaks(clean_text)
                if leaks:
                    raise RuntimeError(f"Khong the lam sach cookie trong {rel}: {'; '.join(leaks)}")
                new_bytes = clean_text.encode("utf-8")
                sanitized_envs.append(rel)
            else:
                new_bytes = src_file.read_bytes()

            if not dest_file.exists():
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                dest_file.write_bytes(new_bytes)
                copied += 1
            elif dest_file.read_bytes() != new_bytes:
                dest_file.write_bytes(new_bytes)
                updated += 1

    removed = 0
    for cur_root, dirs, files in os.walk(dst_dir, topdown=False):
        rel_dir = Path(cur_root).relative_to(dst_dir).as_posix()
        is_top = rel_dir == "."
        for fname in files:
            rel = fname if is_top else f"{rel_dir}/{fname}"
            if rel not in seen_rels:
                fpath = Path(cur_root) / fname
                try:
                    fpath.unlink()
                    removed += 1
                except OSError:
                    pass
        if not is_top:
            try:
                Path(cur_root).rmdir()
            except OSError:
                pass

    return {
        "synced": bool(copied or updated or removed),
        "copied": copied,
        "updated": updated,
        "removed": removed,
        "sanitized_envs": sorted(sanitized_envs),
    }
