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
    LLMAllModelsOutageError,
    LLMAllProxyLockedError,
    LLMAntiSweepError,
    MockClient,
    OpenAICompatClient,
    bind_cancel_event,
    get_key_rpd_details,
    get_provider_summary,
    get_proxy_lock_summary,
    get_rpd_status,
    lock_quota_on_disk,
    unlock_quota_on_disk,
)
from ..llm.openai_compat import format_remaining_vi, format_unlock_at_vi
from ..docx_io import DocxError
from ..llm.base import _safe_key_id
from ..pipeline import needs_abstract_rerun, process_file
from ..state import (
    DONE_STATUSES,
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_ERROR,
    STATUS_EXPORTED,
    STATUS_PENDING,
    FileWorkspace,
    discover_docx_files,
)


def is_state_eligible_for_judge_backfill(st: dict | None) -> bool:
    """Trả True nếu file ở trạng thái `Đã có nháp` (đạt kiểm tra cơ học, không stale abstract)
    và chưa có điểm G-Eval hoặc đang bị đánh dấu cần chấm lại (`stale` `judge`, BUG-128)."""
    if not isinstance(st, dict):
        return False
    if str(st.get("status") or "") != STATUS_DRAFT:
        return False
    susp_dec = str(st.get("suspicious_decision") or "").strip().lower()
    if susp_dec == "invalid":
        return False
    if bool(st.get("is_suspicious")) and susp_dec != "valid":
        return False
    if needs_abstract_rerun(st):
        return False
    ext_txt = str(((st.get("extract") or {}).get("text")) or "").strip()
    abs_txt = str(((st.get("abstract") or {}).get("text")) or "").strip()
    if not (ext_txt and abs_txt):
        return False
    chk = st.get("checks")
    if isinstance(chk, dict):
        if chk.get("ok") is False or int(chk.get("n_errors") or 0) > 0:
            return False
    judge = st.get("judge")
    has_judge = isinstance(judge, dict) and judge.get("average") is not None
    stale = st.get("stale_steps") or []
    return (not has_judge) or ("judge" in stale)


def _format_judge_wait_reason_vi(wait_info: dict) -> str:
    kind = str(wait_info.get("kind") or "")
    lbl = str(wait_info.get("label") or "Proxy")
    when_vi = str(wait_info.get("unlock_at_vi") or "")
    when_part = f" lúc {when_vi}" if when_vi else ""
    kind_map = {
        "missing_reasoning": "mất Thinking — tự thử lại mỗi 10 phút",
        "downgrade": "hạ cấp model",
        "refusal": "tạm nghỉ do từ chối 0-Thinking",
        "manual_locked": "đang khóa tạm hẹn giờ",
    }
    kind_txt = kind_map.get(kind, "tạm nghỉ")
    return f"Chấm bù G-Eval tạm nghỉ ({kind_txt}) — chờ {lbl} tự thăm dò{when_part}."


