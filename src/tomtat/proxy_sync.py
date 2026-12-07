"""Quản lý thư mục đơn nhất `tools/gemini-web-proxy` (khởi tạo `proxy.env`, di trú cookie cũ và kiểm tra chống lộ cookie).

Nguồn chân lý duy nhất dùng chung cho:
- `tomtat.updater` (bảo vệ `proxy*.env`/`cookies*/` khi cập nhật ZIP/Git, tạo `proxy.env` mẫu và di trú dữ liệu cũ từ `work/gemini-web-proxy`)
- `tomtat.web.app` & `setup.bat` (đảm bảo `tools/gemini-web-proxy/proxy.env` luôn sẵn sàng)
- `.agents/push_helper.py` & `.agents/verify_guard.py` (chặn tuyệt đối đưa `proxy*.env`, `cookies*/`, `.git` hay file rác lên GitHub)
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

PROXY_DIR_REL = "tools/gemini-web-proxy"
PROXY_TEMPLATE_REL = PROXY_DIR_REL  # tương thích ngược
PROXY_LEGACY_WORK_REL = "work/gemini-web-proxy"
PROXY_WORK_REL = PROXY_LEGACY_WORK_REL  # tương thích ngược
PROXY_ENV_EXAMPLE_NAME = "proxy.env.example"
PROXY_SYNC_STATE_FILE = ".template_sync_state.json"
PROXY_IMAGE_NAME = "gemini-web-to-api:10m"
PROXY_SRC_HASH_LABEL = "tomtat.proxy.src_sha256"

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
    """Trả về True cho `proxy.env`, `proxy2.env`..`proxy8.env` (không khớp `proxy.env.example`)."""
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


def _clean_proxy_dir_arg(raw: str | os.PathLike) -> Path:
    """Làm sạch đường dẫn `--proxy-dir` nhận từ Windows `.bat` (phòng trường hợp dính dấu ngoặc kép/dấu cách)."""
    txt = str(raw or "").strip().strip('"').strip()
    if txt and not txt.endswith(":\\") and not txt.endswith(":/"):
        txt = txt.rstrip("\\/")
    return Path(txt) if txt else Path.cwd()


def compute_proxy_src_fingerprint(src_dir: Path | str) -> str:
    """Tính dấu vân tay SHA-256 (16 ký tự hex) của toàn bộ mã nguồn `tools/gemini-web-proxy/src/`.

    Bất biến: chuẩn hóa CRLF -> LF với file văn bản/mã nguồn để tránh build lại giả giữa các máy,
    bỏ qua các thư mục tạm/cấm (`.git`, `.cookies`, `tmp`, `__pycache__`, `.pytest_cache`, `node_modules`).
    """
    base = Path(src_dir)
    if not base.is_dir():
        return ""
    skip_dirs = set(PROXY_SKIPPED_DIR_NAMES) | {"node_modules"}
    entries: list[tuple[str, Path]] = []
    for cur_root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d.lower() not in skip_dirs)
        rel_dir = Path(cur_root).relative_to(base)
        for fname in sorted(files):
            fpath = Path(cur_root) / fname
            rel_posix = (rel_dir / fname).as_posix()
            if rel_posix.startswith("./"):
                rel_posix = rel_posix[2:]
            entries.append((rel_posix, fpath))
    if not entries:
        return ""
    entries.sort(key=lambda item: item[0])
    h = hashlib.sha256()
    for rel_posix, fpath in entries:
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if b"\x00" not in raw:
            raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        h.update(f"F:{rel_posix}\n{len(raw)}\n".encode("utf-8"))
        h.update(raw)
        h.update(b"\n")
    return h.hexdigest()[:16]


_WIN_EXECUTABLE_EXTS = (".exe", ".com", ".cmd", ".bat")


def _is_posix_shebang_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def _is_valid_docker_executable_path(path: str | Path, *, is_windows: bool | None = None) -> bool:
    """Xác thực đường dẫn lệnh `docker` có thể chạy trực tiếp bằng `subprocess.run` (tránh WinError 193 trên Windows).

    Docker Desktop trên Windows luôn đặt song song 2 file trong `resources\\bin\\`:
    - `docker` (script shell `#!/usr/bin/env sh` không đuôi dành cho Git Bash/WSL — gây `[WinError 193]`)
    - `docker.exe` (file nhị phân Win32 thật)
    """
    if not path:
        return False
    p = Path(path)
    if not p.is_file():
        return False
    win = (os.name == "nt") if is_windows is None else bool(is_windows)
    if win:
        if p.suffix.lower() not in _WIN_EXECUTABLE_EXTS:
            return False
        if _is_posix_shebang_file(p):
            return False
    return True


def _is_winerror_193_or_enoexec(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) == 193 or getattr(exc, "errno", None) == errno.ENOEXEC


def iter_docker_executables() -> list[str]:
    """Liệt kê danh sách ứng viên lệnh `docker` hợp lệ theo thứ tự ưu tiên (loại sạch script không đuôi trên Windows)."""
    is_win = os.name == "nt"
    raw_candidates: list[str] = []

    if is_win:
        # 1. Ưu tiên tuyệt đối các đuôi thực thi Win32 qua shutil.which
        for name in ("docker.exe", "docker.com", "docker.cmd", "docker.bat"):
            found = shutil.which(name)
            if found:
                raw_candidates.append(found)

        # 2. Nếu shutil.which("docker") trả về script không đuôi (vd `...\resources\bin\docker` trên Python 3.11/3.12 cũ
        #    hoặc khi PATHEXT có mục rỗng), tự kiểm tra file anh em `docker.exe`/`.cmd`/`.bat` cùng thư mục!
        generic = shutil.which("docker")
        if generic:
            gp = Path(generic)
            if gp.suffix.lower() in _WIN_EXECUTABLE_EXTS:
                raw_candidates.append(str(gp))
            else:
                for ext in _WIN_EXECUTABLE_EXTS:
                    sib = gp.parent / f"{gp.name}{ext}"
                    if sib.is_file():
                        raw_candidates.append(str(sib))

        # 3. Quét trực tiếp từng thư mục trong PATH (miễn nhiễm khi biến PATHEXT trên máy bị hỏng/thiếu .EXE)
        for raw_dir in (os.environ.get("PATH") or "").split(os.pathsep):
            clean_dir = raw_dir.strip().strip('"')
            if not clean_dir:
                continue
            dpath = Path(clean_dir)
            if not dpath.is_dir():
                continue
            for ext in _WIN_EXECUTABLE_EXTS:
                cand = dpath / f"docker{ext}"
                if cand.is_file():
                    raw_candidates.append(str(cand))

        # 4. Các đường dẫn cài đặt Docker Desktop chuẩn trên Windows
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            r"C:\Program Files",
            os.environ.get("ProgramW6432", r"C:\Program Files"),
        ):
            if base:
                raw_candidates.append(str(Path(base) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"))
        local_app = os.environ.get("LocalAppData", "")
        if local_app:
            raw_candidates.append(str(Path(local_app) / "Programs" / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"))
    else:
        found = shutil.which("docker")
        if found:
            raw_candidates.append(found)
        for cand in ("/usr/local/bin/docker", "/usr/bin/docker"):
            raw_candidates.append(cand)

    deduped: list[str] = []
    seen: set[str] = set()
    for cand in raw_candidates:
        if not _is_valid_docker_executable_path(cand, is_windows=is_win):
            continue
        key = os.path.normcase(os.path.abspath(cand))
        if key not in seen:
            seen.add(key)
            deduped.append(cand)
    return deduped


def _find_docker_executable() -> str | None:
    cands = iter_docker_executables()
    return cands[0] if cands else None


find_docker_executable = _find_docker_executable


def _default_proxy_docker_runner(args: list[str], *, timeout_s: float = 25.0) -> tuple[int, str, str]:
    candidates = iter_docker_executables()
    if not candidates:
        return -1, "", "docker executable not found"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    last_err = "docker executable not found"
    for docker_exe in candidates:
        try:
            res = subprocess.run(
                [docker_exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                creationflags=creationflags,
            )
            return res.returncode, res.stdout or "", res.stderr or ""
        except OSError as exc:
            last_err = f"{docker_exe}: {exc}"
            if _is_winerror_193_or_enoexec(exc):
                continue
            return -1, "", last_err
        except Exception as exc:  # noqa: BLE001
            return -1, "", str(exc)
    return -1, "", last_err


def _is_docker_daemon_unreachable(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        needle in low
        for needle in (
            "cannot connect to the docker daemon",
            "error during connect",
            "pipe/docker",
            "is the docker daemon running",
            "docker desktop linux engine",
            "timed out",
        )
    )


def _parse_docker_image_inspect_output(raw_stdout: str) -> tuple[str, str]:
    """Phân tích đầu ra `docker image inspect` (ưu tiên JSON chuẩn; dự phòng dạng `Id|Label` cho test/mock cũ)."""
    text = (raw_stdout or "").strip()
    if not text:
        return "", ""
    try:
        parsed = json.loads(text)
        item = parsed[0] if isinstance(parsed, list) and parsed else (parsed if isinstance(parsed, dict) else {})
        if isinstance(item, dict):
            image_id = str(item.get("Id") or "").strip()
            cfg = item.get("Config")
            labels = cfg.get("Labels") if isinstance(cfg, dict) else None
            raw_lbl = str(labels.get(PROXY_SRC_HASH_LABEL) or "").strip() if isinstance(labels, dict) else ""
            if raw_lbl == "<no value>":
                raw_lbl = ""
            return image_id, raw_lbl
    except (ValueError, TypeError):
        pass

    first_line = text.splitlines()[0].strip()
    if "|" in first_line:
        parts = first_line.split("|", 1)
        image_id = parts[0].strip()
        raw_lbl = parts[1].strip()
        if raw_lbl == "<no value>":
            raw_lbl = ""
        return image_id, raw_lbl
    return first_line, ""


def inspect_proxy_docker_image_status(
    proxy_dir: Path | str,
    *,
    image_name: str = PROXY_IMAGE_NAME,
    docker_runner: Callable[..., tuple[int, str, str]] | None = None,
) -> dict:
    """Kiểm tra image Docker Proxy và các container đang chạy có còn khớp mã nguồn `src/` hay đã cũ (BUG-146 / BUG-149).

    Luôn dùng `docker image inspect <image>` trả JSON chuẩn (tránh lỗi Go template `map has no entry for key "Labels"`
    khi image chưa có nhãn), và luôn kiểm tra image kể cả khi thiếu `src/Dockerfile`.
    """
    pdir = _clean_proxy_dir_arg(proxy_dir)
    src_dir = pdir / "src"
    has_dockerfile = (src_dir / "Dockerfile").is_file()
    src_hash = compute_proxy_src_fingerprint(src_dir) if has_dockerfile else ""

    res = {
        "proxy_dir": str(pdir),
        "src_dir": str(src_dir),
        "src_hash": src_hash,
        "has_dockerfile": has_dockerfile,
        "docker_reachable": True,
        "docker_error": "",
        "image_exists": False,
        "image_id": "",
        "image_hash": "",
        "image_outdated": False,
        "stale_containers": [],
        "needs_rebuild": False,
        "needs_recreate": False,
    }

    runner = docker_runner or _default_proxy_docker_runner
    rc_img, out_img, err_img = runner(["image", "inspect", image_name], timeout_s=25.0)
    if (rc_img == -1 or (rc_img != 0 and _is_docker_daemon_unreachable(err_img))) and docker_runner is None:
        # Thử lại 1 lần nếu Docker Desktop trên Windows vừa bật xong bị trễ pipe tạm thời
        time.sleep(2.0)
        rc_img, out_img, err_img = runner(["image", "inspect", image_name], timeout_s=25.0)

    if rc_img == -1 or (rc_img != 0 and _is_docker_daemon_unreachable(err_img)):
        res["docker_reachable"] = False
        res["docker_error"] = (err_img or f"docker image inspect failed (rc={rc_img})").strip()
        return res

    if rc_img == 0:
        image_id, raw_lbl = _parse_docker_image_inspect_output(out_img)
        res["image_exists"] = True
        res["image_id"] = image_id
        res["image_hash"] = raw_lbl
        res["image_outdated"] = bool(src_hash) and (raw_lbl != src_hash)
    else:
        res["image_exists"] = False
        res["image_outdated"] = bool(src_hash)

    res["needs_rebuild"] = bool(res["image_outdated"])

    if not src_hash:
        return res

    # Kiểm tra container đang chạy có đang bám vào image ID cũ hơn image hiện tại không
    rc_ps, out_ps, _err_ps = runner(["ps", "-q", "--filter", "name=gemini-web-to-api"], timeout_s=15.0)
    cids = [ln.strip() for ln in (out_ps or "").splitlines() if ln.strip()] if rc_ps == 0 else []
    stale: list[str] = []
    if cids:
        rc_cin, out_cin, _err_cin = runner(["inspect", "-f", "{{.Name}}|{{.Image}}", *cids], timeout_s=15.0)
        if rc_cin == 0:
            for ln in (out_cin or "").splitlines():
                ln = ln.strip()
                if not ln or "|" not in ln:
                    continue
                cname, cimg = ln.split("|", 1)
                cname = cname.strip().lstrip("/")
                cimg = cimg.strip()
                if res["image_outdated"] or (res["image_id"] and cimg and cimg != res["image_id"]):
                    stale.append(cname)
    res["stale_containers"] = stale
    res["needs_recreate"] = bool(res["needs_rebuild"] or stale)
    return res


def cli_print_src_hash(argv: list[str] | None = None) -> int:
    """In mã băm 16 ký tự của `tools/gemini-web-proxy/src` cho `start_proxy.bat`."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--proxy-dir", default=".")
    ns, _ = parser.parse_known_args(argv)
    pdir = _clean_proxy_dir_arg(ns.proxy_dir)
    h = compute_proxy_src_fingerprint(pdir / "src")
    if h:
        print(h, flush=True)
    return 0


