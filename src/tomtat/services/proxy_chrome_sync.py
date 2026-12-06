"""ProxyChromeSync — Tự động phát hiện & kích hoạt các Chrome Profile cài `cookie-sync-extension`
để làm mới Chrome DBSC và đẩy cookie tươi sang các container Gemini Web Proxy (:4981–:4988)
chỉ bằng 1 cú bấm (`khoi_dong_all.bat`, `start_proxy.bat`, hoặc nút trên Web UI).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

import requests

from ..proxy_sync import PROXY_DIR_REL

PROXY_BASE_PORT = 4981
PROXY_MAX_SLOTS = 8
EXTENSION_DIR_NAME = "cookie-sync-extension"

_ENV_COOKIE_VALUE_RE = re.compile(
    r"^\s*(?:export\s+)?GEMINI_COOKIES\s*=\s*(\S+)",
    re.IGNORECASE,
)
_ENV_API_KEY_RE = re.compile(
    r"^\s*(?:export\s+)?GEMINI_COOKIE_API_KEY\s*=\s*(\S+)",
    re.IGNORECASE,
)
_PROFILE_NUM_RE = re.compile(r"^profile\s+(\d+)$", re.IGNORECASE)


def _norm_path_for_compare(raw: str | Path) -> str:
    txt = str(raw or "").strip().replace("/", "\\").rstrip("\\")
    return txt.lower()


def _profile_sort_key(profile_dir: str) -> tuple[int, int, str]:
    low = str(profile_dir or "").strip().lower()
    if low == "default":
        return (0, 0, low)
    m = _PROFILE_NUM_RE.match(low)
    if m:
        return (1, int(m.group(1)), low)
    return (2, 0, low)


def find_chrome_executable() -> Path | None:
    """Tìm đường dẫn `chrome.exe` trên Windows (Registry → thư mục cài đặt chuẩn → PATH)."""
    if os.name == "nt":
        try:
            import winreg  # type: ignore

            reg_subkey = r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, reg_subkey) as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val:
                            p = Path(str(val).strip().strip('"'))
                            if p.is_file():
                                return p
                except OSError:
                    continue
        except Exception:
            pass

        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
        ]
        for cand in candidates:
            if cand.is_file():
                return cand

    for exe_name in ("chrome", "google-chrome", "google-chrome-stable", "chromium"):
        found = shutil.which(exe_name)
        if found:
            p = Path(found)
            if p.is_file():
                return p
    return None


def default_chrome_user_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        return Path(local_app_data) / "Google" / "Chrome" / "User Data"
    return Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"


def _is_extension_entry_enabled(entry: dict[str, Any]) -> bool:
    if not isinstance(entry, dict):
        return False
    state = entry.get("state")
    if state == 0 or state is False:
        return False
    disable_reasons = entry.get("disable_reasons")
    if isinstance(disable_reasons, list) and len(disable_reasons) > 0:
        return False
    if isinstance(disable_reasons, int) and disable_reasons != 0:
        return False
    return True


def _extension_entry_matches(entry: dict[str, Any], target_ext_dir: Path | None) -> bool:
    if not isinstance(entry, dict):
        return False
    raw_path = str(entry.get("path") or "").strip()
    if not raw_path:
        return False
    norm_entry = _norm_path_for_compare(raw_path)
    if target_ext_dir is not None:
        norm_target = _norm_path_for_compare(target_ext_dir.resolve())
        if norm_entry == norm_target:
            return True
    return norm_entry.endswith("\\" + EXTENSION_DIR_NAME) or norm_entry == EXTENSION_DIR_NAME


def _read_json_file_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def discover_chrome_sync_profiles(
    user_data_dir: Path | None = None,
    extension_dir: Path | None = None,
    explicit_profiles: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Tự động phát hiện các Chrome profile đang cài và bật `cookie-sync-extension`.

    Nếu `explicit_profiles` được truyền (không rỗng), ưu tiên đúng danh sách thư mục profile đó.
    """
    ud_dir = Path(user_data_dir) if user_data_dir is not None else default_chrome_user_data_dir()
    local_state = _read_json_file_safe(ud_dir / "Local State")
    info_cache = (local_state.get("profile") or {}).get("info_cache") or {}
    if not isinstance(info_cache, dict):
        info_cache = {}

    if explicit_profiles:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_name in explicit_profiles:
            prof_dir = str(raw_name or "").strip()
            if not prof_dir or prof_dir.lower() in seen:
                continue
            seen.add(prof_dir.lower())
            meta = info_cache.get(prof_dir) if isinstance(info_cache.get(prof_dir), dict) else {}
            out.append(
                {
                    "profile_dir": prof_dir,
                    "display_name": str(meta.get("name") or prof_dir).strip(),
                    "extension_id": "",
                    "explicit": True,
                }
            )
        return out

    if not ud_dir.is_dir():
        return []

    candidate_dirs: set[str] = set(str(k) for k in info_cache.keys() if str(k).strip())
    try:
        for child in ud_dir.iterdir():
            if not child.is_dir():
                continue
            nm = child.name
            if nm == "Default" or _PROFILE_NUM_RE.match(nm):
                candidate_dirs.add(nm)
    except OSError:
        pass

    matched: list[dict[str, Any]] = []
    for prof_dir in sorted(candidate_dirs, key=_profile_sort_key):
        prof_path = ud_dir / prof_dir
        if not prof_path.is_dir():
            continue
        found_ext_id = ""
        found_ext_path = ""
        for pref_name in ("Secure Preferences", "Preferences"):
            prefs = _read_json_file_safe(prof_path / pref_name)
            ext_settings = (prefs.get("extensions") or {}).get("settings") or {}
            if not isinstance(ext_settings, dict):
                continue
            for ext_id, entry in ext_settings.items():
                if not isinstance(entry, dict):
                    continue
                if _extension_entry_matches(entry, extension_dir) and _is_extension_entry_enabled(entry):
                    found_ext_id = str(ext_id)
                    found_ext_path = str(entry.get("path") or "")
                    break
            if found_ext_id:
                break
        if found_ext_id:
            meta = info_cache.get(prof_dir) if isinstance(info_cache.get(prof_dir), dict) else {}
            matched.append(
                {
                    "profile_dir": prof_dir,
                    "display_name": str(meta.get("name") or prof_dir).strip(),
                    "extension_id": found_ext_id,
                    "extension_path": found_ext_path,
                    "explicit": False,
                }
            )
    return matched