def _is_unrecoverable_batch_error(err_msg: str) -> bool:
    """Trả True nếu thông báo lỗi cho thấy mọi key/model đều đã cạn RPD ngày, bị khóa thủ công hoặc lỗi cấu hình cố định."""
    low = (err_msg or "").lower()
    if not low:
        return False
    if any(k in low for k in ("tất cả", "toàn bộ", "mọi key")) and any(
        q in low for q in ("đều đã hết rpd", "hết hạn mức rpd", "đều đang bị khóa thủ công")
    ):
        return True
    if "đã khóa cứng model" in low and any(
        q in low for q in ("hết hạn mức rpd", "đều đã hết rpd", "khóa thủ công", "vô hiệu hóa")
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
    if "anti-sweep" in low or "cầu dao" in low:
        return True
    if any(
        tok in low
        for tok in (
            "không kết nối được tới máy chủ openai-compatible",
            "cookie gemini web trên proxy đã hết hạn",
            "no gemini models available",
            "không được proxy hỗ trợ",
            "lỗi xác thực (http 401",
            "lỗi xác thực (http 403",
            "chưa cấu hình model nào trong mục openai_compat",
            "chưa cấu hình openai_compat.base_url",
            "đang bật strict_model=true nên từ chối kết quả hạ cấp",
            "đang bật require_reasoning=true nên từ chối kết quả không có thinking",
        )
    ):
        return True
    return False


_PROXY_DEADLINE_BREAKER_THRESHOLD = 2


def _is_proxy_quality_stop_error(err_msg: str) -> bool:
    """Trả True khi Proxy Web từ chối kết quả do vi phạm khóa chất lượng (strict_model / require_reasoning).

    Trong tình huống này, tài khoản Gemini Web thường đã chạm trần Pro/Thinking nên tiếp tục chạy hàng loạt
    chỉ tạo thêm lỗi dây chuyền trên toàn bộ danh sách file còn lại -> cần dừng ngay đợt chạy hàng loạt.
    """
    low = (err_msg or "").lower()
    if not low:
        return False
    return (
        "đang bật strict_model=true nên từ chối kết quả hạ cấp" in low
        or "đang bật require_reasoning=true nên từ chối kết quả không có thinking" in low
    )


def _is_proxy_deadline_batch_error(err_msg: str) -> bool:
    """Trả True khi file thất bại vì quá thời gian chờ phía Proxy Web (context deadline exceeded / timeout)."""
    low = (err_msg or "").lower()
    if not low:
        return False
    if "quá thời gian chờ phía proxy" in low:
        return True
    if "quá thời gian chờ" in low and "khi gọi proxy" in low:
        return True
    if "trước đó đã gặp quá thời gian chờ phía proxy" in low:
        return True
    return False


def _client_has_available_quota(client: object, *, model_override: str | None = None) -> bool:
    """Kiểm tra client còn ít nhất 1 cặp (key, model) chưa bị đánh dấu cạn quota trong chu kỳ hiện tại."""
    if model_override and hasattr(client, "_has_available_key"):
        try:
            return bool(client._has_available_key(model_override))
        except Exception:
            return True
    if hasattr(client, "_all_configured_models") and hasattr(client, "_has_available_key"):
        try:
            models = client._all_configured_models()
            if models:
                return any(client._has_available_key(m) for m in models)
        except Exception:
            return True
    return True


def _primary_llm_step_for_rerun(step: str | None, cfg: Config | dict) -> str | None:
    """Ánh xạ tên bước rerun của API/UI sang tên bước gọi Gemini đầu tiên để tra chuỗi model & bão 503."""
    s = str(step or "").strip()
    if s == "inspect":
        return None
    if s == "judge":
        return "judge"
    if s in ("abstract", "from_abstract"):
        return "abstract"
    if s in ("extract", "extract_abstract", "from_extract"):
        return "extract"
    if s == "label_extract":
        return "label_extract"
    if s == "label":
        return "label"
    combine_le = bool(cfg.get("combine_label_extract", False)) if hasattr(cfg, "get") else False
    return "label_extract" if combine_le else "label"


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


from .client_service import (
    _CLIENT_LOCK,
    _resolve_key_by_id,
    get_live_client_if_any,
    get_rpd_details,
    lock_rpd_quota,
    make_client,
    probe_rpd_key_model,
    reset_anti_sweep_breaker,
    reset_cached_client,
    unlock_rpd_quota,
)

# Giữ tham chiếu biến cache ngay trên batch_service để tương thích monkeypatch trong test
_CACHED_CLIENT: BaseClient | None = None
_CACHED_PROVIDER: str = ""
_CACHED_KEYS: list[str] = []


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
        self._rerun_requested_concurrency: int | None = None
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
        self._outage_retry_counts: dict[str, int] = {}
        self._pending_retry_stems: list[str] = []
        self._last_transient_errors: dict[str, str] = {}
        self._outage_pause_until: float = 0.0
        self._outage_pause_reason: str = ""
        self._outage_probe_in_flight: bool = False
        self._need_outage_probe: bool = False
        self._batch_outage_unlock_seq: int = 0
        self._batch_started_epoch: float = 0.0
        self._consecutive_proxy_deadline_errors: int = 0
        self._retry_until_draft: bool = False
        self._retry_pause_until: float = 0.0
        self._retry_round_successes: int = 0
        self._empty_retry_rounds: int = 0
        self._proxy_lock_pause_until: float = 0.0
        self._proxy_lock_pause_reason: str = ""
        self._proxy_lock_pause_label: str = ""
        self._proxy_lock_pause_until_vi: str = ""
        self._proxy_lock_stopped_reason: str = ""
        self._batch_use_mock: bool = False
        self._batch_mode: str = "pipeline"
        self._proxy_lock_change_seq: int = 0
        self.executor: ThreadPoolExecutor | None = None

    def _is_stem_eligible_for_judge_backfill(self, stem: str, files_map: dict[str, Path]) -> bool:
        docx_path = files_map.get(stem) or (self.cfg.input_dir / f"{stem}.docx")
        try:
            ws = FileWorkspace(self.cfg.work_dir, docx_path)
            st = ws.load_state()
        except Exception:
            return False
        return is_state_eligible_for_judge_backfill(st)

    def _is_retry_until_draft_enabled(self, client: object | None = None) -> bool:
        if bool(self.cfg.get("batch_retry_until_draft", False)):
            return True
        is_proxy = (
            getattr(client, "provider", "") == "openai_compat"
            if client is not None
            else _cfg_mod.get_llm_provider(self.cfg) == "openai_compat"
        )
        if is_proxy:
            return bool((_cfg_mod.get_openai_compat_config(self.cfg) or {}).get("retry_until_draft", False))
        return False

    @staticmethod
    def _effective_outage_pause_s(client: object | None, raw_wait_s: float) -> float:
        client_backoff = float(getattr(client, "backoff_max", 0.0) or 0.0)
        if client_backoff > 0.5:
            return max(1.0, float(raw_wait_s or 0.0))
        return min(max(0.05, float(raw_wait_s or 0.0)), 0.2)

    @staticmethod
    def _client_outage_remaining_s(client: object | None, llm_step: str | None) -> float:
        if llm_step is None or client is None or not hasattr(client, "get_earliest_outage_remaining_s"):
            return 0.0
        try:
            return max(0.0, float(client.get_earliest_outage_remaining_s(llm_step) or 0.0))
        except TypeError:
            try:
                return max(0.0, float(client.get_earliest_outage_remaining_s() or 0.0))
            except Exception:
                return 0.0
        except Exception:
            return 0.0

    def _has_running_rerun_probe_unlocked(self) -> bool:
        return any(
            bool(j.get("is_outage_probe")) and j.get("status") == "running"
            for j in self._rerun_jobs.values()
        )

    def _has_ready_queued_rerun_unlocked(self, now: float) -> bool:
        return any(
            (not j.get("outage_waiting")) or float(j.get("outage_until") or 0.0) <= now
            for j in self._queued_reruns
        )

    def _compute_rerun_outage_wait_unlocked(
        self,
        client: object | None,
        llm_step: str | None,
        now: float,
        *,
        include_batch_pause: bool = True,
    ) -> tuple[float, str]:
        """Kiểm tra bước `llm_step` có đang nằm trong bão 503 không (trả về `(giây_chờ, lý_do)`)."""
        if llm_step is None:
            return 0.0, ""
        client_rem = self._client_outage_remaining_s(client, llm_step)
        if client_rem > 0.0:
            eff = self._effective_outage_pause_s(client, client_rem)
            reason = (
                self._outage_pause_reason
                or f"Toàn bộ model khả dụng cho bước {llm_step} đang hạ nhiệt sau bão 503 để bảo toàn RPD."
            )
            return eff, reason
        if include_batch_pause and llm_step != "judge":
            if self._outage_pause_until > now:
                return (
                    self._outage_pause_until - now,
                    self._outage_pause_reason or "Hệ thống đang tạm nghỉ bão 503 Google để bảo toàn RPD.",
                )
            # Nếu không có batch nhưng đã có rerun non-lite khác đang tạm nghỉ bão 503 (client không có API tra cứu riêng)
            if not hasattr(client, "get_earliest_outage_remaining_s"):
                peer_rems = [
                    (float(j.get("outage_until") or 0.0) - now, str(j.get("outage_reason") or ""))
                    for j in self._queued_reruns
                    if j.get("outage_waiting")
                    and j.get("llm_step") not in (None, "judge")
                    and float(j.get("outage_until") or 0.0) > now
                ]
                if peer_rems:
                    peer_rems.sort(key=lambda item: item[0])
                    return peer_rems[0][0], (
                        peer_rems[0][1] or "Hệ thống đang tạm nghỉ bão 503 Google để bảo toàn RPD."
                    )
        return 0.0, ""

    def notify_outage_unlocked(self, model: str | None = None) -> None:
        """Đánh thức batch và các rerun đang chờ hạ nhiệt bão 503 khi người dùng chủ động mở khóa trong modal RPD."""
        live = get_live_client_if_any(self.cfg)
        batch_step = _primary_llm_step_for_rerun("all", self.cfg)
        with self._slot_cv:
            if self._outage_pause_until > 0.0:
                if live is None or self._client_outage_remaining_s(live, batch_step) <= 0.0:
                    self._outage_pause_until = 0.0
                    self._outage_pause_reason = ""
            for j in self._queued_reruns:
                if j.get("outage_waiting"):
                    j_cli = j.get("client") or live
                    if j_cli is None or self._client_outage_remaining_s(j_cli, j.get("llm_step")) <= 0.0:
                        j["outage_until"] = 0.0
                        j["outage_unlock_seq"] = int(getattr(j_cli, "_outage_unlock_seq", 0) or 0)
            self._slot_cv.notify_all()

    def _compute_proxy_lock_wait_unlocked(
        self,
        client: object | None,
        now: float,
    ) -> tuple[float, str, str, str, float]:
        """Kiểm tra nếu toàn bộ tài khoản Proxy đều đang bị khóa tạm có hẹn giờ mở khóa.

        Trả về `(wait_s, reason, short_label, unlock_at_vi, unlock_at_epoch)`.
        """
        if self._batch_use_mock:
            return 0.0, "", "", "", 0.0
        is_proxy = (
            getattr(client, "provider", "") == "openai_compat"
            if client is not None
            else _cfg_mod.get_llm_provider(self.cfg) == "openai_compat"
        )
        if not is_proxy:
            return 0.0, "", "", "", 0.0
        if client is not None and hasattr(client, "get_all_locked_wait_info"):
            lock_info = client.get_all_locked_wait_info(now=now)
        else:
            lock_sum = get_proxy_lock_summary(self.cfg, now=now)
            lock_info = lock_sum if lock_sum.get("all_locked") else None
        if not lock_info or not lock_info.get("has_schedule"):
            return 0.0, "", "", "", 0.0
        earliest = lock_info.get("earliest_unlock") or {}
        ue = float(earliest.get("unlock_at_epoch") or 0.0)
        rem = max(0.0, ue - now)
        if rem <= 0.0:
            return 0.0, "", "", "", 0.0
        lbl = str(earliest.get("short_label") or earliest.get("label") or "Proxy")
        when_vi = str(earliest.get("unlock_at_vi") or format_unlock_at_vi(ue, now=now))
        total_n = int(lock_info.get("total_endpoints") or 0)
        reason = (
            f"Tất cả {total_n} tài khoản Proxy đang khóa tạm — "
            f"chờ {lbl} tự mở lúc {when_vi}."
        )
        return rem, reason, lbl, when_vi, ue

    def notify_proxy_locks_changed(self) -> None:
        """Đánh thức batch và các rerun đang tạm nghỉ/co luồng khi người dùng khóa hoặc mở khóa tài khoản Proxy."""
        live = get_live_client_if_any(self.cfg)
        if live is not None and hasattr(live, "sync_manual_locks"):
            try:
                live.sync_manual_locks()
            except Exception:
                pass
        now_n = time.time()
        with self._slot_cv:
            self._proxy_lock_change_seq += 1
            wait_s, reason, lbl, when_vi, ue = self._compute_proxy_lock_wait_unlocked(live, now_n)
            if wait_s <= 0.0:
                self._proxy_lock_pause_until = 0.0
                self._proxy_lock_pause_reason = ""
                self._proxy_lock_pause_label = ""
                self._proxy_lock_pause_until_vi = ""
            elif self.is_active:
                self._proxy_lock_pause_until = ue
                self._proxy_lock_pause_reason = reason
                self._proxy_lock_pause_label = lbl
                self._proxy_lock_pause_until_vi = when_vi
            for j in self._queued_reruns:
                if j.get("proxy_lock_waiting"):
                    if wait_s <= 0.0:
                        j["outage_until"] = 0.0
                        j["proxy_lock_waiting"] = False
                        j["outage_waiting"] = False
                        j["outage_reason"] = ""
                    else:
                        j["outage_until"] = ue
                        j["outage_reason"] = reason
            self._slot_cv.notify_all()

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

    def _is_stem_stale_abstract(
        self, stem: str, files_map: dict[str, Path] | None = None
    ) -> bool:
        """Kiểm tra nhanh file chưa duyệt có đang mang cờ stale cần chạy lại từ Biên soạn hay không."""
        docx_path = (files_map or {}).get(stem) or (self.cfg.input_dir / f"{stem}.docx")
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        if not ws.state_path.exists():
            return False
        try:
            st = ws.load_state()
        except Exception:
            return False
        if st.get("status") in (STATUS_APPROVED, STATUS_EXPORTED):
            return False
        return needs_abstract_rerun(st)

    def _sync_rerun_concurrency_on_idle_unlocked(self) -> None:
        if not self.rerun_stems and not self._queued_reruns:
            self._rerun_requested_concurrency = None

    def _allowed_workers_unlocked(self, requested_concurrency: int | None = None) -> int:
        if _cfg_mod.get_llm_provider(self.cfg) == "openai_compat" and not self._batch_use_mock:
            scaling = get_pool_scaling(self.cfg)
            locked_eps = int(scaling.get("locked_endpoint_count") or 0)
            endpoint_count = int(scaling.get("endpoint_count") or 0)
            if locked_eps > 0 and endpoint_count > 0:
                full_cap = max(1, int(scaling.get("max_workers") or 1))
                active_eps = int(scaling.get("active_endpoint_count", 0))
                desired = full_cap
                if self.is_active and self._batch_requested_concurrency:
                    desired = min(desired, self._batch_requested_concurrency)
                elif (
                    not self.is_active
                    and requested_concurrency is None
                    and self._rerun_requested_concurrency
                    and (self.rerun_stems or self._queued_reruns)
                ):
                    desired = min(desired, self._rerun_requested_concurrency)
                if requested_concurrency is not None:
                    try:
                        req_n = int(requested_concurrency)
                    except (TypeError, ValueError):
                        req_n = 0
                    if req_n > 0:
                        desired = min(desired, req_n)
                return max(0, min(desired, active_eps))

        limit = clamp_workers(None, self.cfg)
        if self.is_active and self._batch_requested_concurrency:
            limit = min(limit, self._batch_requested_concurrency)
        elif (
            not self.is_active
            and requested_concurrency is None
            and self._rerun_requested_concurrency
            and (self.rerun_stems or self._queued_reruns)
        ):
            limit = min(limit, self._rerun_requested_concurrency)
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

    def start(
        self,
        stems: list[str],
        concurrency: int | None = None,
        use_mock: bool = False,
        priority_stems: list[str] | None = None,
        mode: str = "pipeline",
    ) -> dict:
        norm_mode = "judge" if str(mode or "").strip().lower() == "judge" else "pipeline"
        is_judge_mode = norm_mode == "judge"
        unique_stems: list[str] = []
        seen_req: set[str] = set()
        for raw_s in stems or ():
            s_val = str(raw_s or "").strip()
            if s_val and s_val not in seen_req:
                seen_req.add(s_val)
                unique_stems.append(s_val)
        priority_set = {
            str(x or "").strip() for x in (priority_stems or ()) if str(x or "").strip()
        }
        with self._slot_cv:
            if self.is_active:
                if self.stop_requested:
                    return {"ok": False, "message": "Tiến trình batch đang dừng, vui lòng đợi hoàn tất."}
                if self._batch_mode != norm_mode:
                    if is_judge_mode:
                        return {
                            "ok": False,
                            "message": "Đang chạy đợt AI chính — vui lòng đợi xong hoặc bấm ⏹ Dừng trước khi chấm bù G-Eval hàng loạt.",
                        }
                    return {
                        "ok": False,
                        "message": "Đang chạy đợt chấm bù G-Eval hàng loạt — vui lòng đợi xong hoặc bấm ⏹ Dừng trước khi chạy batch AI mới.",
                    }
                if not unique_stems:
                    return {"ok": False, "message": "Danh sách file rỗng."}
                files_map = self._files_resolver(self.cfg)
                added_now: list[str] = []
                prio_added: list[str] = []
                normal_added: list[str] = []
                prio_to_promote: list[str] = []
                skipped_susp: list[str] = []
                for s in unique_stems:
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
                    if is_judge_mode and not self._is_stem_eligible_for_judge_backfill(s, files_map):
                        continue
                    if s in self.skipped_suspicious_stems:
                        self.skipped_suspicious_stems = [x for x in self.skipped_suspicious_stems if x != s]
                    if (
                        s in self.running_stems
                        or s in self.rerun_stems
                        or self._is_stem_queued_unlocked(s)
                    ):
                        continue
                    is_stale_abs = self._is_stem_stale_abstract(s, files_map)
                    is_prio = (s in priority_set) or is_stale_abs
                    if s in self._batch_pending:
                        if is_prio:
                            prio_to_promote.append(s)
                        continue
                    if s in self.completed_stems:
                        # Cho phép nạp lại file vừa hoàn tất trong cùng batch nếu người dùng vừa sửa phong cách/trích chọn
                        if not is_stale_abs:
                            continue
                        self.completed_stems = [x for x in self.completed_stems if x != s]
                        self.done_count = len(self.completed_stems)
                        self._retry_counts.pop(s, None)
                        self._outage_retry_counts.pop(s, None)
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
                    if is_prio:
                        self._retry_counts.pop(s, None)
                        self._outage_retry_counts.pop(s, None)
                        prio_added.append(s)
                    else:
                        normal_added.append(s)
                    if s not in self.stems:
                        self.stems.append(s)
                    added_now.append(s)

                before_pending = list(self._batch_pending)
                front_items = prio_added + prio_to_promote
                if front_items:
                    promote_set = set(prio_to_promote)
                    if promote_set:
                        self._batch_pending = deque(
                            x for x in self._batch_pending if x not in promote_set
                        )
                    for ps in reversed(front_items):
                        self._batch_pending.appendleft(ps)
                for ns in normal_added:
                    self._batch_pending.append(ns)
                self.total = len(self.stems)
                order_promoted = bool(not added_now and prio_to_promote and list(self._batch_pending) != before_pending)

                if not added_now and not order_promoted and skipped_susp:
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
                    if prio_added and len(prio_added) == len(added_now):
                        msg_merge = (
                            f"Đã ưu tiên thêm {len(prio_added)} file cần biên soạn lại "
                            "lên đầu hàng đợi batch đang chạy."
                        )
                    elif prio_added:
                        msg_merge = (
                            f"Đã thêm {len(added_now)} file vào hàng đợi batch đang chạy "
                            f"(ưu tiên {len(prio_added)} file cần biên soạn lại lên đầu)."
                        )
                    else:
                        msg_merge = f"Đã thêm {len(added_now)} file vào hàng đợi batch đang chạy."
                    return {
                        "ok": True,
                        "merged_into_active_batch": True,
                        "enqueued": added_now,
                        "priority_enqueued": prio_added,
                        "skipped_suspicious": skipped_susp,
                        "message": msg_merge,
                    }
                if order_promoted:
                    return {
                        "ok": True,
                        "merged_into_active_batch": True,
                        "enqueued": [],
                        "priority_promoted": prio_to_promote,
                        "skipped_suspicious": skipped_susp,
                        "message": f"Đã đẩy {len(prio_to_promote)} file cần biên soạn lại lên đầu hàng đợi batch.",
                    }
                return {
                    "ok": False,
                    "already_in_batch": True,
                    "message": "Các file cần xử lý đều đang chạy hoặc đã có trong hàng đợi batch hiện tại.",
                }
            if not unique_stems and not is_judge_mode:
                return {"ok": False, "message": "Danh sách file rỗng."}
            self.cfg.reload()
            files_map = self._files_resolver(self.cfg)
            if is_judge_mode and not unique_stems:
                unique_stems = sorted(files_map.keys(), reverse=True)
            runnable_stems: list[str] = []
            prio_runnable: list[str] = []
            normal_runnable: list[str] = []
            skipped_susp: list[str] = []
            for s in unique_stems:
                blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                if blocked:
                    skipped_susp.append(s)
                elif is_judge_mode:
                    if self._is_stem_eligible_for_judge_backfill(s, files_map):
                        normal_runnable.append(s)
                else:
                    if (s in priority_set) or self._is_stem_stale_abstract(s, files_map):
                        prio_runnable.append(s)
                    else:
                        normal_runnable.append(s)
            runnable_stems = prio_runnable + normal_runnable

            if not runnable_stems:
                if is_judge_mode:
                    return {
                        "ok": False,
                        "message": "Không có bài 'Đã có nháp' nào (đạt kiểm tra cơ học) cần chấm bù G-Eval.",
                    }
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

            provider_now = _cfg_mod.get_llm_provider(self.cfg)
            proxy_wait_at_start: dict | None = None
            proxy_lock_sum: dict | None = None
            judge_wait_at_start: dict | None = None
            judge_eligible_ep_n: int | None = None
            if provider_now == "openai_compat" and not use_mock:
                proxy_lock_sum = get_proxy_lock_summary(self.cfg)
                if proxy_lock_sum.get("all_locked"):
                    if not proxy_lock_sum.get("has_schedule"):
                        total_ep = int(proxy_lock_sum.get("total_endpoints") or 0)
                        return {
                            "ok": False,
                            "all_proxy_locked": True,
                            "message": (
                                f"Tất cả {total_ep} tài khoản Proxy đều đang bị khóa tạm (chưa hẹn giờ mở). "
                                "Hãy mở khóa ít nhất 1 tài khoản để chạy AI."
                            ),
                        }
                    proxy_wait_at_start = proxy_lock_sum.get("earliest_unlock")
                elif is_judge_mode:
                    from .client_service import get_live_client_if_any as _get_live_cli

                    live_cli_pre = _get_live_cli(self.cfg)
                    if live_cli_pre is not None and hasattr(live_cli_pre, "get_eligible_endpoint_count"):
                        try:
                            judge_eligible_ep_n = int(live_cli_pre.get_eligible_endpoint_count("judge"))
                        except Exception:
                            judge_eligible_ep_n = None
                    if live_cli_pre is not None and hasattr(live_cli_pre, "get_step_wait_info"):
                        jw = live_cli_pre.get_step_wait_info("judge")
                        if jw is not None:
                            if not jw.get("recoverable"):
                                return {
                                    "ok": False,
                                    "all_proxy_locked": jw.get("kind") == "manual_locked",
                                    "message": f"Không thể chấm bù G-Eval: {jw.get('reason') or 'tài khoản chuyên chấm không khả dụng.'}",
                                }
                            judge_wait_at_start = jw

            self.is_active = True
            self.stop_requested = False
            self._batch_use_mock = bool(use_mock)
            self._batch_mode = norm_mode
            self._proxy_lock_stopped_reason = ""
            if judge_wait_at_start is not None:
                self._proxy_lock_pause_until = float(judge_wait_at_start.get("unlock_at_epoch") or 0.0)
                self._proxy_lock_pause_label = str(judge_wait_at_start.get("label") or "Proxy")
                self._proxy_lock_pause_until_vi = str(judge_wait_at_start.get("unlock_at_vi") or "")
                self._proxy_lock_pause_reason = _format_judge_wait_reason_vi(judge_wait_at_start)
            elif proxy_wait_at_start is not None:
                self._proxy_lock_pause_until = float(proxy_wait_at_start.get("unlock_at_epoch") or 0.0)
                self._proxy_lock_pause_label = str(proxy_wait_at_start.get("short_label") or "")
                self._proxy_lock_pause_until_vi = str(proxy_wait_at_start.get("unlock_at_vi") or "")
                total_ep = int((proxy_lock_sum or {}).get("total_endpoints") or 0)
                self._proxy_lock_pause_reason = (
                    f"Tất cả {total_ep} tài khoản Proxy đang khóa tạm — "
                    f"chờ {self._proxy_lock_pause_label} tự mở lúc {self._proxy_lock_pause_until_vi}."
                )
            else:
                self._proxy_lock_pause_until = 0.0
                self._proxy_lock_pause_label = ""
                self._proxy_lock_pause_until_vi = ""
                self._proxy_lock_pause_reason = ""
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
            self._outage_retry_counts = {}
            self._pending_retry_stems = []
            self._last_transient_errors = {}
            now_start = time.time()
            # Kế thừa trạng thái nghỉ bão 503 nếu đã có rerun non-lite đang tạm nghỉ hoặc đang thăm dò
            queued_non_lite_outage = [
                (float(j.get("outage_until") or 0.0), str(j.get("outage_reason") or ""))
                for j in self._queued_reruns
                if j.get("outage_waiting")
                and j.get("llm_step") not in (None, "judge")
                and float(j.get("outage_until") or 0.0) > now_start
            ]
            if queued_non_lite_outage:
                queued_non_lite_outage.sort(key=lambda item: item[0])
                self._outage_pause_until = queued_non_lite_outage[0][0]
                self._outage_pause_reason = queued_non_lite_outage[0][1]
                self._need_outage_probe = True
            else:
                self._outage_pause_until = 0.0
                self._outage_pause_reason = ""
                self._need_outage_probe = False
            self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
            self._batch_outage_unlock_seq = 0
            self._batch_started_epoch = now_start
            self._consecutive_proxy_deadline_errors = 0
            self._retry_until_draft = self._is_retry_until_draft_enabled()
            self._retry_pause_until = 0.0
            self._retry_round_successes = 0
            self._empty_retry_rounds = 0
            scaling = get_pool_scaling(self.cfg)
            # Luôn kẹp theo trần cứng max_workers (chặn cả khi gọi API trực tiếp với concurrency lớn)
            if provider_now == "openai_compat" and not use_mock:
                full_cap = max(1, int(scaling.get("max_workers") or 1))
                if concurrency is None or concurrency <= 0:
                    requested_conc = full_cap
                else:
                    requested_conc = max(1, min(int(concurrency), full_cap))
                active_ep_n = int(scaling.get("active_endpoint_count", scaling.get("endpoint_count", 1)))
                if is_judge_mode and judge_eligible_ep_n is not None and judge_eligible_ep_n > 0:
                    requested_conc = max(1, min(requested_conc, judge_eligible_ep_n))
                    active_ep_n = min(active_ep_n, judge_eligible_ep_n)
                eff_concurrency = max(0, min(requested_conc, active_ep_n, len(runnable_stems)))
            else:
                requested_conc = clamp_workers(concurrency, self.cfg)
                eff_concurrency = max(1, min(requested_conc, len(runnable_stems)))
            self._batch_requested_concurrency = requested_conc
            self._rerun_requested_concurrency = None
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
        stale_note = ""
        if prio_runnable:
            if len(prio_runnable) == len(runnable_stems):
                stale_note = " — chạy lại từ Biên soạn"
            else:
                stale_note = f" — ưu tiên {len(prio_runnable)} file biên soạn lại trước"
        if is_judge_mode:
            if judge_wait_at_start is not None:
                rem_vi = format_remaining_vi(float(judge_wait_at_start.get("remaining_s") or 0.0))
                return {
                    "ok": True,
                    "mode": "judge",
                    "concurrency": eff_concurrency,
                    "waiting_proxy_unlock": True,
                    "message": (
                        f"🎯 Đã đưa {len(runnable_stems)} bài vào hàng đợi chấm bù G-Eval — "
                        f"đang tạm nghỉ chờ {judge_wait_at_start.get('label')} tự thăm dò lúc "
                        f"{judge_wait_at_start.get('unlock_at_vi')} (còn {rem_vi})."
                    ),
                }
            return {
                "ok": True,
                "mode": "judge",
                "concurrency": eff_concurrency,
                "message": f"🎯 Đã bắt đầu chấm bù G-Eval hàng loạt cho {len(runnable_stems)} bài Đã có nháp.",
            }
        if proxy_wait_at_start is not None:
            rem_vi = format_remaining_vi(float(proxy_wait_at_start.get("remaining_s") or 0.0))
            return {
                "ok": True,
                "waiting_proxy_unlock": True,
                "priority_stems": prio_runnable,
                "skipped_suspicious": skipped_susp,
                "message": (
                    f"Tất cả tài khoản Proxy đang khóa tạm — đã đưa {len(runnable_stems)} file vào chế độ tạm nghỉ{stale_note}, "
                    f"sẽ tự động chạy khi {proxy_wait_at_start.get('short_label')} mở lúc "
                    f"{proxy_wait_at_start.get('unlock_at_vi')} (còn {rem_vi}){skip_note}."
                ),
            }
        if provider_now == "openai_compat" and not use_mock:
            locked_ep_n = int(scaling.get("locked_endpoint_count") or 0)
            active_ep_n = int(scaling.get("active_endpoint_count") or 0)
            lock_note = f", {locked_ep_n} TK đang khóa tạm" if locked_ep_n > 0 else ""
            return {
                "ok": True,
                "priority_stems": prio_runnable,
                "skipped_suspicious": skipped_susp,
                "message": (
                    f"Đã khởi động xử lý {len(runnable_stems)} file trên {max(1, eff_concurrency)} luồng "
                    f"({active_ep_n} TK Proxy mở{lock_note}){stale_note}{skip_note}."
                ),
            }
        return {
            "ok": True,
            "priority_stems": prio_runnable,
            "skipped_suspicious": skipped_susp,
            "message": (
                f"Đã khởi động xử lý {len(runnable_stems)} file trên {eff_concurrency} luồng "
                f"(pool {scaling['key_count']} keys){stale_note}{skip_note}."
            ),
        }

    def _handle_process_one_result_unlocked(
        self,
        stem: str,
        res: dict | None,
        exc_caught: Exception | None,
        client: object,
        max_auto_retries: int,
        retry_until_draft: bool = False,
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

        if isinstance(res, dict) and self._batch_mode == "judge":
            requeue_wait = res.get("_judge_requeue_wait")
            if isinstance(requeue_wait, dict):
                if (
                    stem not in self._batch_cancelled_by_user
                    and stem not in self._batch_pending
                    and stem not in self.completed_stems
                ):
                    self._batch_pending.appendleft(stem)
                ue = float(requeue_wait.get("unlock_at_epoch") or 0.0)
                if ue > time.time():
                    self._proxy_lock_pause_until = ue
                    self._proxy_lock_pause_label = str(requeue_wait.get("label") or "Proxy")
                    self._proxy_lock_pause_until_vi = str(requeue_wait.get("unlock_at_vi") or "")
                    self._proxy_lock_pause_reason = _format_judge_wait_reason_vi(requeue_wait)
                return
            hard_stop = res.get("_judge_hard_stop")
            if isinstance(hard_stop, dict):
                self._proxy_lock_pause_until = 0.0
                self._proxy_lock_pause_label = ""
                self._proxy_lock_pause_until_vi = ""
                self._proxy_lock_pause_reason = ""
                self._proxy_lock_stopped_reason = (
                    f"Đã dừng chấm bù G-Eval: {hard_stop.get('reason') or 'tài khoản chuyên chấm không khả dụng.'}"
                )
                self._batch_pending.clear()
                self._pending_retry_stems.clear()
                self.retrying_stems.clear()
                return
            single_skip = res.get("_judge_single_skip")
            if single_skip:
                self.errors[stem] = str(single_skip)
                self.err_count = len(self.errors)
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
            is_anti_sweep = isinstance(exc_caught, LLMAntiSweepError) or (
                "anti-sweep" in err_msg.lower()
            )
            if is_anti_sweep or _is_proxy_quality_stop_error(err_msg):
                # Cầu dao chống quét cụm / khóa chất lượng Proxy (strict_model / require_reasoning):
                # dừng ngay toàn bộ batch và các luồng đang chạy để không chạy tiếp hàng loạt khi mất Thinking hoặc bị hạ cấp model
                self.errors[stem] = err_msg
                self.err_count = len(self.errors)
                self.stop_requested = True
                self._batch_pending.clear()
                self._pending_retry_stems.clear()
                self.retrying_stems.clear()
                self._outage_pause_until = 0.0
                self._outage_pause_reason = ""
                self._outage_probe_in_flight = False
                self._need_outage_probe = False
                for ev in list(self._cancel_events.values()):
                    ev.set()
                return
            is_proxy_deadline = (
                getattr(client, "provider", "") == "openai_compat"
                and _is_proxy_deadline_batch_error(err_msg)
            )
            if is_proxy_deadline:
                self._consecutive_proxy_deadline_errors += 1
                breaker_threshold = int(
                    (_cfg_mod.get_openai_compat_config(self.cfg) or {}).get("deadline_breaker_threshold", 0) or 0
                )
                if breaker_threshold > 0 and self._consecutive_proxy_deadline_errors >= breaker_threshold:
                    # Cầu dao Proxy Web treo quá hạn liên tiếp (tùy chọn khi deadline_breaker_threshold > 0):
                    # chuyển các file đang chờ auto-retry sang errors và dừng batch ngay để tránh treo hàng giờ
                    for prev_stem in list(self._pending_retry_stems):
                        if prev_stem not in self.errors:
                            self.errors[prev_stem] = self._last_transient_errors.get(
                                prev_stem,
                                "Quá thời gian chờ phía proxy (đã hủy chạy lại do cầu dao Proxy Web).",
                            )
                    self.errors[stem] = (
                        f"{err_msg} [Cầu dao Proxy Web: Đã có {self._consecutive_proxy_deadline_errors} "
                        "file liên tiếp quá thời gian chờ phía proxy (nghi nhánh model đang treo/quá tải "
                        "trên Gemini Web) — tự động dừng đợt chạy hàng loạt để tránh lãng phí thời gian. "
                        "Hãy kiểm tra lại model trên gemini.google.com hoặc chuyển tạm sang AI Studio.]"
                    )
                    self.err_count = len(self.errors)
                    self.stop_requested = True
                    self._batch_pending.clear()
                    self._pending_retry_stems.clear()
                    self.retrying_stems.clear()
                    self._outage_pause_until = 0.0
                    self._outage_pause_reason = ""
                    self._outage_probe_in_flight = False
                    self._need_outage_probe = False
                    for ev in list(self._cancel_events.values()):
                        ev.set()
                    return
            else:
                self._consecutive_proxy_deadline_errors = 0
            is_all_proxy_locked = isinstance(exc_caught, LLMAllProxyLockedError) or bool(
                isinstance(res, dict) and res.get("all_proxy_locked")
            )
            if is_all_proxy_locked:
                has_sched = bool(
                    (isinstance(exc_caught, LLMAllProxyLockedError) and exc_caught.has_schedule)
                    or (isinstance(res, dict) and res.get("proxy_lock_has_schedule"))
                )
                if has_sched and not self.stop_requested and stem not in self._batch_cancelled_by_user:
                    if stem not in self._batch_pending:
                        self._batch_pending.appendleft(stem)
                    ue = float(
                        (getattr(exc_caught, "unlock_at_epoch", 0.0) if isinstance(exc_caught, LLMAllProxyLockedError) else 0.0)
                        or (res.get("proxy_unlock_at_epoch") if isinstance(res, dict) else 0.0)
                        or 0.0
                    )
                    lbl = str(
                        (getattr(exc_caught, "earliest_label", "") if isinstance(exc_caught, LLMAllProxyLockedError) else "")
                        or (res.get("proxy_unlock_label") if isinstance(res, dict) else "")
                        or ""
                    )
                    if ue > time.time():
                        self._proxy_lock_pause_until = ue
                        self._proxy_lock_pause_label = lbl
                        self._proxy_lock_pause_until_vi = format_unlock_at_vi(ue)
                        self._proxy_lock_pause_reason = err_msg
                    return
                self._proxy_lock_stopped_reason = err_msg
                self._batch_pending.clear()
                self._pending_retry_stems.clear()
                self.retrying_stems.clear()
                return
            is_all_outage = isinstance(exc_caught, LLMAllModelsOutageError) or bool(
                isinstance(res, dict) and res.get("all_models_outage")
            )
            if is_all_outage:
                self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
                self._need_outage_probe = True
                retry_after = float(
                    getattr(exc_caught, "retry_after_s", 0.0)
                    or (res.get("outage_retry_after_s") if isinstance(res, dict) else 0.0)
                    or 0.0
                )
                if retry_after <= 0.0 and hasattr(client, "get_earliest_outage_remaining_s"):
                    try:
                        retry_after = float(client.get_earliest_outage_remaining_s() or 0.0)
                    except Exception:
                        retry_after = 0.0
                outage_retries_so_far = self._outage_retry_counts.get(stem, 0)
                max_outage_retries = max(3, max_auto_retries + 2)
                if (
                    not self.stop_requested
                    and stem not in self._batch_cancelled_by_user
                    and outage_retries_so_far < max_outage_retries
                    and _client_has_available_quota(client)
                ):
                    self._outage_retry_counts[stem] = outage_retries_so_far + 1
                    self._last_transient_errors[stem] = err_msg
                    if stem not in self._batch_pending:
                        self._batch_pending.appendleft(stem)
                    eff_pause = self._effective_outage_pause_s(client, retry_after)
                    if retry_after > 0.0:
                        new_until = time.time() + eff_pause
                        self._outage_pause_until = max(self._outage_pause_until, new_until)
                        self._outage_pause_reason = err_msg
                        self._batch_outage_unlock_seq = int(getattr(client, "_outage_unlock_seq", 0) or 0)
                        if not hasattr(client, "get_earliest_outage_remaining_s"):
                            for o_job in self._queued_reruns:
                                if o_job.get("outage_waiting") and o_job.get("llm_step") not in (None, "judge"):
                                    o_job["outage_until"] = max(float(o_job.get("outage_until") or 0.0), new_until)
                    return
                self.errors[stem] = err_msg
                self.err_count = len(self.errors)
                return
            is_docx_or_validation = isinstance(exc_caught, DocxError) or bool(
                isinstance(res, dict)
                and (
                    res.get("validation_error")
                    or (st and str(st.get("status") or "") not in ("", STATUS_ERROR))
                )
            )
            retries_so_far = self._retry_counts.get(stem, 0)
            within_retry_limit = True if retry_until_draft else (retries_so_far < max_auto_retries)
            can_retry = (
                not self.stop_requested
                and stem not in self._batch_cancelled_by_user
                and not is_docx_or_validation
                and within_retry_limit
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

        # Trường hợp không văng lỗi API nhưng bài vẫn dừng ở trạng thái 'chưa xử lý':
        # - Khi tắt retry_until_draft (AI Studio mặc định): giữ 1 vòng hồi phục lỗi cơ học (BUG-060).
        # - Khi bật retry_until_draft (Proxy Web): chỉ cần bài đã sinh được bản nháp (has_abstract=True)
        #   thì KHÔNG tự chạy lại vì lỗi cơ học (người dùng tự duyệt/sửa hoặc chạy lại sau nếu muốn);
        #   chỉ tự chạy bù khi bài còn lỗi API (status='loi') hoặc chưa sinh được bản nháp (not has_abstract).
        st_status = str(st.get("status") or "")
        n_mech_errors = int(((st.get("checks") or {}).get("n_errors")) or 0)
        has_abstract = bool(str(((st.get("abstract") or {}).get("text")) or "").strip())
        is_layout_mismatch = bool(
            ((st.get("layout") or {}).get("filename_mismatch"))
            or any("không khớp quy ước" in str(f).lower() for f in (st.get("flags") or []))
        )
        was_auto_from_abstract = bool(isinstance(res, dict) and res.get("auto_from_abstract"))
        has_extract_mech_error = any(
            isinstance(iss, dict) and iss.get("level") == "error" and iss.get("target") == "extract"
            for iss in (((st.get("checks") or {}).get("issues")) or ())
        )
        retries_so_far = self._retry_counts.get(stem, 0)
        should_retry_incomplete_state = (
            (
                not retry_until_draft
                and st_status == STATUS_PENDING
                and has_abstract
                and n_mech_errors > 0
                and not (was_auto_from_abstract and has_extract_mech_error)
                and retries_so_far < min(1, max_auto_retries)
            )
            or (
                retry_until_draft
                and st_status == STATUS_ERROR
            )
            or (
                retry_until_draft
                and st_status == STATUS_PENDING
                and not has_abstract
                and not is_layout_mismatch
                and bool(st)
            )
        )
        if (
            should_retry_incomplete_state
            and not self.stop_requested
            and stem not in self._batch_cancelled_by_user
            and _client_has_available_quota(client)
        ):
            self._retry_counts[stem] = retries_so_far + 1
            self._last_transient_errors[stem] = (
                f"Còn {n_mech_errors} lỗi kiểm tra cơ học, tự động chạy lại vòng bổ sung."
                if n_mech_errors > 0
                else "Bài chưa đạt trạng thái Đã có nháp, tự động chạy lại vòng bổ sung."
            )
            if stem not in self._pending_retry_stems:
                self._pending_retry_stems.append(stem)
            return

        if stem in self.errors:
            self.errors.pop(stem, None)
            self.err_count = len(self.errors)
        self._last_transient_errors.pop(stem, None)
        self._consecutive_proxy_deadline_errors = 0
        self._retry_round_successes += 1
        self._empty_retry_rounds = 0
        self._outage_retry_counts.pop(stem, None)
        self._outage_pause_until = 0.0
        self._outage_pause_reason = ""
        self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
        self._need_outage_probe = False
        # Nếu có rerun non-lite đang ngủ bão 503 nhưng client đã hết outage cho bước của nó -> đánh thức ngay
        for o_job in self._queued_reruns:
            if o_job.get("outage_waiting") and o_job.get("llm_step") not in (None, "judge"):
                o_cli = o_job.get("client") or client
                if (
                    not hasattr(o_cli, "get_earliest_outage_remaining_s")
                    or self._client_outage_remaining_s(o_cli, o_job.get("llm_step")) <= 0.0
                ):
                    o_job["outage_until"] = 0.0
        if stem not in self.completed_stems:
            self.completed_stems.append(stem)
            self.done_count += 1

    def _run_all(self, stems: list[str], use_mock: bool):
        files_map = self._files_resolver(self.cfg)
        client = self._client_factory(self.cfg, force_mock=use_mock)
        with self._slot_cv:
            is_judge_mode = self._batch_mode == "judge"
        if hasattr(client, "reset_endpoint_health"):
            if is_judge_mode:
                try:
                    client.reset_endpoint_health(only_kinds={"connection", "session_expired", "auth"})
                except TypeError:
                    client.reset_endpoint_health()
            else:
                client.reset_endpoint_health()
        retry_until_draft = False if is_judge_mode else self._is_retry_until_draft_enabled(client)
        with self._slot_cv:
            self._retry_until_draft = retry_until_draft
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

        def _process_one(stem: str, cancel_ev: threading.Event, is_probe: bool = False):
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
                docx_path = files_map.get(stem)
                if docx_path is None:
                    cand_path = self.cfg.input_dir / f"{stem}.docx"
                    if cand_path.exists():
                        docx_path = cand_path
                    else:
                        docx_path = self._files_resolver(self.cfg).get(stem) or cand_path
                prev_judge_snap: tuple[str, list, str | None] | None = None
                if is_judge_mode:
                    try:
                        ws_snap = FileWorkspace(self.cfg.work_dir, docx_path)
                        st_snap = ws_snap.load_state()
                        prev_judge_snap = (
                            str(st_snap.get("status") or STATUS_DRAFT),
                            list(st_snap.get("flags") or []),
                            st_snap.get("error_message"),
                        )
                    except Exception:
                        prev_judge_snap = None
                with bind_cancel_event(cancel_ev):
                    res = process_file(
                        docx_path,
                        self.cfg,
                        client,
                        force=True,
                        only_step="judge" if is_judge_mode else None,
                        ignore_mismatch=False,
                        skip_suspicious=True,
                    )
                if (
                    is_judge_mode
                    and isinstance(res, dict)
                    and res.get("error")
                    and not res.get("cancelled")
                    and not (cancel_ev.is_set() or self.stop_requested)
                ):
                    j_err_txt = str(res.get("error") or "")
                    step_wait = (
                        client.get_step_wait_info("judge")
                        if hasattr(client, "get_step_wait_info")
                        else None
                    )
                    # BUG-128: Trong chấm bù G-Eval hàng loạt, TUYỆT ĐỐI không biến file Đã có nháp thành STATUS_ERROR
                    if prev_judge_snap is not None:
                        try:
                            ws_fix = FileWorkspace(self.cfg.work_dir, docx_path)
                            st_fix = ws_fix.load_state()
                            st_fix["status"] = prev_judge_snap[0]
                            st_fix["error_message"] = prev_judge_snap[2]
                            st_fix["current_step"] = None
                            restored_flags = list(prev_judge_snap[1])
                            if step_wait is None:
                                skip_flag = f"Bỏ qua bước tự chấm G-Eval ({j_err_txt})."
                                restored_flags = [
                                    f for f in restored_flags
                                    if not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
                                ]
                                restored_flags.append(skip_flag)
                            st_fix["flags"] = restored_flags
                            ws_fix.save_state(st_fix)
                            res["state"] = st_fix
                        except Exception:
                            pass
                    if isinstance(step_wait, dict):
                        if step_wait.get("recoverable"):
                            res["_judge_requeue_wait"] = step_wait
                        else:
                            res["_judge_hard_stop"] = step_wait
                    else:
                        res["_judge_single_skip"] = j_err_txt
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
                            retry_until_draft=retry_until_draft,
                        )
                    elif isinstance(res, dict) and res.get("judge_cancelled"):
                        # BUG-128: Bài đã xong `abstract` (`Đã có nháp`), chỉ dừng khi đang chấm G-Eval
                        # -> tính vào Hoàn thành (đã gắn cờ bỏ qua G-Eval), không tính vào bị hủy.
                        if stem in self.retrying_stems:
                            self.retrying_stems = [s for s in self.retrying_stems if s != stem]
                        if stem in self.errors:
                            self.errors.pop(stem, None)
                            self.err_count = len(self.errors)
                        if stem not in self.completed_stems:
                            self.completed_stems.append(stem)
                            self.done_count += 1
                    elif isinstance(res, dict) and res.get("cancelled"):
                        if stem not in self.cancelled_stems:
                            self.cancelled_stems.append(stem)
                    if is_probe:
                        self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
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
                    if not self._batch_pending and not in_flight and not is_judge_mode:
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
                                if self.retry_round > 0:
                                    if self._retry_round_successes == 0:
                                        self._empty_retry_rounds += 1
                                    else:
                                        self._empty_retry_rounds = 0
                                self._retry_round_successes = 0
                                self.retry_round += 1
                                self.retrying_stems = list(retry_batch)
                                client_backoff = float(getattr(client, "backoff_max", 0.0) or 0.0)
                                if client_backoff > 0.5 and retry_cooldown_s > 0:
                                    mult = 1 + min(3, self._empty_retry_rounds)
                                    eff_cooldown = min(60.0, retry_cooldown_s * mult)
                                else:
                                    eff_cooldown = 0.0
                                if eff_cooldown > 0 and not self.stop_requested:
                                    self._retry_pause_until = time.time() + eff_cooldown
                                    while not self.stop_requested:
                                        rem_cd = self._retry_pause_until - time.time()
                                        if rem_cd <= 0.0:
                                            break
                                        self._slot_cv.wait(timeout=min(0.5, rem_cd))
                                    self._retry_pause_until = 0.0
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
                    now_dispatch = time.time()
                    if getattr(client, "provider", "") == "openai_compat" and not self.stop_requested:
                        lock_info = (
                            client.get_all_locked_wait_info(now=now_dispatch)
                            if hasattr(client, "get_all_locked_wait_info")
                            else None
                        )
                        if lock_info is not None:
                            if lock_info.get("has_schedule"):
                                earliest = lock_info.get("earliest_unlock") or {}
                                ue = float(earliest.get("unlock_at_epoch") or 0.0)
                                lbl = str(earliest.get("short_label") or earliest.get("label") or "Proxy")
                                when_vi = str(earliest.get("unlock_at_vi") or format_unlock_at_vi(ue, now=now_dispatch))
                                self._proxy_lock_pause_until = ue
                                self._proxy_lock_pause_label = lbl
                                self._proxy_lock_pause_until_vi = when_vi
                                self._proxy_lock_pause_reason = (
                                    f"Tất cả {lock_info.get('total_endpoints')} tài khoản Proxy đang khóa tạm — "
                                    f"chờ {lbl} tự mở lúc {when_vi}."
                                )
                                rem_lock = max(0.05, ue - now_dispatch)
                                self._slot_cv.wait(timeout=min(0.5, rem_lock))
                                continue
                            # Tất cả tài khoản đều bị khóa vô thời hạn -> đợi các file đang chạy dở hoàn tất rồi dừng sạch
                            self._proxy_lock_pause_until = 0.0
                            self._proxy_lock_pause_label = ""
                            self._proxy_lock_pause_until_vi = ""
                            self._proxy_lock_pause_reason = ""
                            self._proxy_lock_stopped_reason = (
                                f"Tất cả {lock_info.get('total_endpoints')} tài khoản Proxy đã bị khóa tạm "
                                "(chưa hẹn giờ mở) — đã dừng giao thêm file mới."
                            )
                            self._batch_pending.clear()
                            self._pending_retry_stems.clear()
                            self.retrying_stems.clear()
                            if not in_flight:
                                break
                            self._slot_cv.wait(timeout=0.1)
                            continue
                        if is_judge_mode and hasattr(client, "get_step_wait_info"):
                            step_wait = client.get_step_wait_info("judge", now=now_dispatch)
                            if step_wait is not None:
                                if step_wait.get("recoverable"):
                                    ue = float(step_wait.get("unlock_at_epoch") or 0.0)
                                    lbl = str(step_wait.get("label") or "Proxy")
                                    when_vi = str(step_wait.get("unlock_at_vi") or format_unlock_at_vi(ue, now=now_dispatch))
                                    self._proxy_lock_pause_until = ue
                                    self._proxy_lock_pause_label = lbl
                                    self._proxy_lock_pause_until_vi = when_vi
                                    self._proxy_lock_pause_reason = _format_judge_wait_reason_vi(step_wait)
                                    rem_w = max(0.05, ue - now_dispatch)
                                    self._slot_cv.wait(timeout=min(0.5, rem_w))
                                    continue
                                self._proxy_lock_pause_until = 0.0
                                self._proxy_lock_pause_label = ""
                                self._proxy_lock_pause_until_vi = ""
                                self._proxy_lock_pause_reason = ""
                                self._proxy_lock_stopped_reason = (
                                    f"Đã dừng chấm bù G-Eval: {step_wait.get('reason') or 'tài khoản chuyên chấm không khả dụng.'}"
                                )
                                self._batch_pending.clear()
                                self._pending_retry_stems.clear()
                                self.retrying_stems.clear()
                                if not in_flight:
                                    break
                                self._slot_cv.wait(timeout=0.1)
                                continue
                        if self._proxy_lock_pause_until > 0.0:
                            self._proxy_lock_pause_until = 0.0
                            self._proxy_lock_pause_label = ""
                            self._proxy_lock_pause_until_vi = ""
                            self._proxy_lock_pause_reason = ""
                    if self._outage_pause_until > now_dispatch and not self.stop_requested:
                        # Kiểm tra xem người dùng có vừa mở hạ nhiệt thủ công trong modal RPD không
                        cur_u_seq = int(getattr(client, "_outage_unlock_seq", 0) or 0)
                        if cur_u_seq != self._batch_outage_unlock_seq:
                            self._batch_outage_unlock_seq = cur_u_seq
                            if self._client_outage_remaining_s(client, _primary_llm_step_for_rerun("all", self.cfg)) <= 0.0:
                                self._outage_pause_until = 0.0
                                self._outage_pause_reason = ""
                                self._need_outage_probe = True
                    if self._outage_pause_until > now_dispatch and not self.stop_requested:
                        # Toàn bộ model khả dụng đang hạ nhiệt bão 503 -> tạm dừng thả file mới để bảo toàn 0 RPD thừa
                        pause_rem = self._outage_pause_until - now_dispatch
                        self._slot_cv.wait(timeout=min(0.5, max(0.02, pause_rem)))
                        continue
                    if self._outage_pause_until > 0.0 and self._outage_pause_until <= now_dispatch:
                        self._outage_pause_until = 0.0
                        self._outage_pause_reason = ""
                        # Sau khi hết tạm nghỉ bão 503, chỉ thả đúng 1 file thăm dò trước khi mở lại đa luồng
                        self._need_outage_probe = True
                    allowed = self._allowed_workers_unlocked()
                    if is_judge_mode and hasattr(client, "get_eligible_endpoint_count"):
                        j_ep_n = int(client.get_eligible_endpoint_count("judge") or 0)
                        if j_ep_n >= 1:
                            allowed = min(allowed, j_ep_n)
                    exec_cap = self.executor._max_workers if self.executor else allowed
                    while (
                        not self.stop_requested
                        and self._batch_pending
                        and not self._has_ready_queued_rerun_unlocked(now_dispatch)
                        and self._active_slots_unlocked() < allowed
                        and len(self.running_stems) < exec_cap
                    ):
                        # Nếu đang có 1 file (batch hoặc rerun) thăm dò hồi phục bão 503 -> tuyệt đối không thả thêm
                        if self._outage_probe_in_flight:
                            break
                        if self._need_outage_probe and self._active_slots_unlocked() >= 1:
                            break
                        # Nếu đang có file ở vòng retry >= 2 đang chạy thì giữ 1 luồng để tránh va chạm 429 QPS
                        # (riêng Proxy Web >= 2 tài khoản đang mở đã khóa in_flight<=1 & giãn nhịp riêng từng cổng nên giữ đủ luồng)
                        unlocked_proxy_n = (
                            client.get_unlocked_endpoint_count()
                            if hasattr(client, "get_unlocked_endpoint_count")
                            else len(getattr(client, "base_urls", []) or [])
                        )
                        keep_multi_account_proxy = (
                            getattr(client, "provider", "") == "openai_compat"
                            and unlocked_proxy_n >= 2
                        )
                        if not keep_multi_account_proxy and any(self._retry_counts.get(r_s, 0) >= 2 for r_s in self.running_stems):
                            break
                        chosen = None
                        for cand in self._batch_pending:
                            if (
                                cand not in self.running_stems
                                and cand not in self.rerun_stems
                                and not self._is_stem_queued_unlocked(cand)
                            ):
                                if not keep_multi_account_proxy and self._retry_counts.get(cand, 0) >= 2 and len(self.running_stems) >= 1:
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
                        dispatch_as_probe = False
                        if self._need_outage_probe:
                            self._need_outage_probe = False
                            self._outage_probe_in_flight = True
                            dispatch_as_probe = True
                        fut = self.executor.submit(_process_one, chosen, cancel_ev, dispatch_as_probe)
                        in_flight.add(fut)
                self._slot_cv.wait(timeout=0.05)

        for f in list(in_flight):
            try:
                f.result()
            except Exception:
                pass

        with self._slot_cv:
            self.is_active = False
            self._batch_use_mock = False
            self._batch_mode = "pipeline"
            self._batch_requested_concurrency = None
            self._sync_rerun_concurrency_on_idle_unlocked()
            self._batch_pending.clear()
            self._pending_retry_stems.clear()
            self.retrying_stems.clear()
            self._batch_cancelled_by_user.clear()
            self.running_stems.clear()
            self._outage_pause_until = 0.0
            self._outage_pause_reason = ""
            self._proxy_lock_pause_until = 0.0
            self._proxy_lock_pause_label = ""
            self._proxy_lock_pause_until_vi = ""
            self._proxy_lock_pause_reason = ""
            self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
            if not any(j.get("outage_waiting") for j in self._queued_reruns):
                self._need_outage_probe = False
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
        client: object | None = None,
        llm_step: str | None = None,
        allow_outage_queue: bool = False,
    ) -> tuple[bool, str | None, dict | None]:
        """Đăng ký chạy lại AI cho 1 file theo đúng ngân sách luồng dùng chung và trạng thái bão 503.

        - Nếu toàn bộ model khả dụng cho bước đang hạ nhiệt bão 503 (hoặc batch đang tạm nghỉ bão 503)
          và `allow_outage_queue=True`: đưa ngay vào hàng chờ bão 503 (`_queued_reruns`), không thả chạy mù.
        - Nếu còn slot trống và chưa có file nào sẵn sàng đợi trước: chiếm ngay 1 slot chạy (`rerun_stems`).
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
            now_ts = time.time()
            allowed = self._allowed_workers_unlocked(concurrency)
            if not self.is_active and concurrency is not None:
                self._rerun_requested_concurrency = clamp_workers(concurrency, self.cfg)
            is_non_lite_step = llm_step not in (None, "judge")
            outage_wait_s = 0.0
            outage_reason = ""
            proxy_lock_waiting = False
            proxy_lock_until = 0.0
            if allow_outage_queue and llm_step is not None:
                p_wait_s, p_reason, _, _, p_ue = self._compute_proxy_lock_wait_unlocked(client, now_ts)
                if p_wait_s > 0.0:
                    outage_wait_s = p_wait_s
                    outage_reason = p_reason
                    proxy_lock_waiting = True
                    proxy_lock_until = p_ue
                else:
                    outage_wait_s, outage_reason = self._compute_rerun_outage_wait_unlocked(
                        client,
                        llm_step,
                        now_ts,
                        include_batch_pause=True,
                    )
            must_wait_probe = bool(
                allow_outage_queue
                and not proxy_lock_waiting
                and is_non_lite_step
                and (
                    self._outage_probe_in_flight
                    or (self._need_outage_probe and self._active_slots_unlocked() >= 1)
                )
            )
            is_outage_paused = (outage_wait_s > 0.0) or must_wait_probe
            has_ready_ahead = self._has_ready_queued_rerun_unlocked(now_ts)
            can_run_now = (not is_outage_paused) and (not has_ready_ahead) and (self._active_slots_unlocked() < allowed)
            is_probe_now = False
            if can_run_now and allow_outage_queue and is_non_lite_step and self._need_outage_probe:
                self._need_outage_probe = False
                self._outage_probe_in_flight = True
                is_probe_now = True
            if outage_wait_s > 0.0 and not proxy_lock_waiting and is_non_lite_step:
                self._need_outage_probe = True

            cancel_ev = threading.Event()
            done_ev = threading.Event()
            job_id = uuid.uuid4().hex[:12]
            eff_step = step or "all"
            job = {
                "job_id": job_id,
                "stem": stem,
                "step": eff_step,
                "llm_step": llm_step,
                "client": client,
                "allow_outage_queue": bool(allow_outage_queue),
                "queued_at": now_ts,
                "cancel_ev": cancel_ev,
                "done_ev": done_ev,
                "status": "running" if can_run_now else "queued",
                "outage_waiting": bool(is_outage_paused),
                "proxy_lock_waiting": bool(proxy_lock_waiting),
                "outage_until": proxy_lock_until if proxy_lock_waiting else ((now_ts + outage_wait_s) if outage_wait_s > 0.0 else 0.0),
                "outage_reason": outage_reason if is_outage_paused else "",
                "outage_retries": 0,
                "outage_unlock_seq": int(getattr(client, "_outage_unlock_seq", 0) or 0),
                "is_outage_probe": bool(is_probe_now),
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

        BaseClient.ensure_concurrency_limit(max(1, allowed))
        return True, None, job

    def abort_unstarted_rerun(self, job_id: str) -> None:
        """Hủy đăng ký job rerun khi gặp lỗi trước lúc bắt đầu thực thi (ví dụ thiếu API key)."""
        with self._slot_cv:
            job = self._rerun_jobs.pop(job_id, None)
            if not job:
                return
            stem = job["stem"]
            cancel_ev = job["cancel_ev"]
            if job.get("is_outage_probe"):
                job["is_outage_probe"] = False
                self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
            if self._active_job_id_by_stem.get(stem) == job_id:
                self._active_job_id_by_stem.pop(stem, None)
                self.rerun_stems.pop(stem, None)
            self._remove_queued_job_unlocked(job)
            if self._cancel_events.get(stem) is cancel_ev:
                self._cancel_events.pop(stem, None)
                self._stopping_stems.discard(stem)
            self._sync_rerun_concurrency_on_idle_unlocked()
            job["done_ev"].set()
            self._slot_cv.notify_all()

    def run_rerun_job(
        self,
        job: dict,
        runner: Callable[[threading.Event], tuple[dict, int]],
        on_cancelled: Callable[[], tuple[dict, int]],
    ) -> tuple[dict, int]:
        """Chờ đến lượt (kể cả chờ hạ nhiệt bão 503), chạy `runner(cancel_ev)` và tự thăm dò lại nếu gặp bão 503."""
        stem = job["stem"]
        cancel_ev: threading.Event = job["cancel_ev"]
        acquired_slot = (job["status"] == "running")
        concurrency = job.get("concurrency")
        raw_retries = self.cfg.get("batch_auto_retries", 3)
        try:
            max_auto_retries = max(0, int(raw_retries))
        except (TypeError, ValueError):
            max_auto_retries = 3
        max_outage_retries = max(3, max_auto_retries + 2)
        try:
            while True:
                if not acquired_slot:
                    with self._slot_cv:
                        while True:
                            if cancel_ev.is_set() or job.get("cancelled"):
                                self._remove_queued_job_unlocked(job)
                                if self._cancel_events.get(stem) is cancel_ev:
                                    self._cancel_events.pop(stem, None)
                                    self._stopping_stems.discard(stem)
                                job["status"] = "cancelled"
                                job["outage_waiting"] = False
                                job["outage_until"] = 0.0
                                job["outage_reason"] = ""
                                self._slot_cv.notify_all()
                                break

                            now_w = time.time()
                            j_client = job.get("client")
                            j_llm_step = job.get("llm_step")
                            cur_unlock_seq = int(getattr(j_client, "_outage_unlock_seq", 0) or 0)
                            if cur_unlock_seq != int(job.get("outage_unlock_seq", 0) or 0):
                                job["outage_unlock_seq"] = cur_unlock_seq
                                if self._client_outage_remaining_s(j_client, j_llm_step) <= 0.0:
                                    job["outage_until"] = 0.0

                            out_until = float(job.get("outage_until") or 0.0)
                            if out_until > now_w:
                                wait_rem = out_until - now_w
                                self._slot_cv.wait(timeout=min(0.25, max(0.02, wait_rem)))
                                continue

                            # Kiểm tra lại client trước khi thả (phòng trường hợp probe khác vừa kéo dài hạ nhiệt hoặc toàn bộ Proxy đang khóa)
                            if job.get("allow_outage_queue") and j_llm_step is not None:
                                p_wait_s, p_reason, _, _, p_ue = self._compute_proxy_lock_wait_unlocked(j_client, now_w)
                                if p_wait_s > 0.0:
                                    job["outage_waiting"] = True
                                    job["proxy_lock_waiting"] = True
                                    job["outage_until"] = p_ue
                                    job["outage_reason"] = p_reason
                                    self._slot_cv.wait(timeout=min(0.5, max(0.05, p_wait_s)))
                                    continue
                                if job.get("proxy_lock_waiting"):
                                    job["proxy_lock_waiting"] = False
                                    job["outage_waiting"] = False
                                    job["outage_until"] = 0.0
                                    job["outage_reason"] = ""
                                has_cli_api = hasattr(j_client, "get_earliest_outage_remaining_s")
                                re_wait_s, re_reason = self._compute_rerun_outage_wait_unlocked(
                                    j_client,
                                    j_llm_step,
                                    now_w,
                                    include_batch_pause=not has_cli_api,
                                )
                                if re_wait_s > 0.0:
                                    job["outage_waiting"] = True
                                    job["outage_until"] = now_w + re_wait_s
                                    if re_reason:
                                        job["outage_reason"] = re_reason
                                    if j_llm_step not in (None, "judge"):
                                        self._need_outage_probe = True
                                    self._slot_cv.wait(timeout=min(0.25, max(0.02, re_wait_s)))
                                    continue

                            is_non_lite_step = j_llm_step not in (None, "judge")
                            if (
                                job.get("allow_outage_queue")
                                and is_non_lite_step
                                and self._outage_probe_in_flight
                            ):
                                self._slot_cv.wait(timeout=0.1)
                                continue

                            allowed = self._allowed_workers_unlocked(concurrency)
                            if (
                                allowed <= 0
                                and not job.get("proxy_lock_waiting")
                                and getattr(j_client, "provider", "") == "openai_compat"
                            ):
                                lock_now = (
                                    j_client.get_all_locked_wait_info(now=now_w)
                                    if hasattr(j_client, "get_all_locked_wait_info")
                                    else None
                                )
                                if lock_now is not None and not lock_now.get("has_schedule"):
                                    self._remove_queued_job_unlocked(job)
                                    if self._cancel_events.get(stem) is cancel_ev:
                                        self._cancel_events.pop(stem, None)
                                        self._stopping_stems.discard(stem)
                                    job["status"] = "error"
                                    job["outage_waiting"] = False
                                    job["proxy_lock_waiting"] = False
                                    job["outage_until"] = 0.0
                                    job["outage_reason"] = ""
                                    job["proxy_lock_abort_error"] = (
                                        f"Tất cả {lock_now.get('total_endpoints')} tài khoản Proxy đang bị khóa tạm "
                                        "(chưa hẹn giờ mở). Hãy mở khóa ít nhất 1 tài khoản để chạy AI."
                                    )
                                    self._slot_cv.notify_all()
                                    break
                            first_ready = None
                            for q_item in self._queued_reruns:
                                if (not q_item.get("outage_waiting")) or float(q_item.get("outage_until") or 0.0) <= now_w:
                                    first_ready = q_item
                                    break
                            is_head = bool(first_ready is not None and first_ready["job_id"] == job["job_id"])
                            need_single_probe = bool(
                                job.get("allow_outage_queue")
                                and is_non_lite_step
                                and (job.get("outage_waiting") or self._need_outage_probe)
                            )
                            slot_ok = (
                                (self._active_slots_unlocked() == 0)
                                if need_single_probe
                                else (self._active_slots_unlocked() < allowed)
                            )
                            if is_head and slot_ok:
                                self._remove_queued_job_unlocked(job)
                                self.rerun_stems[stem] = job["step"]
                                job["status"] = "running"
                                job["outage_waiting"] = False
                                job["outage_until"] = 0.0
                                job["outage_reason"] = ""
                                if need_single_probe:
                                    self._need_outage_probe = False
                                    self._outage_probe_in_flight = True
                                    job["is_outage_probe"] = True
                                acquired_slot = True
                                self._slot_cv.notify_all()
                                break
                            self._slot_cv.wait(timeout=0.1)

                if job.get("proxy_lock_abort_error"):
                    err_payload = {
                        "error": str(job["proxy_lock_abort_error"]),
                        "all_proxy_locked": True,
                    }
                    job["status"] = "error"
                    job["result"] = err_payload
                    job["status_code"] = 400
                    self._record_finished_rerun(job, err_payload)
                    return err_payload, 400

                if not acquired_slot or cancel_ev.is_set() or job.get("cancelled"):
                    payload, code = on_cancelled()
                    job["status"] = "cancelled"
                    job["result"] = payload
                    job["status_code"] = code
                    self._record_finished_rerun(job, payload)
                    return payload, code

                payload, code = runner(cancel_ev)

                # Nếu gặp bão 503 toàn bộ model trên luồng chạy lại (async) -> tự đưa vào hàng chờ hạ nhiệt
                # thay vì kết thúc với trạng thái lỗi, và sẽ tự thăm dò lại khi hết hạ nhiệt.
                if (
                    job.get("allow_outage_queue")
                    and isinstance(payload, dict)
                    and payload.get("all_models_outage")
                    and not payload.get("cancelled")
                    and not cancel_ev.is_set()
                    and not job.get("cancelled")
                ):
                    j_client = job.get("client")
                    j_llm_step = job.get("llm_step")
                    outage_retries_so_far = int(job.get("outage_retries", 0) or 0)
                    if (
                        outage_retries_so_far < max_outage_retries
                        and (j_client is None or _client_has_available_quota(j_client))
                    ):
                        retry_after = float(payload.get("outage_retry_after_s") or 0.0)
                        if retry_after <= 0.0:
                            retry_after = self._client_outage_remaining_s(j_client, j_llm_step)
                        client_backoff = float(getattr(j_client, "backoff_max", 0.0) or 0.0)
                        raw_wait = max(1.0 if client_backoff > 0.5 else 0.05, retry_after)
                        eff_pause = self._effective_outage_pause_s(j_client, raw_wait)
                        now_re = time.time()
                        new_until = now_re + eff_pause
                        err_msg = str(
                            payload.get("error")
                            or "Toàn bộ model khả dụng đang hạ nhiệt sau bão 503 để bảo toàn RPD."
                        )
                        requeued = False
                        with self._slot_cv:
                            if not (cancel_ev.is_set() or job.get("cancelled")):
                                if self._active_job_id_by_stem.get(stem) in (None, job["job_id"]):
                                    self.rerun_stems.pop(stem, None)
                                acquired_slot = False
                                if job.get("is_outage_probe"):
                                    job["is_outage_probe"] = False
                                    self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
                                if j_llm_step not in (None, "judge"):
                                    self._need_outage_probe = True
                                job["outage_retries"] = outage_retries_so_far + 1
                                job["status"] = "queued"
                                job["outage_waiting"] = True
                                job["outage_until"] = new_until
                                job["outage_reason"] = err_msg
                                job["outage_unlock_seq"] = int(getattr(j_client, "_outage_unlock_seq", 0) or 0)
                                if j_llm_step not in (None, "judge") and retry_after > 0.0:
                                    if self.is_active:
                                        self._outage_pause_until = max(self._outage_pause_until, new_until)
                                        self._outage_pause_reason = err_msg
                                        self._batch_outage_unlock_seq = int(getattr(j_client, "_outage_unlock_seq", 0) or 0)
                                    if not hasattr(j_client, "get_earliest_outage_remaining_s"):
                                        for o_job in self._queued_reruns:
                                            if o_job.get("outage_waiting") and o_job.get("llm_step") not in (None, "judge"):
                                                o_job["outage_until"] = max(float(o_job.get("outage_until") or 0.0), new_until)
                                self._remove_queued_job_unlocked(job)
                                self._queued_reruns.insert(0, job)
                                self._slot_cv.notify_all()
                                requeued = True
                        if requeued:
                            continue

                with self._slot_cv:
                    if job.get("is_outage_probe"):
                        job["is_outage_probe"] = False
                        self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
                    if isinstance(payload, dict) and payload.get("ok"):
                        j_client = job.get("client")
                        j_llm_step = job.get("llm_step")
                        if j_llm_step not in (None, "judge"):
                            self._need_outage_probe = False
                            batch_step = _primary_llm_step_for_rerun("all", self.cfg)
                            if (
                                self._outage_pause_until > 0.0
                                and (
                                    not hasattr(j_client, "get_earliest_outage_remaining_s")
                                    or self._client_outage_remaining_s(j_client, batch_step) <= 0.0
                                )
                            ):
                                self._outage_pause_until = 0.0
                                self._outage_pause_reason = ""
                            for o_job in self._queued_reruns:
                                if o_job.get("outage_waiting") and o_job.get("llm_step") not in (None, "judge"):
                                    o_cli = o_job.get("client") or j_client
                                    if (
                                        not hasattr(o_cli, "get_earliest_outage_remaining_s")
                                        or self._client_outage_remaining_s(o_cli, o_job.get("llm_step")) <= 0.0
                                    ):
                                        o_job["outage_until"] = 0.0
                        self._slot_cv.notify_all()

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
                if job.get("is_outage_probe"):
                    job["is_outage_probe"] = False
                    self._outage_probe_in_flight = self._has_running_rerun_probe_unlocked()
                job["outage_waiting"] = False
                job["outage_until"] = 0.0
                if acquired_slot and self._active_job_id_by_stem.get(stem) in (None, job["job_id"]):
                    self.rerun_stems.pop(stem, None)
                else:
                    self._remove_queued_job_unlocked(job)
                if self._cancel_events.get(stem) is cancel_ev:
                    self._cancel_events.pop(stem, None)
                    self._stopping_stems.discard(stem)
                if self._active_job_id_by_stem.get(stem) == job["job_id"]:
                    self._active_job_id_by_stem.pop(stem, None)
                self._sync_rerun_concurrency_on_idle_unlocked()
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
            self._sync_rerun_concurrency_on_idle_unlocked()
            self._slot_cv.notify_all()

    def stop_file(self, stem: str) -> dict:
        """Gửi yêu cầu dừng tiến trình AI đang chạy hoặc đang chờ lượt cho một file cụ thể."""
        with self._slot_cv:
            queued_job = self._remove_queued_job_unlocked(stem)
            if queued_job is not None:
                queued_job["cancelled"] = True
                queued_job["outage_waiting"] = False
                queued_job["outage_until"] = 0.0
                queued_job["outage_reason"] = ""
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
                self._sync_rerun_concurrency_on_idle_unlocked()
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
            self._outage_pause_until = 0.0
            self._outage_pause_reason = ""
            self._proxy_lock_pause_until = 0.0
            self._proxy_lock_pause_label = ""
            self._proxy_lock_pause_until_vi = ""
            self._proxy_lock_pause_reason = ""
            self._retry_pause_until = 0.0
            self._outage_probe_in_flight = False
            self._need_outage_probe = False
            active_stems = sorted(set(self.running_stems) | set(self.rerun_stems))
            queued_stems: list[str] = []
            while self._queued_reruns:
                q_job = self._queued_reruns.pop(0)
                q_stem = q_job["stem"]
                queued_stems.append(q_stem)
                q_job["cancelled"] = True
                q_job["outage_waiting"] = False
                q_job["outage_until"] = 0.0
                q_job["outage_reason"] = ""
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
            self._sync_rerun_concurrency_on_idle_unlocked()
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
            batch_mode = self._batch_mode if is_active else "pipeline"
            total = self.total
            done_count = self.done_count
            err_count = self.err_count
            stopped = self.stop_requested
            retry_round = self.retry_round
            retrying_list = list(self.retrying_stems)
            pending_retry_list = list(self._pending_retry_stems)
            retry_until_draft_flag = bool(self._retry_until_draft)
            allowed_workers = self._allowed_workers_unlocked()
            now_st = time.time()
            retry_pause_remaining_s = (
                max(0, int(round(self._retry_pause_until - now_st)))
                if (is_active and self._retry_pause_until > now_st)
                else 0
            )
            queued_reruns = [
                {
                    "job_id": j["job_id"],
                    "stem": j["stem"],
                    "step": j["step"],
                    "position": idx,
                    "queued_at": j["queued_at"],
                    "outage_waiting": bool(j.get("outage_waiting")),
                    "proxy_lock_waiting": bool(j.get("proxy_lock_waiting")),
                    "outage_remaining_s": (
                        max(0, int(round(float(j.get("outage_until") or 0.0) - now_st)))
                        if j.get("outage_waiting")
                        else 0
                    ),
                    "outage_reason": str(j.get("outage_reason") or "") if j.get("outage_waiting") else "",
                    "outage_retries": int(j.get("outage_retries", 0) or 0),
                }
                for idx, j in enumerate(self._queued_reruns, start=1)
            ]
            batch_pending_stems = list(self._batch_pending)
            batch_pending_count = len(batch_pending_stems)
            batch_outage_rem = (
                max(0, int(round(self._outage_pause_until - now_st)))
                if (is_active and self._outage_pause_until > now_st)
                else 0
            )
            batch_proxy_lock_rem = (
                max(1, int(-(-(self._proxy_lock_pause_until - now_st) // 1)))
                if (is_active and self._proxy_lock_pause_until > now_st)
                else 0
            )
            rerun_proxy_lock_items = [
                q for q in queued_reruns if q.get("proxy_lock_waiting") and q["outage_remaining_s"] > 0
            ]
            if batch_proxy_lock_rem > 0:
                proxy_lock_pause_remaining_s = batch_proxy_lock_rem
                proxy_lock_pause_reason = self._proxy_lock_pause_reason
                proxy_lock_pause_label = self._proxy_lock_pause_label
                proxy_lock_pause_until_vi = self._proxy_lock_pause_until_vi
            elif rerun_proxy_lock_items:
                best_rq = min(rerun_proxy_lock_items, key=lambda q: q["outage_remaining_s"])
                proxy_lock_pause_remaining_s = int(best_rq["outage_remaining_s"])
                proxy_lock_pause_reason = str(best_rq.get("outage_reason") or "")
                proxy_lock_pause_label = self._proxy_lock_pause_label
                proxy_lock_pause_until_vi = self._proxy_lock_pause_until_vi
            else:
                proxy_lock_pause_remaining_s = 0
                proxy_lock_pause_reason = ""
                proxy_lock_pause_label = ""
                proxy_lock_pause_until_vi = ""
            proxy_lock_stopped_reason = self._proxy_lock_stopped_reason
            rerun_outage_rems = [
                q["outage_remaining_s"]
                for q in queued_reruns
                if q["outage_waiting"] and not q.get("proxy_lock_waiting") and q["outage_remaining_s"] > 0
            ]
            if batch_outage_rem > 0:
                outage_pause_remaining_s = batch_outage_rem
                outage_pause_reason = self._outage_pause_reason
            elif rerun_outage_rems:
                outage_pause_remaining_s = min(rerun_outage_rems)
                outage_pause_reason = next(
                    (q["outage_reason"] for q in queued_reruns if q["outage_waiting"] and q["outage_reason"]),
                    self._outage_pause_reason,
                )
            else:
                outage_pause_remaining_s = 0
                outage_pause_reason = ""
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
        queued_outage_stems = [q["stem"] for q in queued_reruns if q.get("outage_waiting")]
        queued_outage_s = {q["stem"]: q.get("outage_remaining_s", 0) for q in queued_reruns if q.get("outage_waiting")}

        keys = _cfg_mod.get_api_keys()
        scaling = get_pool_scaling(self.cfg, api_keys=keys)
        provider = _cfg_mod.get_llm_provider(self.cfg)
        prov_info = get_provider_summary(self.cfg)
        proxy_endpoints: list[dict] = []
        proxy_model_outages: list[dict] = []
        running_endpoints: dict[str, str] = {}
        if provider == "openai_compat":
            from .provider_service import (
                build_proxy_endpoints_snapshot,
                build_proxy_model_outages_snapshot,
            )

            live_cli = get_live_client_if_any(self.cfg)
            proxy_endpoints = build_proxy_endpoints_snapshot(self.cfg, live_client=live_cli)
            proxy_model_outages = build_proxy_model_outages_snapshot(self.cfg, live_client=live_cli)
            for ep_st in proxy_endpoints:
                a_stem = str(ep_st.get("active_stem") or "")
                if a_stem:
                    running_endpoints[a_stem] = str(ep_st.get("short_label") or ep_st.get("label") or "")
            if len(proxy_endpoints) > 1:
                for rs in all_running:
                    if rs not in running_endpoints:
                        running_endpoints[rs] = "chờ TK rảnh"
        return {
            "active": is_active,
            "mode": batch_mode,
            "total": total,
            "done_count": done_count,
            "err_count": err_count,
            "retry_round": retry_round,
            "retry_until_draft": retry_until_draft_flag,
            "retry_pause_remaining_s": retry_pause_remaining_s,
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
            "running_endpoints": running_endpoints,
            "proxy_endpoints": proxy_endpoints,
            "proxy_model_outages": proxy_model_outages,
            "allowed_workers": allowed_workers,
            "active_worker_count": len(all_running),
            "queued_reruns": queued_reruns,
            "queued_rerun_stems": queued_stems,
            "queued_rerun_steps": queued_steps,
            "queued_rerun_positions": queued_positions,
            "queued_rerun_outage_stems": queued_outage_stems,
            "queued_rerun_outage_s": queued_outage_s,
            "batch_pending_stems": batch_pending_stems,
            "batch_pending_count": batch_pending_count,
            "outage_pause_remaining_s": outage_pause_remaining_s,
            "outage_pause_reason": outage_pause_reason,
            "proxy_lock_pause_remaining_s": proxy_lock_pause_remaining_s,
            "proxy_lock_pause_reason": proxy_lock_pause_reason,
            "proxy_lock_pause_label": proxy_lock_pause_label,
            "proxy_lock_pause_until_vi": proxy_lock_pause_until_vi,
            "proxy_lock_stopped_reason": proxy_lock_stopped_reason,
            "recent_rerun_results": recent_results,
            "stopping_stems": stopping_list,
            "completed": completed_list,
            "cancelled": cancelled_list,
            "skipped_suspicious": skipped_suspicious_list,
            "errors": errors_dict,
            "stopped": stopped,
            "llm_provider": provider,
            "provider_info": prov_info,
            "api_key_count": len(keys),
            "pool_scaling": scaling,
            "rpd_status": get_rpd_status(self.cfg, api_keys=keys),
        }