def cli_check_refresh(argv: list[str] | None = None) -> int:
    """Trả mã thoát 1 nếu image Docker Proxy hoặc container đang chạy đã cũ so với `src/`, 0 nếu đã khớp."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--proxy-dir", default=".")
    ns, _ = parser.parse_known_args(argv)
    st = inspect_proxy_docker_image_status(_clean_proxy_dir_arg(ns.proxy_dir))
    if not st["docker_reachable"]:
        return 0
    return 1 if st["needs_recreate"] else 0


def ensure_proxy_docker_image_built(
    proxy_dir: Path | str,
    *,
    image_name: str = PROXY_IMAGE_NAME,
    docker_runner: Callable[..., tuple[int, str, str]] | None = None,
    build_runner: Callable[[list[str]], int] | None = None,
) -> int:
    """Đảm bảo image Docker Proxy tồn tại và khớp mã băm nguồn `tools/gemini-web-proxy/src` (BUG-146 / BUG-149).

    Trả về 0 nếu image đã khớp hoặc build mới thành công; luôn in lý do chi tiết trước khi trả mã lỗi != 0.
    """
    pdir = _clean_proxy_dir_arg(proxy_dir)
    src_dir = pdir / "src"
    st = inspect_proxy_docker_image_status(pdir, image_name=image_name, docker_runner=docker_runner)
    if not st["docker_reachable"]:
        err_detail = st.get("docker_error") or "khong ket noi duoc Docker daemon"
        print(f"[LOI] Khong kiem tra duoc image Docker {image_name}: {err_detail}", flush=True)
        return 1
    if not st["has_dockerfile"]:
        if st["image_exists"]:
            print(
                f"[CANH BAO] Khong tim thay Dockerfile tai '{src_dir / 'Dockerfile'}'. "
                f"Se dung tam image Docker co san {image_name}.",
                flush=True,
            )
            return 0
        print(
            f"[LOI] Khong tim thay Dockerfile tai '{src_dir / 'Dockerfile'}' "
            f"va chua co san image Docker {image_name}.",
            flush=True,
        )
        return 1
    if not st["needs_rebuild"]:
        return 0

    src_hash = st["src_hash"]
    if st["image_exists"]:
        old_lbl = st["image_hash"] or "ban cu (chua gan nhan)"
        print(
            f"[CAP NHAT PROXY] Phat hien ma nguon Go Proxy thay doi "
            f"(image: {old_lbl} -> src: {src_hash}).",
            flush=True,
        )
        print(f"Dang tu dong build lai image Docker {image_name} tu {src_dir} ...", flush=True)
    else:
        print(f"Chua thay image {image_name}, dang build tu {src_dir} ...", flush=True)

    cmd = ["build"]
    if src_hash:
        cmd.extend(["--label", f"{PROXY_SRC_HASH_LABEL}={src_hash}"])
    cmd.extend(["-t", image_name, str(src_dir)])

    if build_runner is not None:
        rc = int(build_runner(cmd))
    else:
        candidates = iter_docker_executables()
        if not candidates:
            print("[LOI] Khong tim thay lenh docker.exe hop le.", flush=True)
            return 1
        rc = 1
        last_exc: Exception | None = None
        last_exe = candidates[0]
        for docker_exe in candidates:
            last_exe = docker_exe
            try:
                res = subprocess.run([docker_exe, *cmd])
                rc = int(res.returncode)
                last_exc = None
                break
            except OSError as exc:
                last_exc = exc
                if _is_winerror_193_or_enoexec(exc):
                    continue
                break
        if last_exc is not None:
            print(f"[LOI] Khong chay duoc lenh 'docker build' ({last_exe}): {last_exc}", flush=True)
            return 1

    if rc != 0:
        print(f"[LOI] Lenh 'docker build' that bai (ma loi {rc}).", flush=True)
    return rc


def cli_ensure_image_built(argv: list[str] | None = None) -> int:
    """Entry CLI cho `start_proxy.bat`: tự build/build lại image nếu thiếu hoặc `src/` đổi."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--proxy-dir", default=".")
    ns, _ = parser.parse_known_args(argv)
    return ensure_proxy_docker_image_built(_clean_proxy_dir_arg(ns.proxy_dir))
