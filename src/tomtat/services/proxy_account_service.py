"""ProxyAccountService — Quản lý tự động các slot tài khoản Gemini Web Proxy (1..8, :4981–:4988).

Hỗ trợ:
- Liệt kê / quét 8 slot (`proxy.env`..`proxy8.env`, `cookies`..`cookies8`, cổng `:4981`–`:4988`)
- Thêm tài khoản mới (hoặc cập nhật cookie & khởi động lại slot cũ) trực tiếp từ Web UI:
  1. Chuẩn hóa & kiểm tra chuỗi Cookie (`__Secure-1PSID`, `__Secure-1PSIDTS`, chống env-injection, chống trùng tài khoản)
  2. Ghi file `tools/gemini-web-proxy/proxy{,2..8}.env` từ khuôn mẫu `proxy.env.example` (giữ nguyên `GEMINI_COOKIE_API_KEY`)
  3. Khởi chạy container Docker `gemini-web-to-api[-N]` trên `127.0.0.1:498X` và chờ `GET /openai/v1/models` HTTP 200
  4. Tự động thêm URL vào `openai_compat.base_urls` và tăng `openai_compat.max_workers` trong `config.local.yaml`
  5. Tự động rollback (dọn container lỗi & hoàn tác file `.env`) nếu container không khởi động thành công
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Callable

import requests

from .. import config as _cfg_mod
from ..config import Config, MAX_PROXY_WORKERS
from ..llm import (
    get_configured_models,
    get_provider_summary,
    get_rpd_status,
    probe_openai_compat,
)
from ..llm.openai_compat import (
    build_policy_for_role,
    normalize_proxy_url,
)
from ..proxy_sync import (
    PROXY_COOKIE_KEYS_RE,
    PROXY_COOKIE_TOKEN_LEAK_RE,
    PROXY_DIR_REL,
    PROXY_ENV_EXAMPLE_NAME,
    PROXY_IMAGE_NAME,
    PROXY_SRC_HASH_LABEL,
    compute_proxy_src_fingerprint,
    find_proxy_env_cookie_leaks,
)
from .client_service import reset_cached_client
from .provider_service import _is_batch_busy, build_proxy_endpoints_snapshot

PROXY_BASE_PORT = 4981
PROXY_MAX_SLOTS = MAX_PROXY_WORKERS  # 8 (:4981..:4988)

_FALLBACK_ENV_TEMPLATE = (
    "GEMINI_COOKIES=\n"
    "GEMINI_REFRESH_INTERVAL=1440\n"
    "GEMINI_COOKIE_API_KEY=6fdb2adcda9957f89ae9737943c3fe478841013088123b90\n"
    "GEMINI_MAX_RETRIES=1\n"
    "GEMINI_REQUEST_TIMEOUT_MINUTES=0\n"
    "GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=130\n"
    "GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=240\n"
    "GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=60\n"
    "GEMINI_TEMPORARY=true\n"
    "APP_ENV=production\n"
    "RATE_LIMIT_ENABLED=true\n"
    "RATE_LIMIT_WINDOW_MS=60000\n"
    "RATE_LIMIT_MAX_REQUESTS=60\n"
)

_COOKIE_HEADER_PREFIX_RE = re.compile(r"^\s*cookie\s*:\s*", re.IGNORECASE)
_ENV_COOKIE_PREFIX_RE = re.compile(r"^\s*(?:export\s+)?GEMINI_COOKIES\s*=\s*", re.IGNORECASE)
_AUTH_USER_KEY_RE = re.compile(r"^\s*(?:export\s+)?GEMINI_AUTH_USER\s*=", re.IGNORECASE)


def get_proxy_slot_spec(slot: int) -> dict:
    """Trả về thông số chuẩn của slot Proxy `1..8`."""
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 1 or slot > PROXY_MAX_SLOTS:
        raise ValueError(f"Số thứ tự slot Proxy phải nằm trong khoảng 1..{PROXY_MAX_SLOTS}.")
    port = PROXY_BASE_PORT + (slot - 1)
    env_name = "proxy.env" if slot == 1 else f"proxy{slot}.env"
    cookies_dir_name = "cookies" if slot == 1 else f"cookies{slot}"
    container_name = "gemini-web-to-api" if slot == 1 else f"gemini-web-to-api-{slot}"
    base_url = f"http://127.0.0.1:{port}/openai/v1"
    return {
        "slot": slot,
        "port": port,
        "env_name": env_name,
        "cookies_dir_name": cookies_dir_name,
        "container_name": container_name,
        "base_url": base_url,
        "label": f"TK #{slot} (:{port})",
    }


def _sha256_prefix12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def redact_cookie_secrets(text: str) -> str:
    """Ẩn toàn bộ token cookie nhạy cảm trong log/thông báo lỗi trước khi trả ra UI."""
    if not text:
        return ""
    cleaned = PROXY_COOKIE_TOKEN_LEAK_RE.sub("[REDACTED_COOKIE]", str(text))
    cleaned = re.sub(
        r"(GEMINI_COOKIES\s*=\s*)([^\r\n]+)",
        r"\1[REDACTED_COOKIE]",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def _parse_cookie_pairs(cookie_header: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for seg in cookie_header.split(";"):
        part = seg.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        ks = k.strip()
        vs = v.strip()
        if ks and vs:
            pairs[ks] = vs
    return pairs


def normalize_cookie_header(raw_cookie: str) -> dict:
    """Chuẩn hóa & xác thực chuỗi Cookie Gemini Web dán vào từ extension hoặc F12 Network.

    Trả về dict `{header, psid_fingerprint, cookie_count, has_sid}` hoặc ném `ValueError`.
    """
    text = str(raw_cookie or "").strip()
    if not text:
        raise ValueError("Chuỗi Cookie không được để trống.")

    # Cắt tiền tố nếu người dùng copy cả dòng "Cookie: ..." hoặc "GEMINI_COOKIES=..."
    text = _ENV_COOKIE_PREFIX_RE.sub("", text, count=1).strip()
    text = _COOKIE_HEADER_PREFIX_RE.sub("", text, count=1).strip()

    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()

    if "\n" in text or "\r" in text:
        raise ValueError(
            "Chuỗi Cookie phải nằm trên 1 dòng duy nhất (không chứa ký tự xuống dòng)."
        )

    pairs = _parse_cookie_pairs(text)
    psid = pairs.get("__Secure-1PSID", "").strip()
    psidts = pairs.get("__Secure-1PSIDTS", "").strip()
    if not psid or not psidts:
        raise ValueError(
            "Chuỗi Cookie thiếu __Secure-1PSID hoặc __Secure-1PSIDTS. "
            "Hãy đăng nhập https://gemini.google.com trên Chrome rồi bấm nút "
            "'📋 Copy Cookie' trong tiện ích Gemini Cookie Sync."
        )

    return {
        "header": text,
        "psid_fingerprint": _sha256_prefix12(psid),
        "cookie_count": len(pairs),
        "has_sid": bool(pairs.get("SID")),
    }


def _extract_env_cookie_fingerprint(env_path: Path) -> str:
    """Đọc riêng mã băm 12 ký tự của `__Secure-1PSID` trong file `proxy*.env` (không trả giá trị cookie)."""
    if not env_path.is_file():
        return ""
    try:
        content = env_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    for line in content.splitlines():
        m = PROXY_COOKIE_KEYS_RE.match(line)
        if not m:
            continue
        key_name = m.group(1).strip().rstrip("=").strip().upper()
        val = m.group(2).strip()
        if not val:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1].strip()
        if key_name.endswith("GEMINI_SECURE_1PSID"):
            return _sha256_prefix12(val)
        if key_name.endswith("GEMINI_COOKIES"):
            psid = _parse_cookie_pairs(val).get("__Secure-1PSID", "").strip()
            if psid:
                return _sha256_prefix12(psid)
    return ""


def _env_file_has_cookie(env_path: Path) -> bool:
    if not env_path.is_file():
        return False
    try:
        txt = env_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    return bool(find_proxy_env_cookie_leaks(txt))


def render_proxy_env_content(
    template_text: str,
    cookie_header: str,
    *,
    auth_user: str = "",
) -> str:
    """Sinh nội dung `proxyN.env` từ khuôn mẫu `proxy.env.example` với cookie sạch và tùy chọn `GEMINI_AUTH_USER`."""
    base_txt = template_text if (template_text and template_text.strip()) else _FALLBACK_ENV_TEMPLATE
    out_lines: list[str] = []
    cookie_written = False
    auth_written = False
    clean_auth = str(auth_user or "").strip()

    for line in base_txt.splitlines():
        if PROXY_COOKIE_KEYS_RE.match(line):
            key_prefix = line.split("=", 1)[0].strip().upper()
            if key_prefix.endswith("GEMINI_COOKIES"):
                if not cookie_written:
                    out_lines.append(f"GEMINI_COOKIES={cookie_header}")
                    cookie_written = True
            # Bỏ các dòng GEMINI_SECURE_1PSID* cũ nếu có
            continue
        if _AUTH_USER_KEY_RE.match(line):
            if clean_auth:
                out_lines.append(f"GEMINI_AUTH_USER={clean_auth}")
                auth_written = True
            continue
        out_lines.append(line)

    if not cookie_written:
        out_lines.insert(0, f"GEMINI_COOKIES={cookie_header}")
    if clean_auth and not auth_written:
        out_lines.append(f"GEMINI_AUTH_USER={clean_auth}")

    return "\n".join(out_lines).rstrip("\n") + "\n"


def find_docker_executable() -> str | None:
    found = shutil.which("docker")
    if found:
        return found
    candidates = [
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), r"Docker\Docker\resources\bin\docker.exe"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def _default_docker_runner(args: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
    docker_exe = find_docker_executable()
    if not docker_exe:
        return 127, "", "Không tìm thấy lệnh docker. Hãy cài đặt Docker Desktop."
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [docker_exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=creationflags,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Lệnh docker quá thời gian ({int(timeout_s)}s)."
    except OSError as exc:
        return 1, "", str(exc)


def probe_proxy_port(port: int, *, timeout_s: float = 1.5) -> dict:
    """Kiểm tra nhanh 1 cổng Proxy cục bộ qua `GET http://127.0.0.1:{port}/openai/v1/models`."""
    base_url = f"http://127.0.0.1:{port}/openai/v1"
    url = f"{base_url}/models"
    sess = requests.Session()
    sess.trust_env = False
    t0 = time.monotonic()
    try:
        resp = sess.get(
            url,
            headers={"Accept": "application/json"},
            timeout=(min(1.2, timeout_s), timeout_s),
        )
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if resp.status_code == 200:
            payload = resp.json() if resp.content else {}
            raw_list = payload.get("data") if isinstance(payload, dict) else []
            models: list[str] = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict) and item.get("id"):
                        mid = str(item["id"]).strip()
                        if mid and mid not in models:
                            models.append(mid)
            return {
                "online": bool(models),
                "reachable": True,
                "status_code": 200,
                "models": models,
                "models_count": len(models),
                "latency_ms": latency_ms,
                "error": "" if models else "Proxy phản hồi 200 nhưng danh sách model trống (cookie chưa hợp lệ).",
            }
        return {
            "online": False,
            "reachable": True,
            "status_code": resp.status_code,
            "models": [],
            "models_count": 0,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "online": False,
            "reachable": False,
            "status_code": 0,
            "models": [],
            "models_count": 0,
            "latency_ms": None,
            "error": str(exc),
        }
    finally:
        sess.close()


def _check_docker_status(docker_runner: Callable) -> tuple[bool, bool, str]:
    rc, _out, err = docker_runner(["info", "--format", "{{.ServerVersion}}"], timeout_s=8.0)
    if rc == 127:
        return False, False, "Không tìm thấy Docker. Hãy cài đặt Docker Desktop for Windows."
    if rc != 0:
        msg = redact_cookie_secrets(err.strip())
        return (
            True,
            False,
            "Docker Desktop chưa chạy. Hãy mở Docker Desktop (hoặc chạy tools\\gemini-web-proxy\\start_proxy.bat) rồi thử lại."
            + (f" ({msg[:120]})" if msg else ""),
        )
    return True, True, ""


def list_proxy_slots(
    cfg: Config,
    *,
    probe_running: bool = False,
    check_docker: bool = False,
    docker_runner: Callable | None = None,
    port_prober: Callable | None = None,
) -> dict:
    """Liệt kê toàn bộ 8 slot Proxy (`:4981`–`:4988`), trạng thái file cục bộ và cổng đang online."""
    cfg.reload()
    oc = _cfg_mod.get_openai_compat_config(cfg)
    configured_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    configured_set = set(configured_urls)
    policies_by_url = oc.get("endpoint_policies") or {}

    proxy_dir = cfg.root / PROXY_DIR_REL
    runner = docker_runner or _default_docker_runner
    prober = port_prober or probe_proxy_port

    probe_results: dict[int, dict] = {}
    if probe_running:
        with ThreadPoolExecutor(max_workers=PROXY_MAX_SLOTS) as ex:
            futs = {
                slot: ex.submit(prober, get_proxy_slot_spec(slot)["port"])
                for slot in range(1, PROXY_MAX_SLOTS + 1)
            }
            for slot, fut in futs.items():
                try:
                    probe_results[slot] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    probe_results[slot] = {
                        "online": False,
                        "reachable": False,
                        "status_code": 0,
                        "models": [],
                        "models_count": 0,
                        "latency_ms": None,
                        "error": str(exc),
                    }

    slots: list[dict] = []
    online_urls: list[str] = []
    for slot in range(1, PROXY_MAX_SLOTS + 1):
        spec = get_proxy_slot_spec(slot)
        env_path = proxy_dir / spec["env_name"]
        cookies_dir = proxy_dir / spec["cookies_dir_name"]
        has_env = env_path.is_file()
        has_cookie = _env_file_has_cookie(env_path) if has_env else False
        has_pushed = (cookies_dir / "pushed-session.json").is_file()
        fp = _extract_env_cookie_fingerprint(env_path) if has_cookie else ""
        in_cfg = spec["base_url"] in configured_set
        pr = probe_results.get(slot)
        online = bool(pr.get("online")) if pr else False
        if online:
            online_urls.append(spec["base_url"])
        pol = policies_by_url.get(spec["base_url"]) if isinstance(policies_by_url, dict) else None
        pol_role = str(pol.get("role") or "full") if isinstance(pol, dict) else "full"
        pol_label = str(pol.get("label") or "") if isinstance(pol, dict) else ""

        slots.append(
            {
                **spec,
                "has_env_file": has_env,
                "has_cookie": has_cookie,
                "has_pushed_session": has_pushed,
                "configured_on_disk": bool(has_cookie or has_pushed),
                "fingerprint": fp,
                "in_config": in_cfg,
                "policy_role": pol_role,
                "policy_label": pol_label,
                "online": online,
                "reachable": bool(pr.get("reachable")) if pr else False,
                "models": list(pr.get("models") or []) if pr else [],
                "models_count": int(pr.get("models_count") or 0) if pr else 0,
                "latency_ms": pr.get("latency_ms") if pr else None,
                "probe_error": str(pr.get("error") or "") if pr else "",
            }
        )

    # Tìm slot trống tối ưu: ưu tiên slot chưa có cookie/pushed-session và chưa có trong config
    next_free_slot: int | None = None
    for s in slots:
        if not s["in_config"] and not s["configured_on_disk"] and not s["online"]:
            next_free_slot = s["slot"]
            break
    if next_free_slot is None:
        for s in slots:
            if not s["in_config"]:
                next_free_slot = s["slot"]
                break

    docker_available: bool | None = None
    docker_running: bool | None = None
    docker_error = ""
    if check_docker:
        docker_available, docker_running, docker_error = _check_docker_status(runner)

    return {
        "ok": True,
        "max_slots": PROXY_MAX_SLOTS,
        "proxy_dir_exists": proxy_dir.is_dir(),
        "slots": slots,
        "next_free_slot": next_free_slot,
        "configured_urls": configured_urls,
        "online_urls": online_urls,
        "docker_available": docker_available,
        "docker_running": docker_running,
        "docker_error": docker_error,
    }


def add_proxy_account(
    cfg: Config,
    payload: dict,
    *,
    batch_mgr=None,
    docker_runner: Callable | None = None,
    port_prober: Callable | None = None,
    probe_fn: Callable = probe_openai_compat,
    reset_client_fn: Callable = reset_cached_client,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_s: float = 35.0,
) -> tuple[dict, int]:
    """Tạo file `proxyN.env`, khởi chạy container Docker `:498X` và tự động cập nhật `config.local.yaml`."""
    if _is_batch_busy(batch_mgr):
        return {
            "ok": False,
            "error": "Đang có tiến trình AI chạy. Vui lòng đợi chạy xong hoặc bấm Dừng AI trước khi thêm tài khoản Proxy.",
        }, 409

    cfg.reload()
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Dữ liệu yêu cầu không hợp lệ."}, 400

    proxy_dir = cfg.root / PROXY_DIR_REL
    if not proxy_dir.is_dir():
        return {
            "ok": False,
            "error": f"Không tìm thấy thư mục Proxy '{PROXY_DIR_REL}' trong dự án.",
        }, 400

    # 1. Xác thực & chuẩn hóa chuỗi Cookie
    try:
        ck_info = normalize_cookie_header(str(payload.get("cookies") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400

    # 2. Xác thực GEMINI_AUTH_USER (tùy chọn, dùng cho URL /u/1/, /u/2/...)
    raw_auth_user = str(payload.get("auth_user") or "").strip()
    if raw_auth_user:
        if not raw_auth_user.isdigit() or int(raw_auth_user) > 20:
            return {
                "ok": False,
                "error": "GEMINI_AUTH_USER phải là số nguyên từ 0 đến 20 (hoặc để trống nếu dùng mặc định).",
            }, 400

    # 2b. Xác thực vai trò tùy chọn (`role` / `label`) trước khi khởi chạy Docker
    has_role_in_payload = "role" in payload and payload.get("role") is not None and str(payload.get("role")).strip() != ""
    parsed_role_policy: dict | None = None
    if has_role_in_payload:
        oc_pre = _cfg_mod.get_openai_compat_config(cfg)
        try:
            parsed_role_policy = build_policy_for_role(
                str(payload.get("role") or "full"),
                primary_model=str(oc_pre.get("model") or "").strip(),
                label=str(payload.get("label") or "") if "label" in payload else "",
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}, 400

    # 3. Chọn slot đích (1..8)
    raw_slot = payload.get("slot")
    overwrite = bool(payload.get("overwrite", False))
    if raw_slot is None or str(raw_slot).strip() == "":
        slot_summary = list_proxy_slots(cfg, probe_running=False, check_docker=False)
        target_slot = slot_summary.get("next_free_slot")
        if target_slot is None:
            return {
                "ok": False,
                "error": f"Đã cấu hình đủ tối đa {PROXY_MAX_SLOTS}/{PROXY_MAX_SLOTS} tài khoản Proxy (:4981–:4988).",
            }, 400
    else:
        try:
            target_slot = int(raw_slot)
            get_proxy_slot_spec(target_slot)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}, 400

    spec = get_proxy_slot_spec(target_slot)
    env_path = proxy_dir / spec["env_name"]
    cookies_dir = proxy_dir / spec["cookies_dir_name"]

    if not overwrite and _env_file_has_cookie(env_path):
        return {
            "ok": False,
            "error": (
                f"{spec['label']} ({spec['env_name']}) đã có cookie trên đĩa. "
                "Hãy chọn slot trống khác hoặc bật tùy chọn cập nhật/ghi đè slot này."
            ),
        }, 409

    # 4. Kiểm tra trùng tài khoản với các slot khác (so sánh SHA-256 của __Secure-1PSID)
    new_fp = ck_info["psid_fingerprint"]
    for other_slot in range(1, PROXY_MAX_SLOTS + 1):
        if other_slot == target_slot:
            continue
        other_spec = get_proxy_slot_spec(other_slot)
        other_fp = _extract_env_cookie_fingerprint(proxy_dir / other_spec["env_name"])
        if other_fp and other_fp == new_fp:
            return {
                "ok": False,
                "error": (
                    f"Cookie này trùng với {other_spec['label']} ({other_spec['env_name']}, mã {new_fp}). "
                    "Mỗi luồng cần 1 tài khoản Google riêng đăng nhập ở Chrome Profile riêng."
                ),
            }, 400

    # 5. Kiểm tra Docker Desktop sẵn sàng TRƯỚC khi ghi file lên đĩa
    runner = docker_runner or _default_docker_runner
    prober = port_prober or probe_proxy_port
    _dk_avail, dk_running, dk_err = _check_docker_status(runner)
    if not dk_running:
        return {"ok": False, "error": dk_err}, 503

    # 6. Đảm bảo image Docker tồn tại và khớp mã nguồn tools/gemini-web-proxy/src hiện tại (BUG-146)
    src_dir = proxy_dir / "src"
    has_src_dockerfile = (src_dir / "Dockerfile").is_file()
    src_hash = compute_proxy_src_fingerprint(src_dir) if has_src_dockerfile else ""
    need_build = False
    if has_src_dockerfile and src_hash:
        lbl_fmt = '{{index .Config.Labels "' + PROXY_SRC_HASH_LABEL + '"}}'
        rc_img, out_img, _err_img = runner(
            ["image", "inspect", "-f", lbl_fmt, PROXY_IMAGE_NAME],
            timeout_s=12.0,
        )
        cur_lbl = (out_img or "").strip()
        if cur_lbl == "<no value>":
            cur_lbl = ""
        if rc_img != 0 or cur_lbl != src_hash:
            need_build = True
    else:
        rc_img, _out_img, _err_img = runner(["image", "inspect", PROXY_IMAGE_NAME], timeout_s=12.0)
        if rc_img != 0:
            need_build = True

    if need_build:
        if not has_src_dockerfile:
            return {
                "ok": False,
                "error": f"Chưa có image Docker '{PROXY_IMAGE_NAME}' và không tìm thấy '{PROXY_DIR_REL}/src/Dockerfile'.",
            }, 500
        build_cmd = ["build"]
        if src_hash:
            build_cmd.extend(["--label", f"{PROXY_SRC_HASH_LABEL}={src_hash}"])
        build_cmd.extend(["-t", PROXY_IMAGE_NAME, str(src_dir)])
        rc_bld, _out_bld, err_bld = runner(build_cmd, timeout_s=300.0)
        if rc_bld != 0:
            return {
                "ok": False,
                "error": f"Không build được image Docker '{PROXY_IMAGE_NAME}': {redact_cookie_secrets(err_bld.strip())[:300]}",
            }, 500

    # 7. Ghi file proxyN.env + tạo thư mục cookiesN/ (lưu snapshot để rollback nếu container lỗi)
    template_path = proxy_dir / PROXY_ENV_EXAMPLE_NAME
    template_text = ""
    if template_path.is_file():
        try:
            template_text = template_path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            template_text = ""
    env_content = render_proxy_env_content(
        template_text,
        ck_info["header"],
        auth_user=raw_auth_user,
    )

    existed_before = env_path.exists()
    old_env_bytes = env_path.read_bytes() if existed_before else None
    cookies_dir_existed = cookies_dir.exists()

    def _rollback_files() -> None:
        try:
            if existed_before and old_env_bytes is not None:
                env_path.write_bytes(old_env_bytes)
            elif not existed_before and env_path.exists():
                env_path.unlink(missing_ok=True)
        except OSError:
            pass
        if not cookies_dir_existed and cookies_dir.is_dir():
            try:
                if not any(cookies_dir.iterdir()):
                    cookies_dir.rmdir()
            except OSError:
                pass

    try:
        cookies_dir.mkdir(parents=True, exist_ok=True)
        env_path.write_text(env_content, encoding="utf-8", newline="\n")
    except OSError as exc:
        _rollback_files()
        return {"ok": False, "error": f"Không ghi được file cấu hình {spec['env_name']}: {exc}"}, 500

    # 8. Khởi chạy container độc lập cho slot này (cùng tham số chuẩn như start_proxy.bat)
    runner(["rm", "-f", spec["container_name"]], timeout_s=15.0)
    run_args = [
        "run",
        "-d",
        "-p",
        f"127.0.0.1:{spec['port']}:4981",
        "--env-file",
        str(env_path),
        "-v",
        f"{cookies_dir.resolve()}:/home/appuser/.cookies",
        "--tmpfs",
        "/tmp:rw,size=512m",
        "--tmpfs",
        "/home/appuser/.cache:rw,size=256m",
        "--name",
        spec["container_name"],
        "--restart",
        "unless-stopped",
        PROXY_IMAGE_NAME,
    ]
    rc_run, _out_run, err_run = runner(run_args, timeout_s=30.0)
    if rc_run != 0:
        _rollback_files()
        detail = redact_cookie_secrets(err_run.strip())[:300]
        return {
            "ok": False,
            "error": f"Không khởi chạy được container {spec['container_name']} trên cổng :{spec['port']}: {detail}",
        }, 500

    # 9. Chờ container phản hồi HTTP 200 với danh sách model khả dụng
    poll_interval_s = 1.5
    max_polls = max(2, int(max_wait_s / poll_interval_s) + 1)
    deadline = time.monotonic() + max(2.0, float(max_wait_s))
    ready_probe: dict | None = None
    crashed = False
    for poll_idx in range(max_polls):
        pr = prober(spec["port"])
        if pr.get("online"):
            ready_probe = pr
            break
        rc_ins, out_ins, _err_ins = runner(
            ["inspect", "-f", "{{.State.Running}}", spec["container_name"]],
            timeout_s=8.0,
        )
        if rc_ins == 0 and out_ins.strip().lower() == "false":
            crashed = True
            break
        if poll_idx + 1 >= max_polls or time.monotonic() >= deadline:
            break
        sleep_fn(poll_interval_s)

    if not ready_probe:
        _rc_log, out_log, err_log = runner(["logs", "--tail", "15", spec["container_name"]], timeout_s=10.0)
        raw_log = (out_log or "") + ("\n" + err_log if err_log else "")
        safe_log = redact_cookie_secrets(raw_log).strip()
        tail_line = safe_log.splitlines()[-1] if safe_log else ""
        runner(["rm", "-f", spec["container_name"]], timeout_s=15.0)
        _rollback_files()
        reason_prefix = (
            f"Container {spec['container_name']} đã dừng sớm (nhiều khả năng Cookie bị Google từ chối hoặc thiếu SID/HSID/SSID)."
            if crashed
            else f"Container {spec['container_name']} chưa phản hồi danh sách model sau {int(max_wait_s)}s."
        )
        return {
            "ok": False,
            "error": reason_prefix + (f" Chi tiết: {tail_line[:240]}" if tail_line else ""),
        }, 400

    # 10. Tự động cập nhật config.local.yaml (base_urls + max_workers) và reset client
    auto_add_to_config = bool(payload.get("auto_add_to_config", True))
    auto_scale_workers = bool(payload.get("auto_scale_workers", True))

    if auto_add_to_config:
        oc = _cfg_mod.get_openai_compat_config(cfg)
        cur_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
        new_urls = list(cur_urls)
        if spec["base_url"] not in new_urls:
            new_urls.append(spec["base_url"])

        cur_mw = max(1, int(oc.get("max_workers") or 1))
        if auto_scale_workers:
            new_mw = min(PROXY_MAX_SLOTS, max(cur_mw, len(new_urls)))
        else:
            new_mw = min(PROXY_MAX_SLOTS, cur_mw)

        patch_oc: dict = {
            "base_url": new_urls[0],
            "base_urls": new_urls,
            "max_workers": new_mw,
        }
        if has_role_in_payload:
            next_policies = {
                normalize_proxy_url(k): dict(v)
                for k, v in (oc.get("endpoint_policies") or {}).items()
                if normalize_proxy_url(k) and isinstance(v, dict)
            }
            if parsed_role_policy is None:
                next_policies.pop(spec["base_url"], None)
            else:
                next_policies[spec["base_url"]] = parsed_role_policy
            patch_oc["endpoint_policies"] = next_policies

        patch = {
            "llm": {"provider": "openai_compat"},
            "openai_compat": patch_oc,
        }
        if hasattr(cfg, "_cli_provider_override"):
            delattr(cfg, "_cli_provider_override")
        _cfg_mod.save_local_config_override(cfg.root, patch)
        cfg.reload()
        reset_client_fn()

    keys = _cfg_mod.get_api_keys()
    probe_all = probe_fn(cfg) if bool(payload.get("probe", True)) else None
    warnings: list[str] = []
    if not ck_info["has_sid"]:
        warnings.append(
            "Chuỗi Cookie không thấy trường SID — nếu sau này bị mất phiên sớm, hãy dùng nút '📋 Copy Cookie' trong tiện ích Gemini Cookie Sync (v1.1.0+)."
        )

    return {
        "ok": True,
        "slot": spec["slot"],
        "port": spec["port"],
        "label": spec["label"],
        "base_url": spec["base_url"],
        "env_file": f"{PROXY_DIR_REL}/{spec['env_name']}",
        "container_name": spec["container_name"],
        "fingerprint": new_fp,
        "cookie_count": ck_info["cookie_count"],
        "models": list(ready_probe.get("models") or []),
        "warnings": warnings,
        "llm_provider": _cfg_mod.get_llm_provider(cfg),
        "provider_info": get_provider_summary(cfg),
        "pool_scaling": _cfg_mod.get_pool_scaling(cfg, api_keys=keys),
        "configured_models": get_configured_models(cfg),
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
        "live_endpoints": build_proxy_endpoints_snapshot(cfg),
        "probe": probe_all,
    }, 200
