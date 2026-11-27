"""Ho tro kiem tra an toan file stage va tao commit message cho day_cap_nhat.bat."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_EXACT_NAMES = frozenset({
    "api_keys.txt",
    ".env",
    "config.local.yaml",
    "quota_exhausted.json",
    ".startup_update_cache.json",
    ".updater_manifest.json",
    ".template_sync_state.json",
    "pushed-session.json",
    "baocao.xlsx",
})

ALLOWED_WORK_ENTRIES = frozenset({
    "work/learned_memory.json",
    "work/.gitkeep",
    "input/.gitkeep",
    "output/.gitkeep",
})

FORBIDDEN_PREFIXES = (
    "input/",
    "output/",
    "work/",
    ".venv/",
    ".pytest_cache/",
)

FORBIDDEN_SUFFIXES = (".zip", ".pyc", ".pyo")

PROXY_TEMPLATE_REL = "tools/gemini-web-proxy"
PROXY_WORK_REL = "work/gemini-web-proxy"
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

BUG_HEADER_ADD_RE = re.compile(r"^\+###\s+(BUG-\d+)\s*:\s*(.+)$")
BUG_HEADER_DEL_RE = re.compile(r"^-###\s+(BUG-\d+)\s*:\s*(.+)$")


def ascii_fold(text: str) -> str:
    """Chuyen chuoi tieng Viet co dau thanh ASCII sach tren 1 dong."""
    replaced = str(text or "").replace("đ", "d").replace("Đ", "D")
    norm = unicodedata.normalize("NFKD", replaced)
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    ascii_only = stripped.encode("ascii", errors="ignore").decode("ascii")
    return " ".join(ascii_only.split())


def sanitize_proxy_env_text(text: str) -> str:
    """Xoa sach gia tri cookie (GEMINI_COOKIES, ...) trong noi dung file proxy*.env."""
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
    """Kiem tra xem file proxy*.env co con sot gia tri cookie nhay cam hay khong."""
    leaks: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = PROXY_COOKIE_KEYS_RE.match(line)
        if m and m.group(2).strip():
            key_name = m.group(1).strip().rstrip("=").strip()
            leaks.append(f"dong {lineno}: {key_name} khong de trong")
        elif PROXY_COOKIE_TOKEN_LEAK_RE.search(line):
            leaks.append(f"dong {lineno}: chua token cookie Google")
    return leaks


def _is_skipped_proxy_rel(norm_rel: str) -> bool:
    parts = [p for p in norm_rel.split("/") if p]
    if not parts:
        return True
    lower_parts = [p.lower() for p in parts]
    if any(p in {".git", "__pycache__", ".cookies", "tmp", ".pytest_cache"} for p in lower_parts):
        return True
    if PROXY_COOKIES_DIR_RE.match(parts[0]):
        return True
    base = lower_parts[-1]
    if base in {"pushed-session.json", ".template_sync_state.json", ".env"}:
        return True
    if base.endswith((".exe", ".log", ".pyc", ".pyo", ".zip")):
        return True
    return False


def sync_proxy_template(root: Path) -> dict:
    """Dong bo sach work/gemini-web-proxy -> tools/gemini-web-proxy (xoa rong cookie, bo cookies*/ va .git)."""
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
        dirs[:] = sorted(
            d
            for d in dirs
            if d.lower() not in {".git", "__pycache__", ".cookies", "tmp", ".pytest_cache"}
            and not (is_top and PROXY_COOKIES_DIR_RE.match(d))
        )
        for fname in sorted(files):
            rel = fname if is_top else f"{rel_dir}/{fname}"
            if _is_skipped_proxy_rel(rel):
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


def is_forbidden_staged_path(rel_path: str) -> str | None:
    """Tra ve ly do neu duong dan dang stage la file bi mat hoac du lieu ca nhan."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return None
    low = norm.lower()
    basename = low.rsplit("/", 1)[-1]

    if basename in FORBIDDEN_EXACT_NAMES:
        return "file bi mat / du lieu cuc bo"
    if basename.startswith("~$"):
        return "file tam cua Microsoft Word"
    if low in ALLOWED_WORK_ENTRIES:
        return None
    if low.startswith(FORBIDDEN_PREFIXES) or "/__pycache__/" in f"/{low}":
        return "thu muc du lieu ca nhan / moi truong / cache tam"
    if low.startswith(f"{PROXY_TEMPLATE_REL}/"):
        sub = norm[len(PROXY_TEMPLATE_REL) + 1 :]
        if _is_skipped_proxy_rel(sub):
            return "file/thu muc bi cam trong khuon mau gemini-web-proxy (cookies/.git/binary)"
    if low.endswith(FORBIDDEN_SUFFIXES):
        return "file nen / bytecode tam"
    return None


