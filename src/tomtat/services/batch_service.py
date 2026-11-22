"""Batch service — quản lý tiến trình chạy AI hàng loạt ở tầng server."""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import threading
import time
from typing import Callable
import uuid

from .. import config as _cfg_mod
from ..checks import resolve_suspicious_status
from ..config import Config, clamp_workers, get_pool_scaling
from ..llm import (
    BaseClient,
    GeminiClient,
    MockClient,
    bind_cancel_event,
    get_key_rpd_details,
    get_rpd_status,
    lock_quota_on_disk,
    unlock_quota_on_disk,
)
from ..docx_io import DocxError
from ..llm.base import _safe_key_id
from ..pipeline import process_file
from ..state import DONE_STATUSES, STATUS_ERROR, STATUS_PENDING, FileWorkspace, discover_docx_files


def _is_unrecoverable_batch_error(err_msg: str) -> bool:
    """Trả True nếu thông báo lỗi cho thấy mọi key/model đều đã cạn RPD ngày, bị khóa thủ công hoặc lỗi cấu hình cố định."""
    low = (err_msg or "").lower()
    if not low:
        return False
    if any(k in low for k in ("tất cả", "toàn bộ", "mọi key")) and any(
        q in low for q in ("đều đã hết rpd", "hết hạn mức rpd", "đều đang bị khóa thủ công")
    ):
        return True
    if "mọi key đều đã hết rpd trên mọi model" in low:
        return True
    if "hết số dư tiền nạp trước" in low:
        return True
    if "không tồn tại hoặc tài khoản chưa được dùng" in low:
        return True
    if "chưa đặt gemini_api_key" in low:
        return True
    return False


def _client_has_available_quota(client: object) -> bool:
    """Kiểm tra client còn ít nhất 1 cặp (key, model) chưa bị đánh dấu cạn quota trong chu kỳ hiện tại."""
    if hasattr(client, "_all_configured_models") and hasattr(client, "_has_available_key"):
        try:
            models = client._all_configured_models()
            if models:
                return any(client._has_available_key(m) for m in models)
        except Exception:
            return True
    return True


def resolve_files(cfg: Config) -> dict[str, Path]:
    """Tìm tất cả các file .docx trong input và work directory."""
    files = {p.stem: p for p in discover_docx_files(cfg.input_dir)}
    if cfg.work_dir.exists():
        for d in sorted(cfg.work_dir.iterdir()):
            if d.is_dir() and (d / "state.json").exists() and d.name not in files:
                ws = FileWorkspace(cfg.work_dir, d / f"{d.name}.docx")
                st = ws.load_state()
                src = Path(st.get("source_path") or (cfg.input_dir / f"{d.name}.docx"))
                if src.exists():
                    files[d.name] = src
    return files


_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT: GeminiClient | None = None
_CACHED_KEYS: list[str] = []


def make_client(cfg: Config, force_mock: bool = False):
    """Khởi tạo hoặc trả về Gemini client đã lưu trong cache (tự động đồng bộ nóng nếu thêm/bớt API key)."""
    if force_mock:
        return MockClient(cfg)
    keys = _cfg_mod.get_api_keys()
    if not keys:
        raise RuntimeError(
            "Chưa đặt GEMINI_API_KEY (trong biến môi trường, file .env hoặc api_keys.txt). "
            "Hãy cấu hình API key (xem .env.example) hoặc chạy thử với cờ --mock."
        )
    global _CACHED_CLIENT, _CACHED_KEYS
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is None:
            _CACHED_CLIENT = GeminiClient(cfg, keys)
            _CACHED_KEYS = list(keys)
        else:
            if _CACHED_KEYS != keys:
                _CACHED_CLIENT.sync_keys(keys)
                _CACHED_KEYS = list(keys)
            _CACHED_CLIENT.sync_config(cfg)
        return _CACHED_CLIENT


def get_live_client_if_any(cfg: Config | None = None) -> GeminiClient | None:
    """Trả về GeminiClient đang chạy trong RAM (nếu đã được khởi tạo), đồng bộ nóng keys/config nếu cần."""
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is None:
            return None
        keys = _cfg_mod.get_api_keys()
        if keys and _CACHED_KEYS != keys:
            _CACHED_CLIENT.sync_keys(keys)
            _CACHED_KEYS[:] = list(keys)
        if cfg is not None:
            _CACHED_CLIENT.sync_config(cfg)
        return _CACHED_CLIENT


def _resolve_key_by_id(keys: list[str], key_id: str | None) -> str | None:
    if not key_id:
        return None
    for k in keys:
        if _safe_key_id(k) == key_id:
            return k
    return None


def get_rpd_details(cfg: Config, api_keys: list[str] | None = None) -> dict:
    """Lấy bảng trạng thái chi tiết còn/hết RPD của từng model theo từng key."""
    if api_keys is None:
        api_keys = _cfg_mod.get_api_keys()
    live = get_live_client_if_any(cfg)
    return get_key_rpd_details(cfg, api_keys=api_keys, live_client=live)


def unlock_rpd_quota(
    cfg: Config,
    *,
    key_id: str | None = None,
    model: str | None = None,
    include_disabled: bool = False,
    include_manual: bool = False,
) -> dict:
    """Mở khóa trạng thái hết RPD / strikes_429 / cooldown / khóa thủ công trên cả RAM (_CACHED_CLIENT) và đĩa."""
    keys = _cfg_mod.get_api_keys()
    target_key: str | None = None
    if key_id:
        target_key = _resolve_key_by_id(keys, key_id)
        if target_key is None:
            raise ValueError("Không tìm thấy API key cần mở khóa trong cấu hình hiện hành.")

    live = get_live_client_if_any(cfg)
    if live is not None:
        unlocked = live.unlock_quota(
            key=target_key,
            model=model,
            include_disabled=include_disabled,
            include_manual=include_manual,
        )
    else:
        unlocked = unlock_quota_on_disk(
            cfg,
            api_keys=keys,
            key=target_key,
            model=model,
            include_disabled=include_disabled,
            include_manual=include_manual,
        )

    return {
        "ok": True,
        "unlocked": unlocked,
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
        "details": get_rpd_details(cfg, api_keys=keys),
    }


