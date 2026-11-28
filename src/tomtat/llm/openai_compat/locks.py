"""Quản lý khóa tạm tài khoản Proxy Web trên đĩa (`work/proxy_locked_accounts.json`) có hỗ trợ hẹn giờ mở khóa."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time

from ...config import PROJECT_ROOT, get_openai_compat_config
from .probe import _proxy_label, _proxy_short_tag

_PROXY_LOCK_FILE_LOCK = threading.RLock()
PROXY_LOCKS_FILENAME = "proxy_locked_accounts.json"


def normalize_proxy_url(url: str | None) -> str:
    """Chuẩn hóa URL tài khoản Proxy để làm khóa nhất quán."""
    return str(url or "").strip().rstrip("/")


def resolve_proxy_locks_path(cfg: dict | None) -> Path:
    """Xác định đường dẫn file lưu danh sách tài khoản Proxy đang khóa tạm (`work/proxy_locked_accounts.json`)."""
    if cfg is not None and hasattr(cfg, "work_dir"):
        try:
            wd = getattr(cfg, "work_dir")
            if wd is not None:
                return Path(wd) / PROXY_LOCKS_FILENAME
        except Exception:
            pass
    if isinstance(cfg, dict):
        paths = cfg.get("paths")
        if isinstance(paths, dict) and paths.get("work"):
            work_p = Path(str(paths["work"]))
            if not work_p.is_absolute():
                root_p = Path(getattr(cfg, "root", PROJECT_ROOT))
                work_p = root_p / work_p
            return work_p / PROXY_LOCKS_FILENAME
    return PROJECT_ROOT / "work" / PROXY_LOCKS_FILENAME


def _parse_iso_local_to_epoch(raw: str) -> tuple[str, float]:
    """Chuyển chuỗi thời gian ISO (theo giờ máy cục bộ hoặc có múi giờ) thành `(iso_local, epoch)`."""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("Thời điểm hẹn giờ mở khóa không được để trống.")
    if s.endswith("Z"):
        s_parse = s[:-1] + "+00:00"
    else:
        s_parse = s
    try:
        dt = datetime.fromisoformat(s_parse)
    except ValueError as exc:
        raise ValueError(f"Định dạng thời điểm hẹn giờ mở khóa không hợp lệ: '{raw}'.") from exc
    if dt.tzinfo is not None:
        local_dt = dt.astimezone()
        epoch = local_dt.timestamp()
        iso_local = local_dt.replace(tzinfo=None).isoformat(timespec="seconds")
    else:
        epoch = dt.timestamp()
        iso_local = dt.isoformat(timespec="seconds")
    return iso_local, float(epoch)


def format_unlock_at_vi(unlock_at_epoch: float | None, now: float | None = None) -> str:
    """Định dạng mốc giờ mở khóa thân thiện tiếng Việt (vd: '22:30 hôm nay', '08:15 ngày mai', '22:30 30/11')."""
    if unlock_at_epoch is None:
        return ""
    try:
        target_dt = datetime.fromtimestamp(float(unlock_at_epoch))
        now_dt = datetime.fromtimestamp(time.time() if now is None else float(now))
    except Exception:
        return ""
    hhmm = target_dt.strftime("%H:%M")
    delta_days = (target_dt.date() - now_dt.date()).days
    if delta_days == 0:
        return f"{hhmm} hôm nay"
    if delta_days == 1:
        return f"{hhmm} ngày mai"
    return f"{hhmm} {target_dt.strftime('%d/%m')}"


def format_remaining_vi(seconds: float) -> str:
    """Định dạng thời gian còn lại (vd: '2g15p', '45p', '30s')."""
    s = max(1, int(round(float(seconds or 0.0))))
    h = s // 3600
    m = (s % 3600) // 60
    r = s % 60
    if h > 0:
        return f"{h}g{m:02d}p" if m > 0 else f"{h}g"
    if m > 0:
        return f"{m}p{r:02d}s" if (m < 5 and r > 0) else f"{m}p"
    return f"{r}s"


def _save_proxy_locks_unlocked(lock_path: Path, locks_map: dict[str, dict]) -> None:
    """Ghi nguyên tử file `proxy_locked_accounts.json` xuống đĩa (gọi trong `_PROXY_LOCK_FILE_LOCK`)."""
    try:
        if not locks_map:
            if lock_path.exists():
                lock_path.unlink(missing_ok=True)
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "locked": {u: dict(meta) for u, meta in sorted(locks_map.items()) if u},
        }
        tmp = lock_path.with_name(f".{lock_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, lock_path)
                break
            except PermissionError:
                if attempt == 3:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.01 * (attempt + 1))
    except Exception:
        pass


def _load_proxy_locks_unlocked(
    lock_path: Path,
    *,
    now: float | None = None,
    prune_expired: bool = True,
) -> tuple[dict[str, dict], list[str]]:
    """Đọc danh sách tài khoản Proxy đang khóa tạm, tự dọn các mục đã tới hạn mở khóa."""
    cur_now = time.time() if now is None else float(now)
    out: dict[str, dict] = {}
    expired: list[str] = []
    if not lock_path.exists():
        return out, expired
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return out, expired

    raw_locked = raw.get("locked") if isinstance(raw, dict) else None
    if not isinstance(raw_locked, dict):
        return out, expired

    dirty = False
    for raw_url, meta in raw_locked.items():
        if not isinstance(meta, dict):
            dirty = True
            continue
        u = normalize_proxy_url(meta.get("base_url") or raw_url)
        if not u:
            dirty = True
            continue
        raw_epoch = meta.get("unlock_at_epoch")
        unlock_epoch: float | None = None
        unlock_iso = str(meta.get("unlock_at") or "").strip()
        if raw_epoch is not None and str(raw_epoch).strip() != "":
            try:
                unlock_epoch = float(raw_epoch)
            except (TypeError, ValueError):
                unlock_epoch = None
        if unlock_epoch is None and unlock_iso:
            try:
                unlock_iso, unlock_epoch = _parse_iso_local_to_epoch(unlock_iso)
            except ValueError:
                unlock_iso = ""
                unlock_epoch = None
        if prune_expired and unlock_epoch is not None and unlock_epoch <= cur_now:
            expired.append(u)
            dirty = True
            continue
        locked_at_epoch = 0.0
        try:
            locked_at_epoch = float(meta.get("locked_at_epoch") or 0.0)
        except (TypeError, ValueError):
            locked_at_epoch = 0.0
        locked_at = str(meta.get("locked_at") or "").strip()
        if not locked_at and locked_at_epoch > 0.0:
            try:
                locked_at = datetime.fromtimestamp(locked_at_epoch).isoformat(timespec="seconds")
            except Exception:
                locked_at = ""
        if not unlock_iso and unlock_epoch is not None:
            try:
                unlock_iso = datetime.fromtimestamp(unlock_epoch).isoformat(timespec="seconds")
            except Exception:
                unlock_iso = ""
        out[u] = {
            "base_url": u,
            "locked_at": locked_at,
            "locked_at_epoch": locked_at_epoch,
            "unlock_at": unlock_iso,
            "unlock_at_epoch": unlock_epoch,
            "note": str(meta.get("note") or "").strip()[:300],
        }

    if dirty and prune_expired:
        _save_proxy_locks_unlocked(lock_path, out)
    return out, expired


def load_proxy_account_locks(
    cfg: dict | None,
    *,
    now: float | None = None,
    prune_expired: bool = True,
) -> tuple[dict[str, dict], list[str]]:
    """Đọc trạng thái khóa tài khoản Proxy từ đĩa (trả về `(active_locks, newly_expired_urls)`)."""
    lock_path = resolve_proxy_locks_path(cfg)
    with _PROXY_LOCK_FILE_LOCK:
        return _load_proxy_locks_unlocked(lock_path, now=now, prune_expired=prune_expired)


def get_active_proxy_locks(cfg: dict | None, *, now: float | None = None) -> dict[str, dict]:
    """Trả về dict `{base_url: lock_meta}` các tài khoản Proxy hiện vẫn đang bị khóa tạm."""
    active, _ = load_proxy_account_locks(cfg, now=now, prune_expired=True)
    return active


def lock_proxy_account_on_disk(
    cfg: dict | None,
    base_url: str,
    *,
    unlock_at: str | None = None,
    unlock_at_epoch: float | None = None,
    duration_minutes: float | None = None,
    note: str = "",
    now: float | None = None,
) -> dict:
    """Khóa tạm một tài khoản Proxy (vô thời hạn hoặc kèm mốc giờ tự mở) và lưu xuống đĩa."""
    u = normalize_proxy_url(base_url)
    if not u:
        raise ValueError("Thiếu địa chỉ tài khoản Proxy cần khóa.")

    cur_now = time.time() if now is None else float(now)
    eff_epoch: float | None = None
    eff_iso = ""

    if unlock_at_epoch is not None and str(unlock_at_epoch).strip() != "":
        try:
            eff_epoch = float(unlock_at_epoch)
        except (TypeError, ValueError) as exc:
            raise ValueError("Mốc thời gian mở khóa (unlock_at_epoch) không hợp lệ.") from exc
        if eff_epoch <= cur_now:
            raise ValueError("Thời điểm hẹn giờ mở khóa phải lớn hơn thời gian hiện tại.")
        eff_iso = datetime.fromtimestamp(eff_epoch).isoformat(timespec="seconds")
    elif unlock_at is not None and str(unlock_at).strip() != "":
        eff_iso, eff_epoch = _parse_iso_local_to_epoch(str(unlock_at))
        if eff_epoch <= cur_now:
            raise ValueError("Thời điểm hẹn giờ mở khóa phải lớn hơn thời gian hiện tại.")
    elif duration_minutes is not None and str(duration_minutes).strip() != "":
        try:
            mins = float(duration_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError("Số phút hẹn giờ mở khóa không hợp lệ.") from exc
        if mins <= 0:
            raise ValueError("Thời lượng hẹn giờ mở khóa phải lớn hơn 0 phút.")
        eff_epoch = cur_now + mins * 60.0
        eff_iso = datetime.fromtimestamp(eff_epoch).isoformat(timespec="seconds")

    lock_path = resolve_proxy_locks_path(cfg)
    with _PROXY_LOCK_FILE_LOCK:
        cur, _ = _load_proxy_locks_unlocked(lock_path, now=cur_now, prune_expired=True)
        prev = cur.get(u) or {}
        locked_at_iso = str(prev.get("locked_at") or "").strip() or datetime.fromtimestamp(cur_now).isoformat(
            timespec="seconds"
        )
        locked_at_epoch = float(prev.get("locked_at_epoch") or 0.0) or cur_now
        entry = {
            "base_url": u,
            "locked_at": locked_at_iso,
            "locked_at_epoch": locked_at_epoch,
            "unlock_at": eff_iso,
            "unlock_at_epoch": eff_epoch,
            "note": str(note or "").strip()[:300],
        }
        cur[u] = entry
        _save_proxy_locks_unlocked(lock_path, cur)
    return dict(entry)


def unlock_proxy_accounts_on_disk(
    cfg: dict | None,
    base_urls: list[str] | str | None = None,
    *,
    now: float | None = None,
) -> list[str]:
    """Mở khóa một, nhiều, hoặc toàn bộ tài khoản Proxy đang khóa tạm trên đĩa."""
    cur_now = time.time() if now is None else float(now)
    targets: set[str] | None = None
    if isinstance(base_urls, str):
        norm = normalize_proxy_url(base_urls)
        targets = {norm} if norm else set()
    elif base_urls is not None:
        targets = {normalize_proxy_url(u) for u in base_urls if normalize_proxy_url(u)}

    lock_path = resolve_proxy_locks_path(cfg)
    with _PROXY_LOCK_FILE_LOCK:
        cur, _ = _load_proxy_locks_unlocked(lock_path, now=cur_now, prune_expired=True)
        if not cur:
            return []
        removed: list[str] = []
        if targets is None:
            removed = sorted(cur.keys())
            cur.clear()
        else:
            for u in list(cur.keys()):
                if u in targets:
                    cur.pop(u, None)
                    removed.append(u)
        if removed:
            _save_proxy_locks_unlocked(lock_path, cur)
        return sorted(removed)


def build_proxy_lock_reason(meta: dict | None, now: float | None = None) -> str:
    """Tạo chuỗi mô tả trạng thái khóa tạm tiếng Việt cho 1 tài khoản Proxy."""
    if not isinstance(meta, dict):
        return "Người dùng đã khóa tạm tài khoản này."
    cur_now = time.time() if now is None else float(now)
    note = str(meta.get("note") or "").strip()
    unlock_epoch = meta.get("unlock_at_epoch")
    parts: list[str] = ["Đang khóa tạm thủ công"]
    if unlock_epoch is not None:
        try:
            rem = max(0.0, float(unlock_epoch) - cur_now)
            when_str = format_unlock_at_vi(float(unlock_epoch), now=cur_now)
            if when_str:
                parts.append(f"tự mở lúc {when_str} (còn {format_remaining_vi(rem)})")
        except (TypeError, ValueError):
            pass
    else:
        parts.append("tới khi bạn tự mở lại")
    if note:
        parts.append(f"ghi chú: {note}")
    return " — ".join(parts)


def get_proxy_lock_summary(
    cfg: dict | None,
    urls: list[str] | None = None,
    *,
    now: float | None = None,
) -> dict:
    """Tổng hợp số tài khoản mở / khóa và mốc hẹn giờ tự mở sớm nhất cho danh sách URL Proxy."""
    cur_now = time.time() if now is None else float(now)
    if urls is None:
        oc = get_openai_compat_config(cfg)
        configured_urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
    else:
        configured_urls = [normalize_proxy_url(u) for u in urls if normalize_proxy_url(u)]

    active_locks = get_active_proxy_locks(cfg, now=cur_now)
    locked_urls: list[str] = []
    unlocked_urls: list[str] = []
    earliest_item: dict | None = None

    for idx, u in enumerate(configured_urls, start=1):
        meta = active_locks.get(u)
        if meta is not None:
            locked_urls.append(u)
            ue = meta.get("unlock_at_epoch")
            if ue is not None:
                try:
                    ue_f = float(ue)
                except (TypeError, ValueError):
                    ue_f = 0.0
                if ue_f > cur_now:
                    if earliest_item is None or ue_f < earliest_item["unlock_at_epoch"]:
                        earliest_item = {
                            "index": idx,
                            "base_url": u,
                            "label": _proxy_label(u),
                            "short_label": _proxy_short_tag(u, idx),
                            "unlock_at": str(meta.get("unlock_at") or ""),
                            "unlock_at_epoch": ue_f,
                            "unlock_at_vi": format_unlock_at_vi(ue_f, now=cur_now),
                            "remaining_s": round(max(0.0, ue_f - cur_now), 1),
                            "note": str(meta.get("note") or ""),
                        }
        else:
            unlocked_urls.append(u)

    total = len(configured_urls)
    all_locked = total > 0 and len(unlocked_urls) == 0
    return {
        "total_endpoints": total,
        "active_endpoints": len(unlocked_urls),
        "locked_endpoints": len(locked_urls),
        "locked_urls": locked_urls,
        "unlocked_urls": unlocked_urls,
        "all_locked": all_locked,
        "has_schedule": earliest_item is not None,
        "earliest_unlock": earliest_item,
        "locks_by_url": {u: active_locks[u] for u in locked_urls},
    }