def _run_git(root: Path, args: list[str]) -> str:
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(root),
        timeout=15,
    )
    if res.returncode != 0:
        return ""
    return res.stdout


def get_staged_files(root: Path) -> list[str]:
    """Lay danh sach file da stage trong Git index."""
    out = _run_git(root, ["diff", "--cached", "--name-only"])
    return [ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()]


def check_staged(root: Path) -> tuple[bool, list[tuple[str, str]]]:
    """Kiem tra toan bo file dang stage, tra ve (an_toan, danh_sach_vi_pham)."""
    bad: list[tuple[str, str]] = []
    staged_all = get_staged_files(root)
    staged_acmr = set(
        ln.strip().replace("\\", "/")
        for ln in _run_git(root, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"]).splitlines()
        if ln.strip()
    )
    for path in staged_all:
        reason = is_forbidden_staged_path(path)
        if reason:
            bad.append((path, reason))
            continue
        low = path.lower()
        basename = low.rsplit("/", 1)[-1]
        if path in staged_acmr and PROXY_ENV_FILE_RE.match(basename):
            staged_content = _run_git(root, ["show", f":{path}"])
            leaks = find_proxy_env_cookie_leaks(staged_content)
            if leaks:
                bad.append((path, f"file proxy*.env dang chua cookie ({'; '.join(leaks[:3])})"))
    return len(bad) == 0, bad


def extract_added_bugs(root: Path) -> list[tuple[str, str]]:
    """Tim cac muc ### BUG-XXX moi duoc them trong docs/KNOWN_BUGS.md dang stage."""
    diff_txt = _run_git(root, ["diff", "--cached", "-U0", "--", "docs/KNOWN_BUGS.md"])
    if not diff_txt:
        return []
    removed_ids: set[str] = set()
    added: list[tuple[str, str]] = []
    for line in diff_txt.splitlines():
        if line.startswith("---"):
            continue
        m_del = BUG_HEADER_DEL_RE.match(line)
        if m_del:
            removed_ids.add(m_del.group(1).strip())
            continue
        if line.startswith("+++"):
            continue
        m_add = BUG_HEADER_ADD_RE.match(line)
        if m_add:
            bug_id = m_add.group(1).strip()
            title = ascii_fold(m_add.group(2).strip().replace("`", ""))
            added.append((bug_id, title))
    return [(bid, t) for bid, t in added if bid not in removed_ids]


def _read_learned_count(root: Path) -> int | None:
    mem_path = root / "work" / "learned_memory.json"
    if not mem_path.exists():
        return None
    try:
        data = json.loads(mem_path.read_text(encoding="utf-8-sig"))
        val = data.get("total_approved_learned")
        return int(val) if val is not None else None
    except Exception:
        return None


def _summarize_areas(staged: list[str]) -> list[str]:
    rules: list[tuple[callable, str]] = [
        (lambda p: p == "config.yaml" or p.endswith("/config.py"), "cau hinh"),
        (lambda p: p.startswith("prompts/") or p.endswith("/prompts.py"), "prompts"),
        (lambda p: p.startswith("src/tomtat/llm/"), "LLM"),
        (lambda p: p.startswith("src/tomtat/web/"), "giao dien web"),
        (lambda p: p.startswith("src/tomtat/checks/"), "kiem tra"),
        (lambda p: p.endswith("/updater.py") or p.endswith(".bat"), "cap nhat/script"),
        (lambda p: p.startswith("src/tomtat/"), "xu ly"),
        (lambda p: p.startswith("tools/gemini-web-proxy/"), "proxy web"),
        (lambda p: p.startswith("tests/"), "tests"),
        (lambda p: p.startswith("docs/"), "tai lieu"),
        (lambda p: p == "work/learned_memory.json", "bo nho hoc tap"),
    ]
    areas: list[str] = []
    for path in staged:
        low = path.lower()
        for pred, label in rules:
            if pred(low):
                if label not in areas:
                    areas.append(label)
                break
    return areas


def _truncate(text: str, limit: int = 115) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def build_commit_message(root: Path, *, now: datetime | None = None) -> str:
    """Tao thong diep commit ngan gon, ro rang cho nguoi dung xem tren banner cap nhat."""
    staged = get_staged_files(root)
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    if not staged:
        return f"Cap nhat cong cu TomTatBienSoan ({ts})"

    new_bugs = extract_added_bugs(root)
    has_memory = "work/learned_memory.json" in staged
    learned_count = _read_learned_count(root) if has_memory else None

    if new_bugs:
        if len(new_bugs) == 1:
            bug_id, title = new_bugs[0]
            msg = f"Cap nhat ({bug_id}): {title}"
            if has_memory and len(staged) > 1 and len(msg) <= 95:
                msg += " (+ learned_memory)"
            return _truncate(msg, 118)
        ids = ", ".join(bid for bid, _ in new_bugs)
        last_title = new_bugs[-1][1]
        return _truncate(f"Cap nhat ({ids}): {last_title}", 118)

    if staged == ["work/learned_memory.json"]:
        count_txt = f" ({learned_count} bai)" if learned_count is not None else ""
        return f"Cap nhat bo nho hoc tap{count_txt} ({ts})"

    areas = _summarize_areas(staged)
    if areas:
        area_txt = ", ".join(areas[:4])
        if len(areas) > 4:
            area_txt += ", ..."
        return _truncate(f"Cap nhat cong cu ({area_txt}) - {ts}", 118)

    return f"Cap nhat cong cu TomTatBienSoan ({ts})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Helper cho day_cap_nhat.bat")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check-staged", help="Kiem tra khong lo file nhay cam")
    p_chk.add_argument("--root", default=str(ROOT))

    p_sync = sub.add_parser("sync-proxy-template", help="Dong bo khuon mau tools/gemini-web-proxy (xoa rong cookie)")
    p_sync.add_argument("--root", default=str(ROOT))

    p_msg = sub.add_parser("commit-message", help="Sinh commit message tu thay doi dang stage")
    p_msg.add_argument("--root", default=str(ROOT))
    p_msg.add_argument("--output", required=True)

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    if args.cmd == "check-staged":
        ok, bad = check_staged(root)
        if not ok:
            print("[CANH BAO BAO MAT] Phat hien file bi cam trong danh sach stage:")
            for path, reason in bad:
                print(f" - {path} ({reason})")
            return 1
        return 0

    if args.cmd == "sync-proxy-template":
        res = sync_proxy_template(root)
        if res["synced"]:
            print(
                f"Da dong bo tools/gemini-web-proxy ({res['copied']} moi, "
                f"{res['updated']} cap nhat, {res['removed']} don cu; "
                f"lam sach cookie: {', '.join(res['sanitized_envs']) or 'none'})."
            )
        return 0

    if args.cmd == "commit-message":
        msg = build_commit_message(root)
        out_path = Path(args.output)
        out_path.write_text(msg + "\n", encoding="utf-8")
        print(msg)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