def load_extension_api_key(proxy_dir: Path) -> str:
    """Đọc `GEMINI_COOKIE_API_KEY` dùng chung giữa extension và container Proxy."""
    defs_path = proxy_dir / EXTENSION_DIR_NAME / "defaults.json"
    defs = _read_json_file_safe(defs_path)
    api_key = str(defs.get("apiKey") or "").strip()
    if api_key:
        return api_key

    for env_name in ("proxy.env", "proxy.env.example"):
        env_path = proxy_dir / env_name
        if not env_path.is_file():
            continue
        try:
            for line in env_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                m = _ENV_API_KEY_RE.match(line)
                if m:
                    return m.group(1).strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def _env_has_cookie_or_session(env_file: Path, cookies_dir: Path) -> bool:
    if (cookies_dir / "pushed-session.json").is_file():
        return True
    if not env_file.is_file():
        return False
    try:
        for line in env_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if _ENV_COOKIE_VALUE_RE.match(line):
                return True
    except OSError:
        return False
    return False


def get_configured_proxy_slots(proxy_dir: Path) -> list[dict[str, Any]]:
    """Liệt kê các slot Proxy (1..8) đã cấu hình cookie hoặc có `pushed-session.json`."""
    slots: list[dict[str, Any]] = []
    for slot in range(1, PROXY_MAX_SLOTS + 1):
        port = PROXY_BASE_PORT + (slot - 1)
        env_name = "proxy.env" if slot == 1 else f"proxy{slot}.env"
        cookies_name = "cookies" if slot == 1 else f"cookies{slot}"
        env_file = proxy_dir / env_name
        cookies_dir = proxy_dir / cookies_name
        if _env_has_cookie_or_session(env_file, cookies_dir):
            slots.append(
                {
                    "slot": slot,
                    "port": port,
                    "label": f"TK #{slot} (:{port})",
                    "env_name": env_name,
                    "cookies_dir_name": cookies_name,
                    "base_url": f"http://127.0.0.1:{port}/openai/v1",
                }
            )
    return slots