def lock_rpd_quota(
    cfg: Config,
    *,
    key_id: str,
    model: str | None = None,
    permanent: bool | None = None,
    note: str = "",
) -> dict:
    """Khóa thủ công 1 API key (toàn bộ model) hoặc 1 cặp `(key, model)` trên cả RAM (_CACHED_CLIENT) và đĩa."""
    keys = _cfg_mod.get_api_keys()
    target_key = _resolve_key_by_id(keys, key_id)
    if target_key is None:
        raise ValueError("Không tìm thấy API key cần khóa trong cấu hình hiện hành.")

    model_clean = model.strip() if isinstance(model, str) and model.strip() else None
    live = get_live_client_if_any(cfg)
    if live is not None:
        locked = live.lock_quota(
            key=target_key,
            model=model_clean,
            permanent=permanent,
            note=note,
        )
    else:
        locked = lock_quota_on_disk(
            cfg,
            api_keys=keys,
            key=target_key,
            model=model_clean,
            permanent=permanent,
            note=note,
        )

    return {
        "ok": True,
        "locked": locked,
        "scope": "pair" if model_clean else "key",
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
        "details": get_rpd_details(cfg, api_keys=keys),
    }


def probe_rpd_key_model(
    cfg: Config,
    *,
    key_id: str,
    model: str,
    force_mock: bool = False,
) -> dict:
    """Gửi 1 request kiểm tra thực tế cho cặp (key_id, model) để đối chiếu với Google AI Studio."""
    if force_mock:
        raise RuntimeError("Đang chạy ở chế độ giả lập (--mock), không thể kiểm tra API thật.")
    keys = _cfg_mod.get_api_keys()
    target_key = _resolve_key_by_id(keys, key_id)
    if target_key is None:
        raise ValueError("Không tìm thấy API key cần kiểm tra trong cấu hình hiện hành.")
    client = make_client(cfg, force_mock=False)
    res = client.probe_key_model(target_key, model)
    res["key_id"] = key_id
    res["rpd_status"] = get_rpd_status(cfg, api_keys=keys)
    res["details"] = get_rpd_details(cfg, api_keys=keys)
    return res


