"""Fast static & invariant guard for TomTatBienSoan (<1s).

Runs automatically via the global Regression Guard Stop hook whenever code is modified,
and can be invoked directly with:
    .venv\\Scripts\\python.exe .agents\\verify_guard.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

IMPORT_RE = re.compile(
    r"import\s+\{([^}]+)\}\s+from\s+['\"](\.[^'\"]+)['\"]\s*;",
    re.MULTILINE,
)
REEXPORT_RE = re.compile(
    r"export\s+\{([^}]+)\}\s+from\s+['\"](\.[^'\"]+)['\"]\s*;",
    re.MULTILINE,
)
EXPORT_RE = re.compile(
    r"export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
)
CSS_IMPORT_RE = re.compile(r"@import\s+url\(['\"](\.[^'\"]+)['\"]\)\s*;")


def check_python_compile() -> list[str]:
    errors: list[str] = []
    for base in (ROOT / "src", ROOT / "tests", ROOT / "scripts", ROOT / ".agents"):
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            try:
                py_compile.compile(str(py_file), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"Python syntax error in {py_file.relative_to(ROOT)}: {exc.msg}")
    return errors


def check_config() -> list[str]:
    errors: list[str] = []
    sys.path.insert(0, str(ROOT / "src"))
    try:
        from tomtat.config import load_config

        cfg = load_config(root=ROOT)
        errs = cfg.validate(raise_on_error=False)
        errors.extend(f"config.yaml: {e}" for e in errs)

        g = cfg.get("gemini") or {}
        chain = [g.get("model")] + list(g.get("fallback_models") or [])
        for m in (g.get("model_by_step") or {}).values():
            chain.append(m)
        for fb_list in (g.get("fallback_models_by_step") or {}).values():
            if isinstance(fb_list, (list, tuple)):
                chain.extend(fb_list)
        banned_prefixes = ("gemini-2.5", "gemini-3.7", "gemini-3.5-pro")
        for m in chain:
            if not m:
                continue
            for pref in banned_prefixes:
                if str(m).startswith(pref):
                    errors.append(f"config.yaml contains deprecated/invalid model '{m}'")
    except Exception as exc:
        errors.append(f"Failed to validate config.yaml: {exc}")
    return errors


def check_frontend_js() -> list[str]:
    errors: list[str] = []
    static_dir = ROOT / "src" / "tomtat" / "web" / "static"
    if not static_dir.exists():
        return errors

    js_files = sorted(static_dir.rglob("*.js"))
    node_exe = shutil.which("node")
    if node_exe and js_files:
        def _check_one_js(js_file: Path) -> str | None:
            res = subprocess.run(
                [node_exe, "--check", str(js_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if res.returncode != 0:
                msg = (res.stderr or res.stdout or "").strip()
                return f"JS syntax error in {js_file.relative_to(ROOT)}: {msg}"
            return None

        with ThreadPoolExecutor(max_workers=min(8, len(js_files))) as pool:
            for err in pool.map(_check_one_js, js_files):
                if err:
                    errors.append(err)

    exports_by_file: dict[Path, set[str]] = {}
    for js_file in js_files:
        text = js_file.read_text(encoding="utf-8")
        syms = set(EXPORT_RE.findall(text))
        for names_raw, _rel_target in REEXPORT_RE.findall(text):
            for item in names_raw.split(","):
                item = item.strip()
                if not item:
                    continue
                parts = item.split(" as ")
                syms.add(parts[-1].strip())
        exports_by_file[js_file.resolve()] = syms

    for js_file in js_files:
        text = js_file.read_text(encoding="utf-8")
        for kind_lbl, pat in (("import", IMPORT_RE), ("re-export", REEXPORT_RE)):
            for names_raw, rel_target in pat.findall(text):
                target = (js_file.parent / rel_target).resolve()
                if not target.exists():
                    errors.append(
                        f"Broken JS {kind_lbl} in {js_file.relative_to(ROOT)}: '{rel_target}' does not exist"
                    )
                    continue
                target_exports = exports_by_file.get(target, set())
                for item in names_raw.split(","):
                    item = item.strip()
                    if not item:
                        continue
                    orig_name = item.split(" as ")[0].strip()
                    if orig_name not in target_exports:
                        errors.append(
                            f"Missing JS export '{orig_name}' ({kind_lbl}) in {js_file.relative_to(ROOT)} from '{rel_target}'"
                        )

    app_css = static_dir / "app.css"
    if app_css.exists():
        css_txt = app_css.read_text(encoding="utf-8")
        for rel_css in CSS_IMPORT_RE.findall(css_txt):
            if not (app_css.parent / rel_css).resolve().exists():
                errors.append(f"app.css references missing stylesheet '{rel_css}'")

    index_html = ROOT / "src" / "tomtat" / "web" / "templates" / "index.html"
    if index_html.exists():
        html = index_html.read_text(encoding="utf-8")
        for match in re.findall(r'(?:src|href)="/static/([^"?]+)', html):
            if not (static_dir / match).exists():
                errors.append(f"index.html references missing static file '/static/{match}'")

    return errors


def check_guard_files() -> list[str]:
    errors: list[str] = []
    for rel in ("docs/KNOWN_BUGS.md", "AGENTS.md"):
        if not (ROOT / rel).exists():
            errors.append(f"Missing required regression-guard file: {rel}")
    reg_dir = ROOT / "tests" / "regressions"
    if not reg_dir.is_dir() or not list(reg_dir.glob("test_*.py")):
        errors.append("Missing required regression test suite directory: tests/regressions/test_*.py")
    return errors


def check_proxy_templates() -> list[str]:
    """Ensure tools/gemini-web-proxy keeps a clean tracked template and never leaks cookies into Git."""
    errors: list[str] = []
    tpl_dir = ROOT / "tools" / "gemini-web-proxy"
    if not tpl_dir.is_dir():
        return errors

    cookie_key_re = re.compile(
        r"^\s*(?:export\s+)?(?:GEMINI_COOKIES|GEMINI_SECURE_1PSID|GEMINI_SECURE_1PSIDTS)\s*=(.*)$",
        re.IGNORECASE,
    )
    cookie_token_re = re.compile(
        r"(?:__Secure-1PSID|__Secure-1PSIDTS|__Secure-1PSIDCC|__Secure-3PSID|SAPISID|APISID|HSID|SSID)\s*=\s*[^\s;\"']+",
        re.IGNORECASE,
    )
    proxy_env_re = re.compile(r"^proxy\d*\.env$", re.IGNORECASE)
    cookies_dir_re = re.compile(r"^cookies\d*$", re.IGNORECASE)

    for required in (
        "start_proxy.bat",
        "khoi_dong_all.bat",
        "proxy.env.example",
        "cookie-sync-extension/manifest.json",
        "src/Dockerfile",
    ):
        if not (tpl_dir / required).exists():
            errors.append(f"tools/gemini-web-proxy missing required file: {required}")

    if (tpl_dir / "src" / ".git").exists():
        errors.append("Forbidden nested .git directory inside tools/gemini-web-proxy/src")

    for bloat in ("assets", "examples", "docs", ".github", "README.md", "taskfile.yml", ".air.toml"):
        if (tpl_dir / "src" / bloat).exists():
            errors.append(f"Forbidden upstream bloat inside tools/gemini-web-proxy/src/{bloat}")

    # Kiểm tra file mẫu proxy.env.example luôn để trống cookie
    env_example = tpl_dir / "proxy.env.example"
    if env_example.is_file():
        text = env_example.read_text(encoding="utf-8-sig", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            m = cookie_key_re.match(line)
            if m and m.group(1).strip():
                errors.append(
                    f"Cookie value MUST be empty in {env_example.relative_to(ROOT)} (line {lineno})"
                )
            elif cookie_token_re.search(line):
                errors.append(
                    f"Detected Google cookie token in {env_example.relative_to(ROOT)} (line {lineno})"
                )

    # Kiểm tra .gitignore bảo vệ tuyệt đối proxy*.env và cookies*/ trong tools/gemini-web-proxy/
    gi_path = ROOT / ".gitignore"
    if gi_path.is_file():
        gi_lines = {ln.strip() for ln in gi_path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()}
        for required_gi in ("tools/gemini-web-proxy/proxy*.env", "tools/gemini-web-proxy/cookies*/"):
            if required_gi not in gi_lines:
                errors.append(f".gitignore missing required proxy protection rule: '{required_gi}'")

    # Kiểm tra Git không bao giờ track/stage proxy*.env, cookies*/, pushed-session.json trong tools/gemini-web-proxy/
    if (ROOT / ".git").exists() and shutil.which("git"):
        res = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files", "--", "tools/gemini-web-proxy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT),
            timeout=10,
        )
        if res.returncode == 0:
            prefix = "tools/gemini-web-proxy/"
            for rel in res.stdout.splitlines():
                norm = rel.strip().replace("\\", "/")
                if not norm.lower().startswith(prefix):
                    continue
                sub = norm[len(prefix) :]
                parts = [p for p in sub.split("/") if p]
                if not parts:
                    continue
                if len(parts) == 1 and proxy_env_re.match(parts[0]):
                    errors.append(f"Forbidden tracked proxy env file in Git: {norm}")
                elif cookies_dir_re.match(parts[0]):
                    errors.append(f"Forbidden tracked proxy cookie dir in Git: {norm}")
                elif parts[-1].lower() in {"pushed-session.json", ".template_sync_state.json", ".env"}:
                    errors.append(f"Forbidden tracked runtime/secret file in Git: {norm}")

    return errors


def check_batch_scripts() -> list[str]:
    """Ensure all Windows .bat/.cmd scripts are pure ASCII, BOM-free, CRLF, and guarded by .gitattributes (BUG-144)."""
    errors: list[str] = []
    skip_dirs = {".git", ".venv", "work", "input", "output", "__pycache__", "node_modules"}

    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".bat", ".cmd"}:
            continue
        rel_parts = path.relative_to(ROOT).parts
        if any(part in skip_dirs for part in rel_parts):
            continue
        rel = path.relative_to(ROOT).as_posix()
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            errors.append(f"Batch script {rel} MUST NOT have UTF-8 BOM")
        crlf_count = raw.count(b"\r\n")
        if raw.count(b"\n") != crlf_count or raw.count(b"\r") != crlf_count:
            errors.append(f"Batch script {rel} MUST use CRLF (\\r\\n) line endings only")
        for lineno, line in enumerate(raw.splitlines(), start=1):
            if any(b >= 128 for b in line):
                preview = line.decode("utf-8", errors="replace").strip()[:80]
                errors.append(
                    f"Batch script {rel}:{lineno} contains non-ASCII byte (breaks cmd.exe with chcp 65001/LF): {preview}"
                )
                break

    ga_path = ROOT / ".gitattributes"
    if not ga_path.is_file():
        errors.append("Missing .gitattributes enforcing '*.bat text eol=crlf'")
    else:
        ga_txt = ga_path.read_text(encoding="utf-8-sig", errors="replace")
        has_bat_crlf = any(
            re.match(r"^\s*\*\.bat\s+.*\beol=crlf\b", ln) for ln in ga_txt.splitlines()
        )
        if not has_bat_crlf:
            errors.append(".gitattributes missing required rule '*.bat text eol=crlf'")

    return errors


def main() -> int:
    errors = []
    errors.extend(check_guard_files())
    errors.extend(check_python_compile())
    errors.extend(check_config())
    errors.extend(check_frontend_js())
    errors.extend(check_proxy_templates())
    errors.extend(check_batch_scripts())
    if errors:
        print("REGRESSION GUARD CHECK FAILED:")
        for e in errors:
            print(f" - {e}")
        return 1
    print("REGRESSION GUARD CHECK PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