def probe_proxy_slot(port: int, api_key: str = "", timeout: float = 2.0) -> dict[str, Any]:
    """Kiểm tra nhanh trạng thái 1 container Proxy cục bộ (`/health`, `/openai/v1/models`, `/admin/cookies`)."""
    base = f"http://127.0.0.1:{port}"
    res: dict[str, Any] = {
        "port": int(port),
        "health_ok": False,
        "models_ok": False,
        "models": [],
        "model_count": 0,
        "fingerprint": "",
        "updated_at": "",
        "cache_age_seconds": None,
        "source": "",
    }
    try:
        r_health = requests.get(f"{base}/health", timeout=timeout)
        res["health_ok"] = r_health.status_code == 200
    except Exception:
        return res

    if not res["health_ok"]:
        return res

    try:
        r_models = requests.get(f"{base}/openai/v1/models", timeout=timeout)
        if r_models.status_code == 200:
            payload = r_models.json() if r_models.content else {}
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, list) and len(data) > 0:
                models = [
                    str(item.get("id") or "").strip()
                    for item in data
                    if isinstance(item, dict) and str(item.get("id") or "").strip()
                ]
                res["models"] = models
                res["model_count"] = len(models)
                res["models_ok"] = len(models) > 0
    except Exception:
        pass

    if api_key:
        try:
            r_ck = requests.get(
                f"{base}/admin/cookies",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
            if r_ck.status_code == 200:
                ck_data = r_ck.json() if r_ck.content else {}
                if isinstance(ck_data, dict):
                    res["fingerprint"] = str(ck_data.get("psid_fingerprint") or "")
                    res["updated_at"] = str(ck_data.get("updated_at") or "")
                    age = ck_data.get("cache_age_seconds")
                    res["cache_age_seconds"] = int(age) if isinstance(age, (int, float)) else None
                    res["source"] = str(ck_data.get("source") or "")
        except Exception:
            pass

    return res


def _probe_all_slots(
    slots: list[dict[str, Any]],
    api_key: str,
    probe_fn: Callable[[int, str], dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    if not slots:
        return {}
    out: dict[int, dict[str, Any]] = {}
    max_w = min(8, max(1, len(slots)))
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futs = {pool.submit(probe_fn, int(s["port"]), api_key): int(s["port"]) for s in slots}
        for fut, port in futs.items():
            try:
                out[port] = fut.result()
            except Exception:
                out[port] = {
                    "port": port,
                    "health_ok": False,
                    "models_ok": False,
                    "models": [],
                    "model_count": 0,
                    "fingerprint": "",
                    "updated_at": "",
                    "cache_age_seconds": None,
                    "source": "",
                }
    return out


def _default_launch_chrome_profile(chrome_exe: Path, profile_dir: str, trigger_url: str) -> None:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs["creationflags"] = detached | new_group
    subprocess.Popen(
        [str(chrome_exe), f"--profile-directory={profile_dir}", trigger_url],
        **kwargs,
    )


def _format_slot_rows(
    slots: list[dict[str, Any]],
    state_map: dict[int, dict[str, Any]],
    before_map: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for s in slots:
        port = int(s["port"])
        cur = state_map.get(port) or {}
        prev = (before_map or {}).get(port) or {}
        updated_changed = bool(cur.get("updated_at") and cur.get("updated_at") != prev.get("updated_at"))
        rows.append(
            {
                "slot": int(s["slot"]),
                "port": port,
                "label": str(s.get("label") or f"TK #{s['slot']} (:{port})"),
                "base_url": str(s.get("base_url") or f"http://127.0.0.1:{port}/openai/v1"),
                "health_ok": bool(cur.get("health_ok")),
                "models_ok": bool(cur.get("models_ok")),
                "models": list(cur.get("models") or []),
                "model_count": int(cur.get("model_count") or 0),
                "fingerprint": str(cur.get("fingerprint") or ""),
                "updated_at": str(cur.get("updated_at") or ""),
                "cache_age_seconds": cur.get("cache_age_seconds"),
                "source": str(cur.get("source") or ""),
                "updated_during_sync": updated_changed or (not prev.get("models_ok") and bool(cur.get("models_ok"))),
            }
        )
    return rows


def trigger_chrome_dbsc_sync(
    proxy_dir: Path,
    *,
    target_slots: list[dict[str, Any]] | None = None,
    minimize: bool = True,
    wait_timeout_s: float = 35.0,
    if_stale_seconds: float | None = None,
    explicit_profiles: list[str] | None = None,
    chrome_exe: Path | None = None,
    user_data_dir: Path | None = None,
    launch_fn: Callable[[Path, str, str], None] | None = None,
    probe_fn: Callable[[int, str], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    stagger_s: float = 0.6,
    noop_grace_s: float = 9.0,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Tự động mở/đánh thức các Chrome profile cài tiện ích để làm mới DBSC & đẩy cookie sang Proxy.

    Luồng:
    1. Kiểm tra trạng thái hiện tại của tất cả slot Proxy đã cấu hình.
    2. Nếu `if_stale_seconds` được bật và mọi slot đều đã có model + cookie còn mới -> bỏ qua nhanh.
    3. Tìm cổng `/health` online đầu tiên làm URL kích hoạt `?ttbs_autosync=1&minimize=1`.
    4. Mở từng Chrome profile đã cài `cookie-sync-extension` (giãn nhẹ `stagger_s`).
    5. Chờ vòng lặp xác nhận các container Proxy nhận cookie tươi & nạp danh sách model thành công.
    """
    t0 = time.monotonic()
    pdir = Path(proxy_dir)
    slots = list(target_slots) if target_slots is not None else get_configured_proxy_slots(pdir)
    api_key = load_extension_api_key(pdir)
    do_probe = probe_fn or (lambda port, key: probe_proxy_slot(port, key, timeout=2.0))
    do_sleep = sleep_fn or time.sleep
    do_launch = launch_fn or _default_launch_chrome_profile

    def _emit(msg: str) -> None:
        if on_progress is not None:
            try:
                on_progress(msg)
            except Exception:
                pass

    if not slots:
        return {
            "ok": False,
            "ready_count": 0,
            "total_count": 0,
            "profiles_triggered": [],
            "slots": [],
            "chrome_path": "",
            "trigger_url": "",
            "elapsed_s": 0.0,
            "skipped_fresh": False,
            "skipped_no_extension": False,
            "message": "Chưa tìm thấy slot Proxy nào đã cấu hình (proxy.env..proxy8.env hoặc cookies*/pushed-session.json).",
        }

    before_map = _probe_all_slots(slots, api_key, do_probe)
    before_rows = _format_slot_rows(slots, before_map, before_map)

    if if_stale_seconds is not None:
        all_models_ok = all(r["models_ok"] for r in before_rows)
        all_fresh = all(
            r["cache_age_seconds"] is not None and r["cache_age_seconds"] <= float(if_stale_seconds)
            for r in before_rows
        )
        if all_models_ok and all_fresh:
            return {
                "ok": True,
                "ready_count": len(before_rows),
                "total_count": len(before_rows),
                "profiles_triggered": [],
                "slots": before_rows,
                "chrome_path": "",
                "trigger_url": "",
                "elapsed_s": round(time.monotonic() - t0, 2),
                "skipped_fresh": True,
                "skipped_no_extension": False,
                "message": f"Tất cả {len(before_rows)}/{len(before_rows)} tài khoản Proxy đã sẵn sàng và cookie còn mới.",
            }

    online_health_ports = [r["port"] for r in before_rows if r["health_ok"]]
    if not online_health_ports:
        return {
            "ok": False,
            "ready_count": 0,
            "total_count": len(before_rows),
            "profiles_triggered": [],
            "slots": before_rows,
            "chrome_path": "",
            "trigger_url": "",
            "elapsed_s": round(time.monotonic() - t0, 2),
            "skipped_fresh": False,
            "skipped_no_extension": False,
            "message": "Chưa có container Proxy nào phản hồi /health (:4981–:4988). Hãy khởi động Docker Proxy trước.",
        }

    ext_dir = pdir / EXTENSION_DIR_NAME
    profiles = discover_chrome_sync_profiles(
        user_data_dir=user_data_dir,
        extension_dir=ext_dir,
        explicit_profiles=explicit_profiles,
    )
    resolved_chrome = chrome_exe if chrome_exe is not None else find_chrome_executable()

    if not profiles or resolved_chrome is None:
        # Hỗ trợ sạch cho người dùng Firefox (không cài extension Chrome):
        # nếu có container vẫn đang Init(), chờ nhanh vài giây xem /openai/v1/models đã lên chưa.
        cur_map = before_map
        if not all(bool((cur_map.get(int(s["port"])) or {}).get("models_ok")) for s in slots):
            fallback_wait = min(10.0, max(0.0, float(wait_timeout_s)))
            deadline = time.monotonic() + fallback_wait
            while time.monotonic() < deadline:
                do_sleep(1.5)
                cur_map = _probe_all_slots(slots, api_key, do_probe)
                if all(bool((cur_map.get(int(s["port"])) or {}).get("models_ok")) for s in slots):
                    break
        cur_rows = _format_slot_rows(slots, cur_map, before_map)
        ready_cnt = sum(1 for r in cur_rows if r["models_ok"])
        reason = (
            "Không tìm thấy trình duyệt Google Chrome (chrome.exe)."
            if resolved_chrome is None
            else "Chưa phát hiện Chrome profile nào cài tiện ích cookie-sync-extension."
        )
        ok_now = ready_cnt == len(cur_rows)
        msg = (
            f"{reason} Tuy nhiên cả {ready_cnt}/{len(cur_rows)} tài khoản Proxy đã sẵn sàng."
            if ok_now
            else f"{reason} Hiện chỉ có {ready_cnt}/{len(cur_rows)} tài khoản Proxy sẵn sàng."
        )
        return {
            "ok": ok_now,
            "ready_count": ready_cnt,
            "total_count": len(cur_rows),
            "profiles_triggered": [],
            "slots": cur_rows,
            "chrome_path": str(resolved_chrome or ""),
            "trigger_url": "",
            "elapsed_s": round(time.monotonic() - t0, 2),
            "skipped_fresh": False,
            "skipped_no_extension": True,
            "message": msg,
        }

    trigger_port = online_health_ports[0]
    min_flag = "1" if minimize else "0"
    trigger_url = f"http://127.0.0.1:{trigger_port}/health?ttbs_autosync=1&minimize={min_flag}&ts={int(time.time())}"

    _emit(
        f"Dang mo {len(profiles)} Chrome profile de tu dong lam moi DBSC & day cookie "
        f"(cong kich hoat :{trigger_port})..."
    )

    launched_profiles: list[dict[str, Any]] = []
    launch_errors: list[str] = []
    for idx, prof in enumerate(profiles):
        p_dir = str(prof["profile_dir"])
        p_name = str(prof.get("display_name") or p_dir)
        try:
            do_launch(resolved_chrome, p_dir, trigger_url)
            launched_profiles.append(prof)
            _emit(f"  [{idx + 1}/{len(profiles)}] Da kich hoat Chrome: {p_dir} ({p_name})")
        except Exception as exc:
            launch_errors.append(f"{p_dir}: {exc}")
        if idx < len(profiles) - 1 and stagger_s > 0:
            do_sleep(stagger_s)

    initially_ready_ports = {r["port"] for r in before_rows if r["models_ok"]}
    cur_map = before_map
    poll_start = time.monotonic()
    deadline = poll_start + max(2.0, float(wait_timeout_s))
    effective_noop_grace = min(max(2.0, float(noop_grace_s)), max(2.0, float(wait_timeout_s)))

    while True:
        elapsed_poll = time.monotonic() - poll_start
        if elapsed_poll < 1.5 and time.monotonic() < deadline:
            do_sleep(min(1.5 - elapsed_poll, max(0.1, deadline - time.monotonic())))
        cur_map = _probe_all_slots(slots, api_key, do_probe)
        elapsed_poll = time.monotonic() - poll_start

        all_done = True
        for s in slots:
            port = int(s["port"])
            cur = cur_map.get(port) or {}
            prev = before_map.get(port) or {}
            if not cur.get("models_ok"):
                all_done = False
                break
            if port in initially_ready_ports:
                # Nếu slot ban đầu đã có model, đợi thấy updated_at đổi mới (cookie vừa được cập nhật)
                # hoặc hết thời gian chờ noop_grace_s (khi Go Proxy trả noop hợp lệ do token chưa đổi).
                updated_changed = bool(cur.get("updated_at") and cur.get("updated_at") != prev.get("updated_at"))
                very_fresh = cur.get("cache_age_seconds") is not None and cur["cache_age_seconds"] <= 120
                if not updated_changed and not very_fresh and elapsed_poll < effective_noop_grace:
                    all_done = False
                    break

        if all_done:
            break
        if time.monotonic() >= deadline:
            break
        do_sleep(1.0)

    final_rows = _format_slot_rows(slots, cur_map, before_map)
    ready_cnt = sum(1 for r in final_rows if r["models_ok"])
    total_cnt = len(final_rows)
    ok_all = ready_cnt == total_cnt and total_cnt > 0

    if ok_all:
        msg = (
            f"Đã đồng bộ Chrome DBSC qua {len(launched_profiles)} profile — "
            f"tất cả {ready_cnt}/{total_cnt} tài khoản Proxy sẵn sàng!"
        )
    else:
        missing_labels = [r["label"] for r in final_rows if not r["models_ok"]]
        msg = (
            f"Đã kích hoạt {len(launched_profiles)} Chrome profile: "
            f"{ready_cnt}/{total_cnt} tài khoản sẵn sàng. Chưa lên model: {', '.join(missing_labels)}."
        )
        if launch_errors:
            msg += f" Lỗi mở Chrome: {'; '.join(launch_errors)}."
        msg += " (Nếu vừa cập nhật tiện ích, hãy vào chrome://extensions bấm Tải lại ↻ 1 lần trên các profile.)"

    return {
        "ok": ok_all,
        "ready_count": ready_cnt,
        "total_count": total_cnt,
        "profiles_triggered": [
            {"profile_dir": p["profile_dir"], "display_name": p.get("display_name", "")}
            for p in launched_profiles
        ],
        "slots": final_rows,
        "chrome_path": str(resolved_chrome),
        "trigger_url": trigger_url,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "skipped_fresh": False,
        "skipped_no_extension": False,
        "launch_errors": launch_errors,
        "message": msg,
    }


def _load_local_chrome_sync_prefs(project_root: Path) -> tuple[list[str] | None, bool]:
    """Đọc tùy chọn `openai_compat.chrome_sync_profiles` & `chrome_sync_minimize` (nếu có) từ config."""
    try:
        from ..config import load_config

        cfg = load_config(root=project_root)
        oc = cfg.get("openai_compat") or {}
        raw_profs = oc.get("chrome_sync_profiles")
        profs: list[str] | None = None
        if isinstance(raw_profs, list):
            cleaned = [str(x).strip() for x in raw_profs if str(x or "").strip()]
            if cleaned:
                profs = cleaned
        minimize = bool(oc.get("chrome_sync_minimize", True))
        return profs, minimize
    except Exception:
        return None, True


def resolve_proxy_dir_arg(raw: str, default_dir: Path) -> Path:
    """Chuẩn hóa `--proxy-dir` từ file .bat (BUG-131).

    `cmd.exe` truyền `"%~dp0"` (kết thúc bằng `\\`) thành `\\"` -> Windows hiểu là dấu nháy literal,
    khiến đường dẫn dính thêm `"` và cả các cờ phía sau (`... --wait 40`). Cắt phần rác đó,
    và nếu thư mục vẫn không tồn tại thì lùi về `default_dir` thay vì âm thầm tìm thấy 0 slot.
    """
    txt = str(raw or "").strip()
    if not txt:
        return default_dir
    if '"' in txt:
        txt = txt.split('"', 1)[0] if not txt.startswith('"') else txt.strip('"').split('"', 1)[0]
    txt = re.split(r"\s+--", txt, maxsplit=1)[0].strip().rstrip("\\/")
    if not txt:
        return default_dir
    cand = Path(txt)
    try:
        if cand.is_dir():
            return cand.resolve()
    except OSError:
        pass
    return default_dir


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(
        description="Tu dong mo cac Chrome profile cai tien ich de lam moi DBSC va day cookie sang Gemini Web Proxy."
    )
    parser.add_argument(
        "--proxy-dir",
        default="",
        help="Thu muc tools/gemini-web-proxy (mac dinh suy tu goc repo).",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=35.0,
        help="Thoi gian cho toi da (giay) de cac container Proxy nap xong model (mac dinh: 35).",
    )
    parser.add_argument(
        "--if-stale",
        type=float,
        default=None,
        help="Bo qua mo Chrome neu moi slot da co model va tuoi cookie <= so giay nay.",
    )
    parser.add_argument(
        "--no-minimize",
        action="store_true",
        help="Khong tu dong thu nho cua so Chrome moi mo sau khi dong bo xong.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Xuat ket qua dang JSON.",
    )
    args = parser.parse_args(argv)

    project_root = Path(__file__).resolve().parents[3]
    proxy_dir = resolve_proxy_dir_arg(args.proxy_dir, project_root / PROXY_DIR_REL)
    explicit_profiles, cfg_minimize = _load_local_chrome_sync_prefs(project_root)
    minimize = False if args.no_minimize else cfg_minimize

    def _printer(line: str) -> None:
        if not args.json:
            print(line, flush=True)

    result = trigger_chrome_dbsc_sync(
        proxy_dir,
        minimize=minimize,
        wait_timeout_s=args.wait,
        if_stale_seconds=args.if_stale,
        explicit_profiles=explicit_profiles,
        on_progress=_printer,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    else:
        for row in result.get("slots") or []:
            lbl = row.get("label") or f":{row.get('port')}"
            if row.get("models_ok"):
                mc = int(row.get("model_count") or 0)
                age = row.get("cache_age_seconds")
                age_note = f", tuoi cookie {age}s" if isinstance(age, int) else ""
                print(f"  [OK] {lbl} - San sang ({mc} models{age_note})", flush=True)
            elif row.get("health_ok"):
                print(f"  [CHUA CO MODEL] {lbl} - Container da bat nhung chua nhan cookie hop le", flush=True)
            else:
                print(f"  [OFFLINE] {lbl} - Container chua phan hoi /health", flush=True)
        tag = "[OK]" if result.get("ok") else "[CANH BAO]"
        print(f"{tag} {result.get('message')}", flush=True)

    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