class BatchManager:
    """Quản lý tiến trình chạy AI ở tầng server bằng ThreadPoolExecutor và hàng chờ thống nhất.

    - Giải phóng hoàn toàn kết nối HTTP của trình duyệt (tránh giới hạn 6 socket
      của Chrome khiến giao diện bị đơ/lag, không ấn được nút Duyệt hoặc Xem log).
    - Điều phối một ngân sách luồng chung (`<= allowed_workers`) cho cả chạy hàng loạt
      lẫn chạy lại từng file từ 5 nút AI: khi đã chạy đủ số luồng cho phép, yêu cầu chạy lại
      từng file sẽ vào hàng chờ và tự chạy ngay khi 1 luồng đang chạy hoàn thành (không bao giờ
      tạo thêm luồng thứ N+1).
    """

    def __init__(
        self,
        cfg: Config,
        client_factory: Callable[[Config, bool], object] | None = None,
        files_resolver: Callable[[Config], dict[str, Path]] | None = None,
    ):
        self.cfg = cfg
        self._client_factory = client_factory or make_client
        self._files_resolver = files_resolver or resolve_files
        self.lock = threading.Lock()
        self._slot_cv = threading.Condition(self.lock)
        self.is_active = False
        self.stop_requested = False
        self.total = 0
        self.done_count = 0
        self.err_count = 0
        self.stems: list[str] = []
        self.running_stems: set[str] = set()
        self.rerun_stems: dict[str, str] = {}
        self._queued_reruns: list[dict] = []
        self._rerun_jobs: dict[str, dict] = {}
        self._active_job_id_by_stem: dict[str, str] = {}
        self._recent_rerun_results: dict[str, dict] = {}
        self._batch_pending: deque[str] = deque()
        self._batch_requested_concurrency: int | None = None
        self._batch_cancelled_by_user: set[str] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._stopping_stems: set[str] = set()
        self.completed_stems: list[str] = []
        self.cancelled_stems: list[str] = []
        self.skipped_suspicious_stems: list[str] = []
        self.errors: dict[str, str] = {}
        self.retry_round: int = 0
        self.retrying_stems: list[str] = []
        self._retry_counts: dict[str, int] = {}
        self._pending_retry_stems: list[str] = []
        self._last_transient_errors: dict[str, str] = {}
        self._batch_started_epoch: float = 0.0
        self.executor: ThreadPoolExecutor | None = None

    def _is_stem_suspicious_blocked(
        self, stem: str, files_map: dict[str, Path] | None = None
    ) -> tuple[bool, list[str]]:
        """Kiểm tra nhanh file đã inspect có bị nghi hủy và chưa xác nhận hợp lệ hay không."""
        docx_path = (files_map or {}).get(stem) or (self.cfg.input_dir / f"{stem}.docx")
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        units_data = ws.load_units(copy_data=False)
        has_state = ws.state_path.exists()
        if units_data is None and not has_state:
            return False, []
        st = ws.load_state() if has_state else {}
        info = resolve_suspicious_status(st, units_data, work_dir=self.cfg.work_dir)
        return info["blocked_auto"], info["suspicious_reasons"]

    def _allowed_workers_unlocked(self, requested_concurrency: int | None = None) -> int:
        limit = clamp_workers(None, self.cfg)
        if self.is_active and self._batch_requested_concurrency:
            limit = min(limit, self._batch_requested_concurrency)
        if requested_concurrency is not None:
            limit = min(limit, clamp_workers(requested_concurrency, self.cfg))
        return max(1, limit)

    def _active_slots_unlocked(self) -> int:
        return len(self.running_stems | set(self.rerun_stems.keys()))

    def _is_stem_queued_unlocked(self, stem: str) -> bool:
        return any(j["stem"] == stem for j in self._queued_reruns)

    def _remove_queued_job_unlocked(self, job_or_stem: dict | str) -> dict | None:
        if isinstance(job_or_stem, str):
            for idx, item in enumerate(self._queued_reruns):
                if item["stem"] == job_or_stem:
                    return self._queued_reruns.pop(idx)
            return None
        target_id = job_or_stem.get("job_id")
        for idx, item in enumerate(self._queued_reruns):
            if item["job_id"] == target_id:
                return self._queued_reruns.pop(idx)
        return None

    def _record_finished_rerun(self, job: dict, payload: dict) -> None:
        with self.lock:
            stem = job["stem"]
            active_id = self._active_job_id_by_stem.get(stem)
            if active_id is not None and active_id != job["job_id"]:
                return
            if active_id == job["job_id"]:
                self._active_job_id_by_stem.pop(stem, None)
            summary = {
                "job_id": job["job_id"],
                "stem": stem,
                "step": job["step"],
                "ok": bool(payload.get("ok")),
                "cancelled": bool(payload.get("cancelled")),
                "error": payload.get("error") or "",
                "message": payload.get("message") or "",
                "label_changed": bool(payload.get("label_changed")),
                "previous_label": payload.get("previous_label", ""),
                "new_label": payload.get("new_label", ""),
                "judge_skipped_reason": payload.get("judge_skipped_reason") or "",
                "stale_steps": list(((payload.get("state") or {}).get("stale_steps")) or []),
                "completed_at": time.time(),
            }
            self._recent_rerun_results[stem] = summary
            if len(self._recent_rerun_results) > 50:
                oldest = sorted(
                    self._recent_rerun_results.items(),
                    key=lambda kv: kv[1].get("completed_at", 0.0),
                )[:-50]
                for old_k, _ in oldest:
                    self._recent_rerun_results.pop(old_k, None)
            if len(self._rerun_jobs) > 100:
                done_ids = [
                    jid for jid, j in self._rerun_jobs.items()
                    if j["done_ev"].is_set() and jid != job["job_id"]
                ]
                for jid in done_ids[:-50]:
                    self._rerun_jobs.pop(jid, None)

    def get_allowed_workers(self, requested_concurrency: int | None = None) -> int:
        with self.lock:
            return self._allowed_workers_unlocked(requested_concurrency)

    def get_active_stems(self) -> list[str]:
        """Lấy nhanh danh sách các file đang chạy AI trong RAM mà không đọc lại log hay state trên đĩa."""
        with self.lock:
            return sorted(set(self.running_stems) | set(self.rerun_stems.keys()))

    def check_stem_busy(self, stem: str) -> str | None:
        """Kiểm tra nhanh O(1) xem một file có đang chạy hoặc đang chờ lượt AI hay không."""
        with self.lock:
            if stem in self.running_stems or stem in self.rerun_stems:
                return f"File '{stem}.docx' đang được AI xử lý, vui lòng đợi hoàn tất."
            if self._is_stem_queued_unlocked(stem):
                return f"File '{stem}.docx' đang chờ lượt chạy AI, vui lòng đợi hoàn tất hoặc bấm Dừng AI."
            return None

    def get_queue_position(self, job_id: str) -> int:
        with self.lock:
            for idx, item in enumerate(self._queued_reruns, start=1):
                if item["job_id"] == job_id:
                    return idx
            return 0

    def enqueue_batch_stem(self, stem: str) -> dict:
        """Đưa một file (ví dụ file nghi hủy vừa được người dùng xác nhận hợp lệ) vào hàng đợi batch đang chạy."""
        with self._slot_cv:
            if stem in self.skipped_suspicious_stems:
                self.skipped_suspicious_stems = [s for s in self.skipped_suspicious_stems if s != stem]
            if not self.is_active or self.stop_requested:
                return {"ok": True, "enqueued_in_batch": False, "batch_active": False}
            if (
                stem in self.running_stems
                or stem in self._batch_pending
                or stem in self.completed_stems
            ):
                return {
                    "ok": True,
                    "enqueued_in_batch": True,
                    "batch_active": True,
                    "already_in_batch": True,
                }
            self._batch_cancelled_by_user.discard(stem)
            if stem in self.cancelled_stems:
                self.cancelled_stems = [s for s in self.cancelled_stems if s != stem]
            if stem in self._pending_retry_stems:
                self._pending_retry_stems = [s for s in self._pending_retry_stems if s != stem]
            if stem in self.retrying_stems:
                self.retrying_stems = [s for s in self.retrying_stems if s != stem]
            if stem in self.errors:
                self.errors.pop(stem, None)
                self.err_count = len(self.errors)
            self._batch_pending.append(stem)
            if stem not in self.stems:
                self.stems.append(stem)
            self.total = len(self.stems)
            self._slot_cv.notify_all()
            return {"ok": True, "enqueued_in_batch": True, "batch_active": True}

    def _sweep_newly_validated_suspicious_unlocked(self, files_map: dict[str, Path]) -> list[str]:
        """Quét các file nghi hủy đã được xác nhận 'valid' trong lúc batch đang chạy để tự động đưa vào hàng đợi."""
        candidates: list[str] = list(self.skipped_suspicious_stems)
        seen = set(candidates)
        for s, docx_path in files_map.items():
            if s in seen or s in self.stems or s in self.completed_stems or s in self.running_stems:
                continue
            try:
                ws = FileWorkspace(self.cfg.work_dir, docx_path)
                if not ws.state_path.exists():
                    continue
                st = ws.load_state()
                if (
                    bool(st.get("is_suspicious"))
                    and str(st.get("suspicious_decision") or "").strip().lower() == "valid"
                    and str(st.get("status") or "") not in DONE_STATUSES
                ):
                    decided_at = float(st.get("suspicious_decided_at") or 0.0)
                    if self._batch_started_epoch > 0 and decided_at >= self._batch_started_epoch - 1.0:
                        candidates.append(s)
                        seen.add(s)
            except Exception:
                continue

        newly_queued: list[str] = []
        for s in candidates:
            if s in self._batch_cancelled_by_user:
                continue
            blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
            if blocked:
                continue
            if s in self.skipped_suspicious_stems:
                self.skipped_suspicious_stems = [x for x in self.skipped_suspicious_stems if x != s]
            if (
                s not in self.running_stems
                and s not in self._batch_pending
                and s not in self.completed_stems
                and s not in self._pending_retry_stems
            ):
                try:
                    docx_path = files_map.get(s) or (self.cfg.input_dir / f"{s}.docx")
                    ws = FileWorkspace(self.cfg.work_dir, docx_path)
                    if ws.state_path.exists():
                        st = ws.load_state()
                        if str(st.get("status") or "") in DONE_STATUSES:
                            continue
                except Exception:
                    pass
                self._batch_pending.append(s)
                if s not in self.stems:
                    self.stems.append(s)
                self.total = len(self.stems)
                newly_queued.append(s)
        return newly_queued

    def start(self, stems: list[str], concurrency: int | None = None, use_mock: bool = False) -> dict:
        with self._slot_cv:
            if self.is_active:
                if self.stop_requested:
                    return {"ok": False, "message": "Tiến trình batch đang dừng, vui lòng đợi hoàn tất."}
                if not stems:
                    return {"ok": False, "message": "Danh sách file rỗng."}
                files_map = self._files_resolver(self.cfg)
                added_now: list[str] = []
                skipped_susp: list[str] = []
                for s in stems:
                    blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                    if blocked:
                        skipped_susp.append(s)
                        if (
                            s not in self.skipped_suspicious_stems
                            and s not in self.running_stems
                            and s not in self._batch_pending
                            and s not in self.completed_stems
                        ):
                            self.skipped_suspicious_stems.append(s)
                        continue
                    if s in self.skipped_suspicious_stems:
                        self.skipped_suspicious_stems = [x for x in self.skipped_suspicious_stems if x != s]
                    if (
                        s not in self.running_stems
                        and s not in self._batch_pending
                        and s not in self.completed_stems
                    ):
                        self._batch_cancelled_by_user.discard(s)
                        if s in self.cancelled_stems:
                            self.cancelled_stems = [x for x in self.cancelled_stems if x != s]
                        if s in self._pending_retry_stems:
                            self._pending_retry_stems = [x for x in self._pending_retry_stems if x != s]
                        if s in self.retrying_stems:
                            self.retrying_stems = [x for x in self.retrying_stems if x != s]
                        if s in self.errors:
                            self.errors.pop(s, None)
                            self.err_count = len(self.errors)
                        self._batch_pending.append(s)
                        if s not in self.stems:
                            self.stems.append(s)
                        self.total = len(self.stems)
                        added_now.append(s)
                if not added_now and skipped_susp:
                    return {
                        "ok": False,
                        "all_suspicious_blocked": True,
                        "skipped_suspicious": skipped_susp,
                        "message": (
                            f"Tất cả {len(skipped_susp)} file đều đang ở trạng thái Nghi hủy "
                            "và chưa được xác nhận hợp lệ nên không chạy AI tự động. "
                            "Hãy xem từng file và chọn Hợp lệ trước khi chạy."
                        ),
                    }
                self._slot_cv.notify_all()
                if added_now:
                    return {
                        "ok": True,
                        "merged_into_active_batch": True,
                        "enqueued": added_now,
                        "skipped_suspicious": skipped_susp,
                        "message": f"Đã thêm {len(added_now)} file vào hàng đợi batch đang chạy.",
                    }
                return {"ok": False, "message": "Tiến trình batch đang chạy dở."}
            if not stems:
                return {"ok": False, "message": "Danh sách file rỗng."}
            self.cfg.reload()
            files_map = self._files_resolver(self.cfg)
            runnable_stems: list[str] = []
            skipped_susp: list[str] = []
            for s in stems:
                blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                if blocked:
                    skipped_susp.append(s)
                else:
                    runnable_stems.append(s)

            if not runnable_stems:
                return {
                    "ok": False,
                    "all_suspicious_blocked": True,
                    "skipped_suspicious": skipped_susp,
                    "message": (
                        f"Tất cả {len(skipped_susp)} file đều đang ở trạng thái Nghi hủy "
                        "và chưa được xác nhận hợp lệ nên không chạy AI tự động. "
                        "Hãy xem từng file và chọn Hợp lệ trước khi chạy."
                    ),
                }

            self.is_active = True
            self.stop_requested = False
            self.stems = list(runnable_stems)
            self.total = len(runnable_stems)
            self.done_count = 0
            self.err_count = 0
            self.running_stems = set()
            self._batch_pending = deque(runnable_stems)
            self._batch_cancelled_by_user.clear()
            self.completed_stems = []
            self.cancelled_stems = []
            self.skipped_suspicious_stems = list(skipped_susp)
            self.errors = {}
            self.retry_round = 0
            self.retrying_stems = []
            self._retry_counts = {}
            self._pending_retry_stems = []
            self._last_transient_errors = {}
            self._batch_started_epoch = time.time()
            scaling = get_pool_scaling(self.cfg)
            # Luôn kẹp theo trần cứng max_workers (chặn cả khi gọi API trực tiếp với concurrency lớn)
            requested_conc = clamp_workers(concurrency, self.cfg)
            self._batch_requested_concurrency = requested_conc
            eff_concurrency = max(1, min(requested_conc, len(runnable_stems)))
            from ..llm.base import _effective_semaphore_limit
            BaseClient.ensure_concurrency_limit(
                _effective_semaphore_limit(self.cfg, scaling, requested_workers=requested_conc)
            )
            self.executor = ThreadPoolExecutor(max_workers=max(1, requested_conc), thread_name_prefix="tomtat_batch")
            self._slot_cv.notify_all()

        threading.Thread(target=self._run_all, args=(runnable_stems, use_mock), daemon=True).start()
        skip_note = (
            f" (bỏ qua {len(skipped_susp)} file nghi hủy chờ bạn xem và xác nhận)"
            if skipped_susp
            else ""
        )
        return {
            "ok": True,
            "skipped_suspicious": skipped_susp,
            "message": (
                f"Đã khởi động xử lý {len(runnable_stems)} file trên {eff_concurrency} luồng "
                f"(pool {scaling['key_count']} keys){skip_note}."
            ),
        }

    def _handle_process_one_result_unlocked(
        self,
        stem: str,
        res: dict | None,
        exc_caught: Exception | None,
        client: object,
        max_auto_retries: int,
    ) -> None:
        if stem in self.retrying_stems:
            self.retrying_stems = [s for s in self.retrying_stems if s != stem]

        if isinstance(res, dict) and res.get("cancelled"):
            if stem not in self.cancelled_stems:
                self.cancelled_stems.append(stem)
            return

        if isinstance(res, dict) and res.get("suspicious_blocked"):
            if stem not in self.skipped_suspicious_stems:
                self.skipped_suspicious_stems.append(stem)
            if stem in self.stems:
                self.stems = [s for s in self.stems if s != stem]
                self.total = len(self.stems)
            return

        err_msg = ""
        st: dict = {}
        if exc_caught is not None:
            err_msg = str(exc_caught)
        elif isinstance(res, dict):
            st = res.get("state") or {}
            if res.get("error"):
                err_msg = str(res.get("error") or "")

        if err_msg:
            is_docx_or_validation = isinstance(exc_caught, DocxError) or bool(
                isinstance(res, dict)
                and (
                    res.get("validation_error")
                    or (st and str(st.get("status") or "") not in ("", STATUS_ERROR))
                )
            )
            retries_so_far = self._retry_counts.get(stem, 0)
            can_retry = (
                not self.stop_requested
                and stem not in self._batch_cancelled_by_user
                and not is_docx_or_validation
                and retries_so_far < max_auto_retries
                and not _is_unrecoverable_batch_error(err_msg)
                and _client_has_available_quota(client)
            )
            if can_retry:
                self._retry_counts[stem] = retries_so_far + 1
                self._last_transient_errors[stem] = err_msg
                if stem not in self._pending_retry_stems:
                    self._pending_retry_stems.append(stem)
                return

            self.errors[stem] = err_msg
            self.err_count = len(self.errors)
            return

        # Trường hợp không văng lỗi API nhưng bài vẫn dừng ở trạng thái 'chưa xử lý' do còn lỗi cơ học
        # sau các vòng tự sửa trong 1 lượt chạy -> cho phép thử lại tối đa 1 vòng hồi phục cuối batch.
        st_status = str(st.get("status") or "")
        n_mech_errors = int(((st.get("checks") or {}).get("n_errors")) or 0)
        has_abstract = bool(str(((st.get("abstract") or {}).get("text")) or "").strip())
        retries_so_far = self._retry_counts.get(stem, 0)
        if (
            st_status == STATUS_PENDING
            and has_abstract
            and n_mech_errors > 0
            and retries_so_far < min(1, max_auto_retries)
            and not self.stop_requested
            and stem not in self._batch_cancelled_by_user
            and _client_has_available_quota(client)
        ):
            self._retry_counts[stem] = retries_so_far + 1
            self._last_transient_errors[stem] = f"Còn {n_mech_errors} lỗi kiểm tra cơ học, tự động chạy lại vòng bổ sung."
            if stem not in self._pending_retry_stems:
                self._pending_retry_stems.append(stem)
            return

        if stem in self.errors:
            self.errors.pop(stem, None)
            self.err_count = len(self.errors)
        self._last_transient_errors.pop(stem, None)
        if stem not in self.completed_stems:
            self.completed_stems.append(stem)
            self.done_count += 1

    def _run_all(self, stems: list[str], use_mock: bool):
        files_map = self._files_resolver(self.cfg)
        client = self._client_factory(self.cfg, force_mock=use_mock)
        raw_retries = self.cfg.get("batch_auto_retries", 3)
        try:
            max_auto_retries = max(0, int(raw_retries))
        except (TypeError, ValueError):
            max_auto_retries = 3
        raw_cooldown = self.cfg.get("batch_retry_cooldown_s", 3.0)
        try:
            retry_cooldown_s = max(0.0, float(raw_cooldown))
        except (TypeError, ValueError):
            retry_cooldown_s = 3.0

        def _process_one(stem: str, cancel_ev: threading.Event):
            res: dict | None = None
            exc_caught: Exception | None = None
            try:
                if cancel_ev.is_set() or self.stop_requested:
                    with self._slot_cv:
                        if stem in self.retrying_stems:
                            self.retrying_stems = [s for s in self.retrying_stems if s != stem]
                        if stem not in self.cancelled_stems:
                            self.cancelled_stems.append(stem)
                    return
                docx_path = files_map.get(stem) or (self.cfg.input_dir / f"{stem}.docx")
                with bind_cancel_event(cancel_ev):
                    res = process_file(
                        docx_path,
                        self.cfg,
                        client,
                        force=True,
                        ignore_mismatch=False,
                        skip_suspicious=True,
                    )
            except Exception as e:
                exc_caught = e
            finally:
                with self._slot_cv:
                    if not (cancel_ev.is_set() or self.stop_requested):
                        self._handle_process_one_result_unlocked(
                            stem,
                            res,
                            exc_caught,
                            client,
                            max_auto_retries,
                        )
                    elif isinstance(res, dict) and res.get("cancelled"):
                        if stem not in self.cancelled_stems:
                            self.cancelled_stems.append(stem)
                    self.running_stems.discard(stem)
                    self._cancel_events.pop(stem, None)
                    self._stopping_stems.discard(stem)
                    self._slot_cv.notify_all()

        # Điều phối từng file qua pool dùng chung: luôn nhường lượt cho các file đang chờ từ 5 nút AI
        # và tuyệt đối không vượt tổng số luồng cho phép (running_stems + rerun_stems <= allowed_workers).
        in_flight: set[Future] = set()
        while True:
            done_futs = {f for f in in_flight if f.done()}
            if done_futs:
                for f in done_futs:
                    try:
                        f.result()
                    except Exception:
                        pass
                in_flight.difference_update(done_futs)

            with self._slot_cv:
                if self.stop_requested:
                    self._batch_pending.clear()
                    self._pending_retry_stems.clear()
                    self.retrying_stems.clear()
                    if not in_flight:
                        break
                else:
                    if self._batch_cancelled_by_user:
                        if self._batch_pending:
                            self._batch_pending = deque(
                                s for s in self._batch_pending
                                if s not in self._batch_cancelled_by_user
                            )
                        if self._pending_retry_stems:
                            self._pending_retry_stems = [
                                s for s in self._pending_retry_stems
                                if s not in self._batch_cancelled_by_user
                            ]
                    if not self._batch_pending and not in_flight:
                        files_map = self._files_resolver(self.cfg)
                        self._sweep_newly_validated_suspicious_unlocked(files_map)
                    if not self._batch_pending and not in_flight and self._pending_retry_stems:
                        if not _client_has_available_quota(client):
                            for s in list(self._pending_retry_stems):
                                self.errors[s] = self._last_transient_errors.get(
                                    s, "Toàn bộ API key đã hết hạn mức RPD trong ngày."
                                )
                            self._pending_retry_stems.clear()
                            self.retrying_stems.clear()
                            self.err_count = len(self.errors)
                        else:
                            retry_batch = [
                                s for s in self._pending_retry_stems
                                if s not in self._batch_cancelled_by_user
                                and s not in self.completed_stems
                            ]
                            self._pending_retry_stems.clear()
                            if retry_batch:
                                self.retry_round += 1
                                self.retrying_stems = list(retry_batch)
                                client_backoff = float(getattr(client, "backoff_max", 0.0) or 0.0)
                                eff_cooldown = retry_cooldown_s if client_backoff > 0.5 else 0.0
                                if eff_cooldown > 0 and not self.stop_requested:
                                    self._slot_cv.wait(timeout=eff_cooldown)
                                if not self.stop_requested:
                                    for s in retry_batch:
                                        if (
                                            s not in self._batch_cancelled_by_user
                                            and s not in self._batch_pending
                                            and s not in self.running_stems
                                            and s not in self.completed_stems
                                        ):
                                            self._batch_pending.append(s)
                    if not self._batch_pending and not in_flight:
                        break
                    allowed = self._allowed_workers_unlocked()
                    exec_cap = self.executor._max_workers if self.executor else allowed
                    while (
                        not self.stop_requested
                        and self._batch_pending
                        and not self._queued_reruns
                        and self._active_slots_unlocked() < allowed
                        and len(self.running_stems) < exec_cap
                    ):
                        # Nếu đang có file ở vòng retry >= 2 đang chạy thì giữ 1 luồng để tránh va chạm 429 QPS
                        if any(self._retry_counts.get(r_s, 0) >= 2 for r_s in self.running_stems):
                            break
                        chosen = None
                        for cand in self._batch_pending:
                            if (
                                cand not in self.running_stems
                                and cand not in self.rerun_stems
                                and not self._is_stem_queued_unlocked(cand)
                            ):
                                if self._retry_counts.get(cand, 0) >= 2 and len(self.running_stems) >= 1:
                                    continue
                                chosen = cand
                                break
                        if chosen is None:
                            break
                        self._batch_pending.remove(chosen)
                        self.running_stems.add(chosen)
                        cancel_ev = threading.Event()
                        self._cancel_events[chosen] = cancel_ev
                        self._stopping_stems.discard(chosen)
                        fut = self.executor.submit(_process_one, chosen, cancel_ev)
                        in_flight.add(fut)
                self._slot_cv.wait(timeout=0.05)

        for f in list(in_flight):
            try:
                f.result()
            except Exception:
                pass

        with self._slot_cv:
            self.is_active = False
            self._batch_requested_concurrency = None
            self._batch_pending.clear()
            self._pending_retry_stems.clear()
            self.retrying_stems.clear()
            self._batch_cancelled_by_user.clear()
            self.running_stems.clear()
            if self.executor:
                self.executor.shutdown(wait=False)
                self.executor = None
            self._slot_cv.notify_all()

    def try_acquire_file(self, stem: str, step: str = "") -> tuple[bool, str | None]:
        """Đăng ký khóa chạy AI đơn lẻ cho 1 file; trả về (False, lý do) nếu file đang chạy hoặc đang chờ."""
        with self._slot_cv:
            if stem in self.running_stems:
                return False, f"File '{stem}.docx' đang được AI xử lý trong tiến trình chạy hàng loạt."
            if stem in self.rerun_stems:
                return False, f"File '{stem}.docx' đang được AI xử lý. Vui lòng đợi hoàn tất."
            if self._is_stem_queued_unlocked(stem):
                return False, f"File '{stem}.docx' đang chờ lượt chạy AI. Vui lòng đợi hoàn tất."
            self.rerun_stems[stem] = step or "all"
            self._cancel_events[stem] = threading.Event()
            self._stopping_stems.discard(stem)
            self._slot_cv.notify_all()
            return True, None

    def reserve_rerun(
        self,
        stem: str,
        step: str = "",
        *,
        concurrency: int | None = None,
    ) -> tuple[bool, str | None, dict | None]:
        """Đăng ký chạy lại AI cho 1 file theo đúng ngân sách luồng dùng chung.

        - Nếu còn slot trống và chưa có file nào đợi trước: chiếm ngay 1 slot chạy (`rerun_stems`).
        - Nếu đang chạy đủ số luồng cho phép: đưa vào hàng chờ FIFO (`_queued_reruns`), không tạo luồng phụ.
        """
        with self._slot_cv:
            if stem in self.running_stems:
                return False, f"File '{stem}.docx' đang được AI xử lý trong tiến trình chạy hàng loạt.", None
            if stem in self.rerun_stems:
                return False, f"File '{stem}.docx' đang được AI xử lý. Vui lòng đợi hoàn tất.", None
            if self._is_stem_queued_unlocked(stem):
                return False, f"File '{stem}.docx' đang chờ lượt chạy AI. Vui lòng đợi hoàn tất.", None

            self._recent_rerun_results.pop(stem, None)
            allowed = self._allowed_workers_unlocked(concurrency)
            can_run_now = (not self._queued_reruns) and (self._active_slots_unlocked() < allowed)
            cancel_ev = threading.Event()
            done_ev = threading.Event()
            job_id = uuid.uuid4().hex[:12]
            eff_step = step or "all"
            job = {
                "job_id": job_id,
                "stem": stem,
                "step": eff_step,
                "queued_at": time.time(),
                "cancel_ev": cancel_ev,
                "done_ev": done_ev,
                "status": "running" if can_run_now else "queued",
                "cancelled": False,
                "concurrency": concurrency,
                "result": None,
                "status_code": 200,
            }
            self._rerun_jobs[job_id] = job
            self._active_job_id_by_stem[stem] = job_id
            self._cancel_events[stem] = cancel_ev
            self._stopping_stems.discard(stem)
            if can_run_now:
                self.rerun_stems[stem] = eff_step
            else:
                self._queued_reruns.append(job)
            self._slot_cv.notify_all()

        BaseClient.ensure_concurrency_limit(allowed)
        return True, None, job

    def abort_unstarted_rerun(self, job_id: str) -> None:
        """Hủy đăng ký job rerun khi gặp lỗi trước lúc bắt đầu thực thi (ví dụ thiếu API key)."""
        with self._slot_cv:
            job = self._rerun_jobs.pop(job_id, None)
            if not job:
                return
            stem = job["stem"]
            cancel_ev = job["cancel_ev"]
            if self._active_job_id_by_stem.get(stem) == job_id:
                self._active_job_id_by_stem.pop(stem, None)
                self.rerun_stems.pop(stem, None)
            self._remove_queued_job_unlocked(job)
            if self._cancel_events.get(stem) is cancel_ev:
                self._cancel_events.pop(stem, None)
                self._stopping_stems.discard(stem)
            job["done_ev"].set()
            self._slot_cv.notify_all()

    def run_rerun_job(
        self,
        job: dict,
        runner: Callable[[threading.Event], tuple[dict, int]],
        on_cancelled: Callable[[], tuple[dict, int]],
    ) -> tuple[dict, int]:
        """Chờ đến lượt (nếu đang xếp hàng), chạy `runner(cancel_ev)` và giải phóng slot an toàn."""
        stem = job["stem"]
        cancel_ev: threading.Event = job["cancel_ev"]
        acquired_slot = (job["status"] == "running")
        concurrency = job.get("concurrency")
        try:
            if not acquired_slot:
                with self._slot_cv:
                    while True:
                        if cancel_ev.is_set() or job.get("cancelled"):
                            self._remove_queued_job_unlocked(job)
                            if self._cancel_events.get(stem) is cancel_ev:
                                self._cancel_events.pop(stem, None)
                                self._stopping_stems.discard(stem)
                            job["status"] = "cancelled"
                            self._slot_cv.notify_all()
                            break
                        allowed = self._allowed_workers_unlocked(concurrency)
                        is_head = bool(
                            self._queued_reruns
                            and self._queued_reruns[0]["job_id"] == job["job_id"]
                        )
                        if is_head and self._active_slots_unlocked() < allowed:
                            self._queued_reruns.pop(0)
                            self.rerun_stems[stem] = job["step"]
                            job["status"] = "running"
                            acquired_slot = True
                            self._slot_cv.notify_all()
                            break
                        self._slot_cv.wait(timeout=0.1)

            if not acquired_slot:
                payload, code = on_cancelled()
                job["result"] = payload
                job["status_code"] = code
                self._record_finished_rerun(job, payload)
                return payload, code

            if cancel_ev.is_set() or job.get("cancelled"):
                payload, code = on_cancelled()
                job["status"] = "cancelled"
                job["result"] = payload
                job["status_code"] = code
                self._record_finished_rerun(job, payload)
                return payload, code

            payload, code = runner(cancel_ev)
            job["status"] = (
                "cancelled"
                if payload.get("cancelled")
                else ("done" if payload.get("ok") else "error")
            )
            job["result"] = payload
            job["status_code"] = code
            self._record_finished_rerun(job, payload)
            return payload, code
        except Exception as exc:  # noqa: BLE001
            err_payload = {"error": str(exc)}
            job["status"] = "error"
            job["result"] = err_payload
            job["status_code"] = 500
            self._record_finished_rerun(job, err_payload)
            return err_payload, 500
        finally:
            with self._slot_cv:
                if acquired_slot and self._active_job_id_by_stem.get(stem) in (None, job["job_id"]):
                    self.rerun_stems.pop(stem, None)
                else:
                    self._remove_queued_job_unlocked(job)
                if self._cancel_events.get(stem) is cancel_ev:
                    self._cancel_events.pop(stem, None)
                    self._stopping_stems.discard(stem)
                if self._active_job_id_by_stem.get(stem) == job["job_id"]:
                    self._active_job_id_by_stem.pop(stem, None)
                self._slot_cv.notify_all()
            job["done_ev"].set()

    def get_cancel_event(self, stem: str) -> threading.Event | None:
        """Lấy Event hủy gắn với một file đang chạy hoặc đang chờ (nếu có)."""
        with self.lock:
            return self._cancel_events.get(stem)

    def release_file(self, stem: str) -> None:
        """Giải phóng khóa chạy AI đơn lẻ cho 1 file."""
        with self._slot_cv:
            self.rerun_stems.pop(stem, None)
            self._remove_queued_job_unlocked(stem)
            self._cancel_events.pop(stem, None)
            self._stopping_stems.discard(stem)
            self._slot_cv.notify_all()

    def stop_file(self, stem: str) -> dict:
        """Gửi yêu cầu dừng tiến trình AI đang chạy hoặc đang chờ lượt cho một file cụ thể."""
        with self._slot_cv:
            queued_job = self._remove_queued_job_unlocked(stem)
            if queued_job is not None:
                queued_job["cancelled"] = True
                queued_job["cancel_ev"].set()
                if stem in self._batch_pending or stem in self._pending_retry_stems:
                    self._batch_cancelled_by_user.add(stem)
                    if stem in self._pending_retry_stems:
                        self._pending_retry_stems = [s for s in self._pending_retry_stems if s != stem]
                    if stem in self.retrying_stems:
                        self.retrying_stems = [s for s in self.retrying_stems if s != stem]
                    if stem not in self.cancelled_stems:
                        self.cancelled_stems.append(stem)
                self._cancel_events.pop(stem, None)
                self._stopping_stems.discard(stem)
                self._slot_cv.notify_all()
                return {
                    "ok": True,
                    "stem": stem,
                    "stopped": True,
                    "was_queued": True,
                    "message": f"Đã hủy chờ lượt chạy AI cho {stem}.docx.",
                }
            if stem in self._pending_retry_stems:
                self._batch_cancelled_by_user.add(stem)
                self._pending_retry_stems = [s for s in self._pending_retry_stems if s != stem]
                if stem in self.retrying_stems:
                    self.retrying_stems = [s for s in self.retrying_stems if s != stem]
                if stem not in self.cancelled_stems:
                    self.cancelled_stems.append(stem)
                self._slot_cv.notify_all()
                return {
                    "ok": True,
                    "stem": stem,
                    "stopped": True,
                    "was_queued": True,
                    "message": f"Đã hủy lượt tự chạy lại AI cho {stem}.docx.",
                }
            ev = self._cancel_events.get(stem)
            is_running = (stem in self.running_stems) or (stem in self.rerun_stems)
            if ev is not None or is_running:
                if ev is None:
                    ev = threading.Event()
                    self._cancel_events[stem] = ev
                ev.set()
                self._stopping_stems.add(stem)
                self._batch_cancelled_by_user.add(stem)
                self._slot_cv.notify_all()
                return {
                    "ok": True,
                    "stem": stem,
                    "stopped": True,
                    "message": f"Đã gửi yêu cầu dừng chạy AI cho {stem}.docx.",
                }
            return {
                "ok": True,
                "stem": stem,
                "stopped": False,
                "message": f"File {stem}.docx hiện không có tiến trình AI nào đang chạy.",
            }

    def stop(self) -> dict:
        with self._slot_cv:
            if self.is_active:
                self.stop_requested = True
            self._batch_pending.clear()
            self._pending_retry_stems.clear()
            self.retrying_stems.clear()
            active_stems = sorted(set(self.running_stems) | set(self.rerun_stems))
            queued_stems: list[str] = []
            while self._queued_reruns:
                q_job = self._queued_reruns.pop(0)
                q_stem = q_job["stem"]
                queued_stems.append(q_stem)
                q_job["cancelled"] = True
                q_job["cancel_ev"].set()
                self._cancel_events.pop(q_stem, None)
                self._stopping_stems.discard(q_stem)
            for stem in active_stems:
                ev = self._cancel_events.get(stem)
                if ev is None:
                    ev = threading.Event()
                    self._cancel_events[stem] = ev
                ev.set()
                self._stopping_stems.add(stem)
            self._slot_cv.notify_all()
            all_stopped = sorted(set(active_stems) | set(queued_stems))
            return {
                "ok": True,
                "stopped_stems": all_stopped,
                "message": "Đã gửi tín hiệu dừng tới các luồng AI.",
            }

    def status(self) -> dict:
        with self.lock:
            running_list = list(self.running_stems)
            rerun_dict = dict(self.rerun_stems)
            stopping_list = sorted(self._stopping_stems)
            stems_list = list(self.stems)
            completed_list = list(self.completed_stems)
            cancelled_list = list(self.cancelled_stems)
            skipped_suspicious_list = list(self.skipped_suspicious_stems)
            errors_dict = dict(self.errors)
            is_active = self.is_active
            total = self.total
            done_count = self.done_count
            err_count = self.err_count
            stopped = self.stop_requested
            retry_round = self.retry_round
            retrying_list = list(self.retrying_stems)
            pending_retry_list = list(self._pending_retry_stems)
            allowed_workers = self._allowed_workers_unlocked()
            queued_reruns = [
                {
                    "job_id": j["job_id"],
                    "stem": j["stem"],
                    "step": j["step"],
                    "position": idx,
                    "queued_at": j["queued_at"],
                }
                for idx, j in enumerate(self._queued_reruns, start=1)
            ]
            batch_pending_count = len(self._batch_pending)
            recent_results = {k: dict(v) for k, v in self._recent_rerun_results.items()}

        running_steps: dict[str, str] = {}
        running_updated: dict[str, str] = {}
        for s in running_list:
            try:
                ws = FileWorkspace(self.cfg.work_dir, self.cfg.input_dir / f"{s}.docx")
                st = ws.load_state()
                running_steps[s] = str(st.get("current_step") or "")
                running_updated[s] = str(st.get("updated_at") or "")
            except Exception:
                pass

        rerun_steps: dict[str, str] = {}
        for s, fallback_step in rerun_dict.items():
            try:
                ws = FileWorkspace(self.cfg.work_dir, self.cfg.input_dir / f"{s}.docx")
                st = ws.load_state()
                rerun_steps[s] = str(st.get("current_step") or fallback_step or "")
                if s not in running_updated:
                    running_updated[s] = str(st.get("updated_at") or "")
            except Exception:
                rerun_steps[s] = str(fallback_step or "")

        all_running = sorted(set(running_list) | set(rerun_dict.keys()))
        all_running_steps = {**rerun_steps, **running_steps}
        queued_stems = [q["stem"] for q in queued_reruns]
        queued_steps = {q["stem"]: q["step"] for q in queued_reruns}
        queued_positions = {q["stem"]: q["position"] for q in queued_reruns}

        keys = _cfg_mod.get_api_keys()
        scaling = get_pool_scaling(self.cfg, api_keys=keys)
        return {
            "active": is_active,
            "total": total,
            "done_count": done_count,
            "err_count": err_count,
            "retry_round": retry_round,
            "retrying_stems": retrying_list,
            "pending_retry_stems": pending_retry_list,
            "pending_retry_count": len(pending_retry_list),
            "stems": stems_list,
            "running": running_list,
            "running_steps": running_steps,
            "running_updated": running_updated,
            "rerun_running": list(rerun_dict.keys()),
            "rerun_steps": rerun_steps,
            "all_running": all_running,
            "all_running_steps": all_running_steps,
            "allowed_workers": allowed_workers,
            "active_worker_count": len(all_running),
            "queued_reruns": queued_reruns,
            "queued_rerun_stems": queued_stems,
            "queued_rerun_steps": queued_steps,
            "queued_rerun_positions": queued_positions,
            "batch_pending_count": batch_pending_count,
            "recent_rerun_results": recent_results,
            "stopping_stems": stopping_list,
            "completed": completed_list,
            "cancelled": cancelled_list,
            "skipped_suspicious": skipped_suspicious_list,
            "errors": errors_dict,
            "stopped": stopped,
            "api_key_count": len(keys),
            "pool_scaling": scaling,
            "rpd_status": get_rpd_status(self.cfg, api_keys=keys),
        }
