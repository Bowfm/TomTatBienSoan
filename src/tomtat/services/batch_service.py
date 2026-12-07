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
    bind_defer_judge_context,
    bind_judge_all_accounts_context,
    bind_judge_backfill_context,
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
        self._pipeline_active: bool = False
        self._pipeline_run_seq: int = 0
        self._pipeline_auto_started_judge: bool = False
        self._pipeline_last_finished_summary: dict | None = None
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
        self._active_batch_client: object | None = None
        self._proxy_lock_change_seq: int = 0
        self.executor: ThreadPoolExecutor | None = None
        # Làn chấm bù G-Eval độc lập (BUG-139: chạy song song cùng đợt Chạy AI chính trên TK judge_only,
        # hoặc tự nối tiếp ngay sau khi đợt chính xong trên pool dùng chung)
        self._judge_active: bool = False
        self._judge_run_seq: int = 0
        self._judge_stop_requested: bool = False
        self._judge_use_mock: bool = False
        self._judge_requested_concurrency: int | None = None
        self._judge_stems: list[str] = []
        self._judge_total: int = 0
        self._judge_done_count: int = 0
        self._judge_err_count: int = 0
        self._judge_running_stems: set[str] = set()
        self._judge_pending: deque[str] = deque()
        self._judge_cancelled_by_user: set[str] = set()
        self._judge_completed_stems: list[str] = []
        self._judge_cancelled_stems: list[str] = []
        self._judge_errors: dict[str, str] = {}
        self._judge_pause_until: float = 0.0
        self._judge_pause_reason: str = ""
        self._judge_pause_label: str = ""
        self._judge_pause_until_vi: str = ""
        self._judge_stopped_reason: str = ""
        self._judge_waiting_state: str = ""
        self._judge_all_accounts_active: bool = False
        self._judge_auto_triggered: bool = False
        self._judge_follow_pipeline: bool = False
        self._judge_suppressed_for_pipeline_seq: int = 0
        self._judge_client: object | None = None
        self._judge_executor: ThreadPoolExecutor | None = None
        self._judge_last_finished_summary: dict | None = None
        self._last_finished_mode: str = "pipeline"

    @property
    def is_active(self) -> bool:
        return self._pipeline_active or self._judge_active

    @is_active.setter
    def is_active(self, value: bool) -> None:
        val = bool(value)
        self._pipeline_active = val
        if not val:
            self._judge_active = False

    @property
    def _batch_mode(self) -> str:
        if self._pipeline_active:
            return "pipeline"
        if self._judge_active:
            return "judge"
        return "pipeline"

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

    def _is_pro_judge_backfill_enabled(self) -> bool:
        """Trả True khi người dùng chủ động bật tùy chọn cho phép TK Pro chấm bù G-Eval (BUG-140 / BUG-141)."""
        if _cfg_mod.get_llm_provider(self.cfg) != "openai_compat":
            return False
        return bool((_cfg_mod.get_openai_compat_config(self.cfg) or {}).get("allow_pro_judge_backfill", False))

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

    @staticmethod
    def _is_judge_rerun_step(step: str | None) -> bool:
        return str(step or "").strip().lower() == "judge"

    @classmethod
    def _rerun_lane_key(cls, step: str | None, llm_step: str | None) -> str:
        if cls._is_judge_rerun_step(step):
            return "judge"
        if llm_step is None:
            return "inspect"
        return "non_judge"

    def _has_ready_queued_rerun_unlocked(self, now: float, *, lane_key: str | None = None) -> bool:
        for j in self._queued_reruns:
            if j.get("outage_waiting") and float(j.get("outage_until") or 0.0) > now:
                continue
            if lane_key is not None and self._rerun_lane_key(j.get("step"), j.get("llm_step")) != lane_key:
                continue
            return True
        return False

    def _has_active_non_judge_work_unlocked(
        self,
        now: float | None = None,
        *,
        include_pipeline: bool = True,
        exclude_stem: str | None = None,
    ) -> bool:
        """Trả True nếu đang có đợt Chạy AI chính (`pipeline`) hoặc lượt rerun ngoài-judge đang chạy/chờ sẵn."""
        if include_pipeline and self._pipeline_active:
            return True
        if any(
            st_k != exclude_stem and str(stp or "").strip().lower() not in ("judge", "inspect")
            for st_k, stp in self.rerun_stems.items()
        ):
            return True
        cur_now = time.time() if now is None else float(now)
        for j in self._queued_reruns:
            if exclude_stem and j.get("stem") == exclude_stem:
                continue
            if j.get("outage_waiting") and float(j.get("outage_until") or 0.0) > cur_now:
                continue
            if self._rerun_lane_key(j.get("step"), j.get("llm_step")) == "non_judge":
                return True
        return False

    def has_active_non_judge_work(self, *, exclude_stem: str | None = None) -> bool:
        with self.lock:
            return self._has_active_non_judge_work_unlocked(exclude_stem=exclude_stem)

    def _count_non_judge_demand_unlocked(
        self,
        now: float | None = None,
        *,
        include_pipeline: bool = True,
        exclude_running_stem: str | None = None,
        exclude_stem: str | None = None,
    ) -> int:
        """Đếm tổng nhu cầu tài khoản Pro (ngoài-judge) hiện có: bài chính đang chạy/chờ/chờ retry
        và các lượt rerun ngoài-judge đang chạy hoặc sẵn sàng chạy (BUG-143)."""
        demand = 0
        if include_pipeline and self._pipeline_active:
            run_n = len(self.running_stems)
            if exclude_running_stem and exclude_running_stem in self.running_stems:
                run_n -= 1
            demand += max(0, run_n) + len(self._batch_pending) + len(self._pending_retry_stems)
        demand += sum(
            1
            for st_k, stp in self.rerun_stems.items()
            if st_k != exclude_stem and str(stp or "").strip().lower() not in ("judge", "inspect")
        )
        cur_now = time.time() if now is None else float(now)
        for j in self._queued_reruns:
            if exclude_stem and j.get("stem") == exclude_stem:
                continue
            if j.get("outage_waiting") and float(j.get("outage_until") or 0.0) > cur_now:
                continue
            if self._rerun_lane_key(j.get("step"), j.get("llm_step")) == "non_judge":
                demand += 1
        return demand

    def _get_idle_pro_surplus_unlocked(
        self,
        client: object | None = None,
        now: float | None = None,
        *,
        include_pipeline: bool = True,
        exclude_running_stem: str | None = None,
        exclude_stem: str | None = None,
    ) -> int:
        """Tính số tài khoản Pro (ngoài-judge) thực sự đang dư rảnh có thể phụ chấm G-Eval (BUG-143).

        Công thức co giãn theo tỷ lệ: `max(0, non_judge_endpoints - remaining_non_judge_demand)`.
        Luôn bằng 0 khi người dùng tắt `allow_pro_judge_backfill` hoặc pool không có TK `judge_only` độc quyền.
        """
        if self._judge_use_mock or self._batch_use_mock or not self._is_pro_judge_backfill_enabled():
            return 0
        is_disj, info = self._is_disjoint_judge_only_pool_unlocked(client=client, now=now)
        if not is_disj or not isinstance(info, dict):
            return 0
        nj_eps = max(0, int(info.get("non_judge_endpoints") or 0))
        if nj_eps <= 0:
            return 0
        demand = self._count_non_judge_demand_unlocked(
            now=now,
            include_pipeline=include_pipeline,
            exclude_running_stem=exclude_running_stem,
            exclude_stem=exclude_stem,
        )
        return max(0, nj_eps - demand)

    def has_idle_pro_surplus(
        self,
        client: object | None = None,
        *,
        exclude_stem: str | None = None,
    ) -> bool:
        with self.lock:
            return self._get_idle_pro_surplus_unlocked(client=client, exclude_stem=exclude_stem) > 0

    def _is_disjoint_judge_only_pool_unlocked(
        self,
        client: object | None = None,
        now: float | None = None,
    ) -> tuple[bool, dict | None]:
        cli = client or self._judge_client or self._active_batch_client
        if cli is None and _cfg_mod.get_llm_provider(self.cfg) == "openai_compat":
            cli = get_live_client_if_any(self.cfg)
        if cli is None or getattr(cli, "provider", "") != "openai_compat":
            return False, None
        if not hasattr(cli, "get_judge_lane_capacity"):
            return False, None
        try:
            info = cli.get_judge_lane_capacity(now=now)
        except Exception:
            return False, None
        if not isinstance(info, dict) or not info.get("disjoint"):
            return False, None
        return True, info

    def _is_judge_all_accounts_mode_unlocked(
        self,
        client: object | None = None,
        now: float | None = None,
        *,
        include_pipeline: bool = True,
    ) -> bool:
        """Trả True khi làn Chấm bù G-Eval được phép huy động các TK Pro mở (cùng TK Edu, BUG-140 / BUG-141 / BUG-143):
        người dùng bật `allow_pro_judge_backfill=true`, pool có TK `judge_only` độc quyền VÀ
        (không còn bài chính đang chạy/chờ HOẶC đang có ít nhất 1 TK Pro dư rảnh ở khúc cuối)."""
        if self._judge_use_mock or not self._is_pro_judge_backfill_enabled():
            return False
        is_disjoint, _ = self._is_disjoint_judge_only_pool_unlocked(client=client, now=now)
        if not is_disjoint:
            return False
        if not self._has_active_non_judge_work_unlocked(now=now, include_pipeline=include_pipeline):
            return True
        return self._get_idle_pro_surplus_unlocked(
            client=client,
            now=now,
            include_pipeline=include_pipeline,
        ) > 0

    def _get_judge_batch_lane_caps_unlocked(
        self,
        allowed: int,
        client: object | None = None,
        now: float | None = None,
    ) -> dict | None:
        """Tính năng lực 2 làn tách rời `judge` vs `non_judge` khi làn chấm bù G-Eval đang hoạt động
        trên pool `openai_compat` có tài khoản `judge_only` độc quyền (BUG-138..BUG-143).

        - Khi tắt `allow_pro_judge_backfill` (mặc định): luôn giữ tách 2 làn để chấm bù G-Eval chỉ chạy
          trên các TK `judge_only` (tuyệt đối không đụng TK Pro kể cả khi rảnh).
        - Khi bật `allow_pro_judge_backfill` và hệ thống đã xong hết bài chính (rảnh): trả `None`
          để làn chấm bù mở rộng chạy song song trên toàn bộ TK mở (Pro/Ultra + Edu).
        - Khi bật `allow_pro_judge_backfill` và đang có bài chính: tính số TK Pro dư rảnh
          `surplus = max(0, non_judge_endpoints - demand)`.
          + Nếu `surplus > 0`: luôn giữ trước `reserved_nj = min(allowed, nj_eps, demand)` slot cho bài chính,
            và cho phép làn `judge` mượn tối đa `surplus` TK Pro rảnh cộng thêm TK Edu sẵn sàng
            (`judge_cap = max(0, min(allowed - reserved_nj, eff_edu_eps + surplus))`).
          + Nếu `surplus == 0` và `j_eps == 0`: trả `None` để bài chính dùng trọn TK Pro,
            còn làn chấm bù chờ tới khi có TK Pro rảnh hoặc xong hết bài."""
        if not self._judge_active or self._judge_use_mock:
            return None
        pro_backfill_on = self._is_pro_judge_backfill_enabled()
        if pro_backfill_on and not self._has_active_non_judge_work_unlocked(now=now):
            return None
        is_disjoint, info = self._is_disjoint_judge_only_pool_unlocked(client=client, now=now)
        if not is_disjoint or not isinstance(info, dict):
            return None
        j_eps = max(0, int(info.get("judge_endpoints") or 0))
        nj_eps = max(0, int(info.get("non_judge_endpoints") or 0))
        demand = self._count_non_judge_demand_unlocked(now=now)
        surplus = (
            max(0, nj_eps - demand)
            if (pro_backfill_on and not self._batch_use_mock and nj_eps > 0)
            else 0
        )
        if pro_backfill_on and j_eps <= 0 and surplus <= 0:
            return None
        eff_edu_eps = j_eps
        if surplus > 0 and j_eps > 0:
            cli_chk = client or self._judge_client or self._active_batch_client
            if cli_chk is None and _cfg_mod.get_llm_provider(self.cfg) == "openai_compat":
                cli_chk = get_live_client_if_any(self.cfg)
            if cli_chk is not None and hasattr(cli_chk, "get_step_wait_info"):
                try:
                    edu_wait = cli_chk.get_step_wait_info("judge", allow_all_accounts=False, now=now)
                except TypeError:
                    try:
                        edu_wait = cli_chk.get_step_wait_info("judge", now=now)
                    except Exception:
                        edu_wait = None
                except Exception:
                    edu_wait = None
                if edu_wait is not None:
                    eff_edu_eps = 0
        if surplus > 0:
            reserved_nj = min(allowed, nj_eps, demand)
            eff_j_eps = eff_edu_eps + surplus
            judge_cap = max(0, min(allowed - reserved_nj, eff_j_eps))
        else:
            eff_j_eps = j_eps
            judge_cap = min(allowed, j_eps) if j_eps > 0 else 0
        active_judge_reruns = sum(
            1 for stp in self.rerun_stems.values() if self._is_judge_rerun_step(stp)
        )
        active_judge = len(self._judge_running_stems) + active_judge_reruns
        active_non_judge_reruns = sum(
            1
            for stp in self.rerun_stems.values()
            if str(stp or "").strip().lower() not in ("judge", "inspect")
        )
        active_non_judge = len(self.running_stems) + active_non_judge_reruns
        return {
            "judge_endpoints": j_eps,
            "non_judge_endpoints": nj_eps,
            "surplus_pro_endpoints": surplus,
            "effective_judge_endpoints": eff_j_eps,
            "judge_cap": judge_cap,
            "non_judge_cap": min(allowed, nj_eps) if nj_eps > 0 else 0,
            "active_judge": active_judge,
            "active_non_judge": active_non_judge,
            "allow_all_accounts": bool(surplus > 0),
        }

    def _has_blocking_ready_rerun_for_judge_lane_unlocked(
        self,
        now: float,
        active_non_judge: int,
        non_judge_cap: int,
    ) -> bool:
        """Chỉ nhường slot làn `judge` khi có rerun `judge`, rerun `inspect`, hoặc rerun `non_judge`
        thực sự còn chỗ ở làn `non_judge` (tức chỉ đang bị chặn bởi trần tổng `concurrency`, tránh bỏ đói)."""
        for j in self._queued_reruns:
            if j.get("outage_waiting") and float(j.get("outage_until") or 0.0) > now:
                continue
            if self._is_judge_rerun_step(j.get("step")):
                return True
            if j.get("llm_step") is None:
                return True
            if non_judge_cap <= 0 or active_non_judge < non_judge_cap:
                return True
        return False

    def _evaluate_rerun_slot_unlocked(
        self,
        step: str | None,
        llm_step: str | None,
        allowed: int,
        client: object | None,
        now: float,
    ) -> tuple[bool, str | None, str]:
        """Kiểm tra slot trống cho 1 lượt rerun theo tổng `allowed` và làn độc quyền `judge_only` (nếu có).

        Trả về `(slot_ok, fifo_lane_key, lane_queue_reason)`.
        """
        total_ok = self._active_slots_unlocked() < allowed
        lane_caps = self._get_judge_batch_lane_caps_unlocked(allowed, client=client, now=now)
        if lane_caps is None:
            return total_ok, None, ""
        if self._is_judge_rerun_step(step):
            eff_j_eps = int(lane_caps.get("effective_judge_endpoints", lane_caps["judge_endpoints"]) or 0)
            if eff_j_eps >= 1:
                if lane_caps["active_judge"] >= lane_caps["judge_cap"]:
                    j_lbl = (
                        "tài khoản chấm G-Eval (gồm TK Pro rảnh)"
                        if lane_caps.get("allow_all_accounts")
                        else "tài khoản chuyên chấm G-Eval"
                    )
                    reason = (
                        f"Đang chạy đủ {lane_caps['active_judge']}/{lane_caps['judge_cap']} {j_lbl}"
                        if total_ok
                        else ""
                    )
                    return False, "judge", reason
            return total_ok, "judge", ""
        if llm_step is not None:
            if lane_caps["non_judge_endpoints"] >= 1:
                if lane_caps["active_non_judge"] >= lane_caps["non_judge_cap"]:
                    reason = ""
                    if total_ok:
                        j_eps = lane_caps["judge_endpoints"]
                        j_note = f" ({j_eps} TK dành riêng chấm G-Eval)" if j_eps > 0 else ""
                        reason = (
                            f"Đang chạy đủ {lane_caps['active_non_judge']}/{lane_caps['non_judge_cap']} "
                            f"tài khoản xử lý bài{j_note}"
                        )
                    return False, "non_judge", reason
            return total_ok, "non_judge", ""
        return total_ok, None, ""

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
            elif self._pipeline_active:
                self._proxy_lock_pause_until = ue
                self._proxy_lock_pause_reason = reason
                self._proxy_lock_pause_label = lbl
                self._proxy_lock_pause_until_vi = when_vi
            if self._judge_active:
                j_cli = self._judge_client or live
                pro_backfill_j = self._is_pro_judge_backfill_enabled()
                allow_all_j = self._is_judge_all_accounts_mode_unlocked(client=j_cli, now=now_n)
                self._judge_all_accounts_active = allow_all_j
                is_disj_j, _ = self._is_disjoint_judge_only_pool_unlocked(client=j_cli, now=now_n)
                if j_cli is not None and hasattr(j_cli, "get_step_wait_info"):
                    try:
                        j_wait = j_cli.get_step_wait_info(
                            "judge",
                            allow_all_accounts=allow_all_j if is_disj_j else None,
                            now=now_n,
                        )
                    except TypeError:
                        j_wait = j_cli.get_step_wait_info("judge", now=now_n)
                else:
                    j_wait = None
                if (
                    j_wait is not None
                    and is_disj_j
                    and pro_backfill_j
                    and not allow_all_j
                    and j_cli is not None
                    and hasattr(j_cli, "get_step_wait_info")
                ):
                    try:
                        j_wait_all = j_cli.get_step_wait_info("judge", allow_all_accounts=True, now=now_n)
                    except TypeError:
                        j_wait_all = None
                    if j_wait_all is None or j_wait_all.get("recoverable"):
                        j_wait = None
                if j_wait is None:
                    self._judge_pause_until = 0.0
                    self._judge_pause_reason = ""
                    self._judge_pause_label = ""
                    self._judge_pause_until_vi = ""
                    if self._judge_waiting_state == "cooldown_pause" or (
                        allow_all_j and self._judge_waiting_state == "waiting_pipeline_done"
                    ):
                        self._judge_waiting_state = ""
                elif j_wait.get("recoverable"):
                    self._judge_pause_until = float(j_wait.get("unlock_at_epoch") or 0.0)
                    self._judge_pause_label = str(j_wait.get("label") or "Proxy")
                    self._judge_pause_until_vi = str(j_wait.get("unlock_at_vi") or "")
                    self._judge_pause_reason = _format_judge_wait_reason_vi(j_wait)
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

    def _effective_batch_requested_conc_unlocked(self) -> int | None:
        caps: list[int] = []
        if self._pipeline_active and self._batch_requested_concurrency:
            caps.append(self._batch_requested_concurrency)
        if self._judge_active and self._judge_requested_concurrency:
            caps.append(self._judge_requested_concurrency)
        return min(caps) if caps else None

    def _is_batch_mock_only_unlocked(self) -> bool:
        if self._pipeline_active and self._judge_active:
            return self._batch_use_mock and self._judge_use_mock
        if self._pipeline_active:
            return self._batch_use_mock
        if self._judge_active:
            return self._judge_use_mock
        return False

    def _allowed_workers_unlocked(self, requested_concurrency: int | None = None) -> int:
        batch_cap = self._effective_batch_requested_conc_unlocked()
        if _cfg_mod.get_llm_provider(self.cfg) == "openai_compat" and not self._is_batch_mock_only_unlocked():
            scaling = get_pool_scaling(self.cfg)
            locked_eps = int(scaling.get("locked_endpoint_count") or 0)
            endpoint_count = int(scaling.get("endpoint_count") or 0)
            if locked_eps > 0 and endpoint_count > 0:
                full_cap = max(1, int(scaling.get("max_workers") or 1))
                active_eps = int(scaling.get("active_endpoint_count", 0))
                desired = full_cap
                if self.is_active and batch_cap:
                    desired = min(desired, batch_cap)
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
        if self.is_active and batch_cap:
            limit = min(limit, batch_cap)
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
        return len(self.running_stems | self._judge_running_stems | set(self.rerun_stems.keys()))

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
            return sorted(self.running_stems | self._judge_running_stems | set(self.rerun_stems.keys()))

    def check_stem_busy(self, stem: str) -> str | None:
        """Kiểm tra nhanh O(1) xem một file có đang chạy hoặc đang chờ lượt AI hay không."""
        with self.lock:
            if stem in self.running_stems or stem in self._judge_running_stems or stem in self.rerun_stems:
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
            if not self._pipeline_active or self.stop_requested:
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

    def _should_defer_pipeline_judge_unlocked(
        self,
        client: object | None,
        *,
        use_mock: bool = False,
        now: float | None = None,
    ) -> bool:
        """Trả True khi đợt `▶ Chạy AI` nên tách pha Chấm G-Eval ra khỏi luồng tạo nháp TK Pro (BUG-142).

        Kích hoạt khi pool Proxy có TK `judge_only` độc quyền (`disjoint=True`), có ít nhất 1 TK Pro tạo nháp
        (`non_judge_endpoints >= 1`) và `judge.enabled=True`: luồng Pro chốt `Đã có nháp` rồi nhả slot ngay
        để không bao giờ xảy ra nghẽn 4–5 luồng ôm slot chờ 1 TK Edu trong khi các TK Pro ngồi rảnh.
        """
        if use_mock or self._batch_use_mock:
            return False
        if not bool((self.cfg.get("judge") or {}).get("enabled", False)):
            return False
        is_disj, info = self._is_disjoint_judge_only_pool_unlocked(client=client, now=now)
        if not is_disj or not isinstance(info, dict):
            return False
        return int(info.get("non_judge_endpoints") or 0) >= 1

    def _start_auto_tail_pro_judge_unlocked(
        self,
        client: object | None,
        *,
        exclude_running_stem: str | None = None,
    ) -> list[str]:
        """Tự động khởi chạy làn `🎯 Chấm bù G-Eval` ngay ở khúc cuối đợt `▶ Chạy AI` khi đã bật
        `allow_pro_judge_backfill=true` và có ít nhất 1 TK Pro đang dư rảnh (`surplus >= 1`),
        kể cả khi TK chuyên chấm G-Eval đang bị khóa hoặc tạm nghỉ (BUG-143).

        Gọi trong `with self._slot_cv:`; trả về danh sách stems cần spawn thread `_run_judge_all` sau khi nhả lock.
        """
        if not self._pipeline_active or self.stop_requested or self._batch_use_mock:
            return []
        if self._judge_active or self._judge_stop_requested:
            return []
        if self._judge_suppressed_for_pipeline_seq == self._pipeline_run_seq:
            return []
        if not bool((self.cfg.get("judge") or {}).get("enabled", False)):
            return []
        if not self._is_pro_judge_backfill_enabled():
            return []
        surplus = self._get_idle_pro_surplus_unlocked(
            client=client,
            exclude_running_stem=exclude_running_stem,
        )
        if surplus <= 0:
            return []
        jw_all: dict | None = None
        if client is not None and hasattr(client, "get_step_wait_info"):
            try:
                jw_all = client.get_step_wait_info("judge", allow_all_accounts=True)
            except TypeError:
                jw_all = client.get_step_wait_info("judge")
        if jw_all is not None and not jw_all.get("recoverable"):
            return []

        files_map = self._files_resolver(self.cfg)
        active_pipe_running = (
            self.running_stems - {exclude_running_stem}
            if exclude_running_stem
            else set(self.running_stems)
        )
        eligible: list[str] = []
        for s_cand in sorted(files_map.keys(), reverse=True):
            if (
                s_cand in active_pipe_running
                or s_cand in self._batch_pending
                or s_cand in self._pending_retry_stems
                or s_cand in self.rerun_stems
                or self._is_stem_queued_unlocked(s_cand)
            ):
                continue
            blocked_c, _ = self._is_stem_suspicious_blocked(s_cand, files_map)
            if blocked_c:
                continue
            if not self._is_stem_eligible_for_judge_backfill(s_cand, files_map):
                continue
            eligible.append(s_cand)
        if not eligible:
            return []

        self._judge_active = True
        self._judge_run_seq += 1
        self._judge_stop_requested = False
        self._judge_use_mock = False
        self._judge_auto_triggered = True
        self._judge_follow_pipeline = True
        self._judge_all_accounts_active = True
        self._pipeline_auto_started_judge = True
        self._judge_stopped_reason = ""
        if jw_all is not None and jw_all.get("recoverable"):
            self._judge_pause_until = float(jw_all.get("unlock_at_epoch") or 0.0)
            self._judge_pause_label = str(jw_all.get("label") or "Proxy")
            self._judge_pause_until_vi = str(jw_all.get("unlock_at_vi") or "")
            self._judge_pause_reason = _format_judge_wait_reason_vi(jw_all)
            self._judge_waiting_state = "cooldown_pause"
        else:
            self._judge_pause_until = 0.0
            self._judge_pause_label = ""
            self._judge_pause_until_vi = ""
            self._judge_pause_reason = ""
            self._judge_waiting_state = ""
        self._judge_stems = list(eligible)
        self._judge_total = len(eligible)
        self._judge_done_count = 0
        self._judge_err_count = 0
        self._judge_running_stems = set()
        self._judge_pending = deque(eligible)
        self._judge_cancelled_by_user.clear()
        self._judge_completed_stems = []
        self._judge_cancelled_stems = []
        self._judge_errors = {}
        scaling_j = get_pool_scaling(self.cfg)
        full_cap_j = max(1, int(scaling_j.get("max_workers") or 1))
        req_conc_j = (
            max(1, min(int(self._batch_requested_concurrency), full_cap_j))
            if self._batch_requested_concurrency
            else full_cap_j
        )
        self._judge_requested_concurrency = req_conc_j
        from ..llm.base import _effective_semaphore_limit
        BaseClient.ensure_concurrency_limit(
            _effective_semaphore_limit(self.cfg, scaling_j, requested_workers=req_conc_j)
        )
        self._judge_executor = ThreadPoolExecutor(
            max_workers=max(1, req_conc_j),
            thread_name_prefix="tomtat_judge_batch",
        )
        return list(eligible)

    def _start_auto_parallel_judge_unlocked(
        self,
        stem: str,
        client: object | None,
    ) -> list[str]:
        """Tự động khởi chạy làn `🎯 Chấm G-Eval` song song trên TK `judge_only` ngay khi bài nháp đầu tiên xong (BUG-142),
        hoặc tự khởi chạy sớm trên các TK Pro dư rảnh ở khúc cuối khi bật `allow_pro_judge_backfill` (BUG-143).

        Gọi trong `with self._slot_cv:`; trả về danh sách stems nếu cần spawn thread `_run_judge_all` ngay sau khi nhả lock.
        """
        if not self._pipeline_active or self.stop_requested:
            return []
        if self._judge_active or self._judge_stop_requested:
            return []
        if self._judge_suppressed_for_pipeline_seq == self._pipeline_run_seq:
            return []
        if not bool((self.cfg.get("judge") or {}).get("enabled", False)):
            return []
        is_disj, info = self._is_disjoint_judge_only_pool_unlocked(client=client)
        if not is_disj or not isinstance(info, dict):
            return []
        if int(info.get("judge_endpoints") or 0) <= 0:
            return self._start_auto_tail_pro_judge_unlocked(client, exclude_running_stem=stem)

        jw_edu: dict | None = None
        if client is not None and hasattr(client, "get_step_wait_info"):
            try:
                jw_edu = client.get_step_wait_info("judge", allow_all_accounts=False)
            except TypeError:
                jw_edu = client.get_step_wait_info("judge")
        if jw_edu is not None:
            tail_stems = self._start_auto_tail_pro_judge_unlocked(client, exclude_running_stem=stem)
            if tail_stems:
                return tail_stems
            if not jw_edu.get("recoverable"):
                return []

        self._judge_active = True
        self._judge_run_seq += 1
        self._judge_stop_requested = False
        self._judge_use_mock = False
        self._judge_auto_triggered = True
        self._judge_follow_pipeline = True
        self._judge_all_accounts_active = False
        self._judge_stopped_reason = ""
        if jw_edu is not None and jw_edu.get("recoverable"):
            self._judge_pause_until = float(jw_edu.get("unlock_at_epoch") or 0.0)
            self._judge_pause_label = str(jw_edu.get("label") or "Proxy")
            self._judge_pause_until_vi = str(jw_edu.get("unlock_at_vi") or "")
            self._judge_pause_reason = _format_judge_wait_reason_vi(jw_edu)
            self._judge_waiting_state = "cooldown_pause"
        else:
            self._judge_pause_until = 0.0
            self._judge_pause_label = ""
            self._judge_pause_until_vi = ""
            self._judge_pause_reason = ""
            self._judge_waiting_state = ""
        self._judge_stems = [stem]
        self._judge_total = 1
        self._judge_done_count = 0
        self._judge_err_count = 0
        self._judge_running_stems = set()
        self._judge_pending = deque([stem])
        self._judge_cancelled_by_user.clear()
        self._judge_completed_stems = []
        self._judge_cancelled_stems = []
        self._judge_errors = {}
        scaling_j = get_pool_scaling(self.cfg)
        full_cap_j = max(1, int(scaling_j.get("max_workers") or 1))
        req_conc_j = (
            max(1, min(int(self._batch_requested_concurrency), full_cap_j))
            if self._batch_requested_concurrency
            else full_cap_j
        )
        self._judge_requested_concurrency = req_conc_j
        from ..llm.base import _effective_semaphore_limit
        BaseClient.ensure_concurrency_limit(
            _effective_semaphore_limit(self.cfg, scaling_j, requested_workers=req_conc_j)
        )
        self._judge_executor = ThreadPoolExecutor(
            max_workers=max(1, req_conc_j),
            thread_name_prefix="tomtat_judge_batch",
        )
        return [stem]

    def _maybe_enqueue_pipeline_stem_for_judge_unlocked(self, stem: str, res: dict | None) -> bool:
        """Nếu đợt Chấm bù G-Eval đang chạy song song và 1 bài của đợt Chạy AI vừa hoàn thành nháp
        nhưng tạm bị bỏ qua G-Eval (vd TK Edu đang tạm nghỉ 10p), tự động gom bài đó vào hàng đợi chấm bù (BUG-139)."""
        if not self._judge_active or self._judge_stop_requested:
            return False
        if (
            stem in self._judge_cancelled_by_user
            or stem in self._judge_running_stems
            or stem in self._judge_pending
            or stem in self._judge_completed_stems
        ):
            return False
        st = res.get("state") if isinstance(res, dict) else None
        if not isinstance(st, dict):
            files_map = self._files_resolver(self.cfg)
            if not self._is_stem_eligible_for_judge_backfill(stem, files_map):
                return False
        elif not is_state_eligible_for_judge_backfill(st):
            return False
        self._judge_errors.pop(stem, None)
        self._judge_err_count = len(self._judge_errors)
        self._judge_pending.append(stem)
        if stem not in self._judge_stems:
            self._judge_stems.append(stem)
        self._judge_total = len(self._judge_stems)
        return True

    def _start_judge_batch(
        self,
        unique_stems: list[str],
        concurrency: int | None,
        use_mock: bool,
    ) -> dict:
        """Khởi động hoặc nạp thêm vào làn Chấm bù G-Eval độc lập (BUG-128, BUG-138, BUG-139).

        Có thể chạy song song ngay với đợt `▶ Chạy AI` (`_pipeline_active=True`) khi có TK `judge_only`
        tách làn, hoặc tự động xếp chờ chạy nối tiếp ngay sau khi đợt `▶ Chạy AI` xong trên pool dùng chung.
        """
        with self._slot_cv:
            if self._judge_active:
                if self._judge_stop_requested:
                    return {"ok": False, "message": "Đợt chấm bù G-Eval đang dừng, vui lòng đợi hoàn tất."}
                self.cfg.reload()
                files_map = self._files_resolver(self.cfg)
                if not unique_stems:
                    unique_stems = sorted(files_map.keys(), reverse=True)
                added_now: list[str] = []
                for s in unique_stems:
                    blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                    if blocked:
                        continue
                    if not self._is_stem_eligible_for_judge_backfill(s, files_map):
                        continue
                    if (
                        s in self._judge_running_stems
                        or s in self._judge_pending
                        or s in self.running_stems
                        or s in self._batch_pending
                        or s in self._pending_retry_stems
                        or s in self.rerun_stems
                        or self._is_stem_queued_unlocked(s)
                    ):
                        continue
                    if s in self._judge_completed_stems:
                        self._judge_completed_stems = [x for x in self._judge_completed_stems if x != s]
                        self._judge_done_count = len(self._judge_completed_stems)
                    self._judge_cancelled_by_user.discard(s)
                    if s in self._judge_cancelled_stems:
                        self._judge_cancelled_stems = [x for x in self._judge_cancelled_stems if x != s]
                    if s in self._judge_errors:
                        self._judge_errors.pop(s, None)
                        self._judge_err_count = len(self._judge_errors)
                    self._judge_pending.append(s)
                    if s not in self._judge_stems:
                        self._judge_stems.append(s)
                    added_now.append(s)
                self._judge_total = len(self._judge_stems)
                self._slot_cv.notify_all()
                if added_now:
                    return {
                        "ok": True,
                        "mode": "judge",
                        "merged_into_active_batch": True,
                        "enqueued": added_now,
                        "message": f"🎯 Đã nạp thêm {len(added_now)} bài vào đợt chấm bù G-Eval đang chạy.",
                    }
                return {
                    "ok": False,
                    "already_in_batch": True,
                    "message": "Các bài cần chấm bù G-Eval đều đang chấm hoặc đã có trong hàng đợi hiện tại.",
                }

            self.cfg.reload()
            files_map = self._files_resolver(self.cfg)
            if not unique_stems:
                unique_stems = sorted(files_map.keys(), reverse=True)
            runnable_stems: list[str] = []
            for s in unique_stems:
                blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                if blocked:
                    continue
                if not self._is_stem_eligible_for_judge_backfill(s, files_map):
                    continue
                if (
                    s in self.running_stems
                    or s in self._batch_pending
                    or s in self._pending_retry_stems
                    or s in self.rerun_stems
                    or self._is_stem_queued_unlocked(s)
                ):
                    continue
                runnable_stems.append(s)

            if not runnable_stems:
                return {
                    "ok": False,
                    "message": "Không có bài 'Đã có nháp' nào (đạt kiểm tra cơ học) cần chấm bù G-Eval.",
                }

            provider_now = _cfg_mod.get_llm_provider(self.cfg)
            proxy_wait_at_start: dict | None = None
            proxy_lock_sum: dict | None = None
            judge_wait_at_start: dict | None = None
            judge_eligible_ep_n: int | None = None
            is_disjoint_lane = False
            start_all_accounts = False
            waiting_for_pro_after_pipeline = False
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
                else:
                    from .client_service import get_live_client_if_any as _get_live_cli

                    pro_backfill_on = self._is_pro_judge_backfill_enabled()
                    has_non_judge_now = self._has_active_non_judge_work_unlocked()
                    live_cli_pre = self._active_batch_client or _get_live_cli(self.cfg)
                    is_disjoint_pool = False
                    lane_pre: dict | None = None
                    if live_cli_pre is not None and hasattr(live_cli_pre, "get_judge_lane_capacity"):
                        try:
                            lane_pre = live_cli_pre.get_judge_lane_capacity()
                            if isinstance(lane_pre, dict):
                                is_disjoint_pool = bool(lane_pre.get("disjoint"))
                        except Exception:
                            lane_pre = None
                            is_disjoint_pool = False
                    elif live_cli_pre is None:
                        oc_pre = _cfg_mod.get_openai_compat_config(self.cfg)
                        urls_pre = set(oc_pre.get("base_urls") or ())
                        pols_pre = oc_pre.get("endpoint_policies") or {}
                        ex_owners_pre = [
                            u
                            for u, p in pols_pre.items()
                            if u in urls_pre
                            and isinstance(p, dict)
                            and bool(p.get("exclusive_for_allowed_steps"))
                            and set(p.get("allowed_steps") or ()) == {"judge"}
                        ]
                        is_disjoint_pool = bool(ex_owners_pre)
                        if is_disjoint_pool:
                            unlocked_set_pre = set(proxy_lock_sum.get("unlocked_urls") or ())
                            open_ex_pre = [u for u in ex_owners_pre if u in unlocked_set_pre]
                            ex_owners_set_pre = set(ex_owners_pre)
                            open_nj_pre = [
                                u for u in unlocked_set_pre if u in urls_pre and u not in ex_owners_set_pre
                            ]
                            demand_pre = self._count_non_judge_demand_unlocked()
                            surplus_pre_no_cli = (
                                max(0, len(open_nj_pre) - demand_pre)
                                if (pro_backfill_on and not self._batch_use_mock)
                                else 0
                            )
                            if pro_backfill_on:
                                if not has_non_judge_now:
                                    start_all_accounts = True
                                elif open_ex_pre or surplus_pre_no_cli > 0:
                                    is_disjoint_lane = True
                                    start_all_accounts = bool(surplus_pre_no_cli > 0)
                                    judge_eligible_ep_n = len(open_ex_pre) + surplus_pre_no_cli
                                else:
                                    waiting_for_pro_after_pipeline = True
                            else:
                                if open_ex_pre:
                                    is_disjoint_lane = True
                                    judge_eligible_ep_n = len(open_ex_pre)
                                else:
                                    locks_by_u = proxy_lock_sum.get("locks_by_url") or {}
                                    now_pre = time.time()
                                    sched_ex: list[dict] = []
                                    for u_ex in ex_owners_pre:
                                        m_ex = locks_by_u.get(u_ex)
                                        if isinstance(m_ex, dict) and m_ex.get("unlock_at_epoch"):
                                            ue_ex = float(m_ex["unlock_at_epoch"])
                                            if ue_ex > now_pre:
                                                sched_ex.append(
                                                    {
                                                        "kind": "manual_locked",
                                                        "recoverable": True,
                                                        "unlock_at_epoch": ue_ex,
                                                        "unlock_at_vi": format_unlock_at_vi(ue_ex, now=now_pre),
                                                        "remaining_s": max(0.0, ue_ex - now_pre),
                                                        "label": str(
                                                            (pols_pre.get(u_ex) or {}).get("label") or u_ex
                                                        ),
                                                        "reason": "Tài khoản chuyên chấm G-Eval đang khóa tạm hẹn giờ.",
                                                    }
                                                )
                                    if sched_ex:
                                        sched_ex.sort(key=lambda x: x["unlock_at_epoch"])
                                        judge_wait_at_start = sched_ex[0]
                                        is_disjoint_lane = True
                                        judge_eligible_ep_n = len(ex_owners_pre)
                                    else:
                                        return {
                                            "ok": False,
                                            "all_proxy_locked": True,
                                            "message": (
                                                "Không thể chấm bù G-Eval: tài khoản Chuyên Chấm G-Eval đang bị khóa tạm "
                                                "(chưa hẹn giờ mở). Hãy mở khóa tài khoản chuyên chấm hoặc bật tùy chọn "
                                                "'Cho TK Pro chấm bù G-Eval'."
                                            ),
                                        }

                    if live_cli_pre is not None:
                        surplus_pre = (
                            self._get_idle_pro_surplus_unlocked(client=live_cli_pre)
                            if (is_disjoint_pool and pro_backfill_on)
                            else 0
                        )
                        allow_all_pre = bool(
                            is_disjoint_pool and pro_backfill_on and (not has_non_judge_now or surplus_pre > 0)
                        )
                        start_all_accounts = allow_all_pre
                        if hasattr(live_cli_pre, "get_step_wait_info"):
                            if is_disjoint_pool and not pro_backfill_on:
                                try:
                                    jw_edu = live_cli_pre.get_step_wait_info("judge", allow_all_accounts=False)
                                except TypeError:
                                    jw_edu = live_cli_pre.get_step_wait_info("judge")
                                if jw_edu is not None and not jw_edu.get("recoverable"):
                                    return {
                                        "ok": False,
                                        "all_proxy_locked": jw_edu.get("kind") == "manual_locked",
                                        "message": (
                                            f"Không thể chấm bù G-Eval: {jw_edu.get('reason') or 'tài khoản chuyên chấm không khả dụng.'} "
                                            "(Hoặc bật tùy chọn 'Cho TK Pro chấm bù G-Eval' để dùng các tài khoản Pro chấm thay.)"
                                        ),
                                    }
                                is_disjoint_lane = True
                                judge_wait_at_start = jw_edu
                            else:
                                try:
                                    jw_all = live_cli_pre.get_step_wait_info(
                                        "judge",
                                        allow_all_accounts=True if is_disjoint_pool else None,
                                    )
                                except TypeError:
                                    jw_all = live_cli_pre.get_step_wait_info("judge")
                                if jw_all is not None and not jw_all.get("recoverable"):
                                    return {
                                        "ok": False,
                                        "all_proxy_locked": jw_all.get("kind") == "manual_locked",
                                        "message": f"Không thể chấm bù G-Eval: {jw_all.get('reason') or 'không có tài khoản khả dụng.'}",
                                    }
                                if allow_all_pre:
                                    judge_wait_at_start = jw_all
                                    if has_non_judge_now:
                                        is_disjoint_lane = True
                                elif is_disjoint_pool:
                                    try:
                                        jw_edu = live_cli_pre.get_step_wait_info("judge", allow_all_accounts=False)
                                    except TypeError:
                                        jw_edu = live_cli_pre.get_step_wait_info("judge")
                                    if jw_edu is None:
                                        is_disjoint_lane = True
                                    else:
                                        # TK chuyên chấm đang khóa/tạm nghỉ trong lúc bài chính chiếm trọn cụm Pro,
                                        # nhưng các TK Pro vẫn khả dụng -> xếp chờ để tự mở khi có TK Pro rảnh/xong bài.
                                        is_disjoint_lane = False
                                        waiting_for_pro_after_pipeline = True
                                else:
                                    judge_wait_at_start = jw_all
                        elif is_disjoint_pool and (not pro_backfill_on or has_non_judge_now):
                            is_disjoint_lane = True

                        if has_non_judge_now and surplus_pre > 0 and isinstance(lane_pre, dict):
                            j_ep_edu_pre = max(0, int(lane_pre.get("judge_endpoints") or 0))
                            if j_ep_edu_pre > 0 and hasattr(live_cli_pre, "get_step_wait_info"):
                                try:
                                    if live_cli_pre.get_step_wait_info("judge", allow_all_accounts=False) is not None:
                                        j_ep_edu_pre = 0
                                except Exception:
                                    pass
                            judge_eligible_ep_n = j_ep_edu_pre + surplus_pre
                        elif hasattr(live_cli_pre, "get_eligible_endpoint_count"):
                            try:
                                eff_all_cnt = bool(pro_backfill_on and (allow_all_pre or waiting_for_pro_after_pipeline))
                                judge_eligible_ep_n = int(
                                    live_cli_pre.get_eligible_endpoint_count(
                                        "judge",
                                        allow_all_accounts=eff_all_cnt if is_disjoint_pool else None,
                                    )
                                )
                            except TypeError:
                                try:
                                    judge_eligible_ep_n = int(live_cli_pre.get_eligible_endpoint_count("judge"))
                                except Exception:
                                    judge_eligible_ep_n = None
                            except Exception:
                                judge_eligible_ep_n = None

            self._judge_active = True
            self._judge_run_seq += 1
            self._judge_stop_requested = False
            self._judge_use_mock = bool(use_mock)
            self._judge_all_accounts_active = bool(start_all_accounts)
            self._judge_auto_triggered = False
            self._judge_follow_pipeline = False
            self._judge_stopped_reason = ""
            if judge_wait_at_start is not None:
                self._judge_pause_until = float(judge_wait_at_start.get("unlock_at_epoch") or 0.0)
                self._judge_pause_label = str(judge_wait_at_start.get("label") or "Proxy")
                self._judge_pause_until_vi = str(judge_wait_at_start.get("unlock_at_vi") or "")
                self._judge_pause_reason = _format_judge_wait_reason_vi(judge_wait_at_start)
                self._judge_waiting_state = "cooldown_pause"
            elif proxy_wait_at_start is not None:
                self._judge_pause_until = float(proxy_wait_at_start.get("unlock_at_epoch") or 0.0)
                self._judge_pause_label = str(proxy_wait_at_start.get("short_label") or "")
                self._judge_pause_until_vi = str(proxy_wait_at_start.get("unlock_at_vi") or "")
                total_ep = int((proxy_lock_sum or {}).get("total_endpoints") or 0)
                self._judge_pause_reason = (
                    f"Tất cả {total_ep} tài khoản Proxy đang khóa tạm — "
                    f"chờ {self._judge_pause_label} tự mở lúc {self._judge_pause_until_vi}."
                )
                self._judge_waiting_state = "cooldown_pause"
            else:
                self._judge_pause_until = 0.0
                self._judge_pause_label = ""
                self._judge_pause_until_vi = ""
                self._judge_pause_reason = ""
                self._judge_waiting_state = (
                    "waiting_pipeline_done"
                    if (waiting_for_pro_after_pipeline or (self._pipeline_active and not is_disjoint_lane))
                    else ""
                )
            self._judge_stems = list(runnable_stems)
            self._judge_total = len(runnable_stems)
            self._judge_done_count = 0
            self._judge_err_count = 0
            self._judge_running_stems = set()
            self._judge_pending = deque(runnable_stems)
            self._judge_cancelled_by_user.clear()
            self._judge_completed_stems = []
            self._judge_cancelled_stems = []
            self._judge_errors = {}
            scaling = get_pool_scaling(self.cfg)
            if provider_now == "openai_compat" and not use_mock:
                full_cap = max(1, int(scaling.get("max_workers") or 1))
                if concurrency is None or concurrency <= 0:
                    requested_conc = full_cap
                else:
                    requested_conc = max(1, min(int(concurrency), full_cap))
                active_ep_n = int(scaling.get("active_endpoint_count", scaling.get("endpoint_count", 1)))
                judge_conc_cap = requested_conc
                judge_active_n = active_ep_n
                if judge_eligible_ep_n is not None and judge_eligible_ep_n > 0:
                    judge_conc_cap = max(1, min(judge_conc_cap, judge_eligible_ep_n))
                    judge_active_n = min(judge_active_n, judge_eligible_ep_n)
                eff_concurrency = max(0, min(judge_conc_cap, judge_active_n, len(runnable_stems)))
            else:
                requested_conc = clamp_workers(concurrency, self.cfg)
                eff_concurrency = max(1, min(requested_conc, len(runnable_stems)))
            self._judge_requested_concurrency = requested_conc
            if not self._pipeline_active:
                self._rerun_requested_concurrency = None
            from ..llm.base import _effective_semaphore_limit
            BaseClient.ensure_concurrency_limit(
                _effective_semaphore_limit(self.cfg, scaling, requested_workers=requested_conc)
            )
            self._judge_executor = ThreadPoolExecutor(
                max_workers=max(1, requested_conc),
                thread_name_prefix="tomtat_judge_batch",
            )
            pipeline_running_now = self._pipeline_active
            self._slot_cv.notify_all()

        threading.Thread(
            target=self._run_judge_all,
            args=(runnable_stems, use_mock),
            daemon=True,
            name="tomtat_judge_dispatcher",
        ).start()
        if judge_wait_at_start is not None:
            rem_vi = format_remaining_vi(float(judge_wait_at_start.get("remaining_s") or 0.0))
            return {
                "ok": True,
                "mode": "judge",
                "concurrency": eff_concurrency,
                "all_accounts": bool(start_all_accounts),
                "waiting_proxy_unlock": True,
                "concurrent_with_pipeline": bool(pipeline_running_now and is_disjoint_lane),
                "queued_after_pipeline": bool(pipeline_running_now and not is_disjoint_lane),
                "message": (
                    f"🎯 Đã đưa {len(runnable_stems)} bài vào hàng đợi chấm bù G-Eval — "
                    f"đang tạm nghỉ chờ {judge_wait_at_start.get('label')} tự thăm dò lúc "
                    f"{judge_wait_at_start.get('unlock_at_vi')} (còn {rem_vi})."
                ),
            }
        if pipeline_running_now and is_disjoint_lane:
            conc_msg = (
                f"🎯 Đã bật chấm bù G-Eval song song cho {len(runnable_stems)} bài "
                "(tận dụng các TK Pro đang rảnh, ưu tiên đợt Chạy AI chính)."
                if start_all_accounts
                else (
                    f"🎯 Đã bật chấm bù G-Eval song song cho {len(runnable_stems)} bài "
                    "(tranh thủ lúc TK chuyên chấm rảnh, ưu tiên đợt Chạy AI chính)."
                )
            )
            return {
                "ok": True,
                "mode": "judge",
                "concurrency": eff_concurrency,
                "all_accounts": bool(start_all_accounts),
                "concurrent_with_pipeline": True,
                "queued_after_pipeline": False,
                "message": conc_msg,
            }
        if pipeline_running_now or waiting_for_pro_after_pipeline:
            wait_note = (
                "TK chuyên chấm đang khóa/tạm nghỉ — sẽ tự động huy động toàn bộ tài khoản mở chấm ngay khi đợt Chạy AI hiện tại hoàn tất."
                if waiting_for_pro_after_pipeline
                else "sẽ tự động chấm ngay sau khi đợt Chạy AI hiện tại hoàn tất."
            )
            return {
                "ok": True,
                "mode": "judge",
                "concurrency": eff_concurrency,
                "all_accounts": False,
                "concurrent_with_pipeline": False,
                "queued_after_pipeline": True,
                "message": f"🎯 Đã xếp chờ chấm bù G-Eval cho {len(runnable_stems)} bài — {wait_note}",
            }
        if start_all_accounts and eff_concurrency >= 2:
            return {
                "ok": True,
                "mode": "judge",
                "concurrency": eff_concurrency,
                "all_accounts": True,
                "concurrent_with_pipeline": False,
                "queued_after_pipeline": False,
                "message": (
                    f"🎯 Đã bắt đầu chấm bù G-Eval hàng loạt cho {len(runnable_stems)} bài "
                    f"trên toàn bộ {eff_concurrency} tài khoản mở."
                ),
            }
        return {
            "ok": True,
            "mode": "judge",
            "concurrency": eff_concurrency,
            "all_accounts": bool(start_all_accounts),
            "concurrent_with_pipeline": False,
            "queued_after_pipeline": False,
            "message": f"🎯 Đã bắt đầu chấm bù G-Eval hàng loạt cho {len(runnable_stems)} bài Đã có nháp.",
        }

    def start(
        self,
        stems: list[str],
        concurrency: int | None = None,
        use_mock: bool = False,
        priority_stems: list[str] | None = None,
        mode: str = "pipeline",
    ) -> dict:
        norm_mode = "judge" if str(mode or "").strip().lower() == "judge" else "pipeline"
        unique_stems: list[str] = []
        seen_req: set[str] = set()
        for raw_s in stems or ():
            s_val = str(raw_s or "").strip()
            if s_val and s_val not in seen_req:
                seen_req.add(s_val)
                unique_stems.append(s_val)
        if norm_mode == "judge":
            return self._start_judge_batch(unique_stems, concurrency, use_mock)

        priority_set = {
            str(x or "").strip() for x in (priority_stems or ()) if str(x or "").strip()
        }
        with self._slot_cv:
            if self._pipeline_active:
                if self.stop_requested:
                    return {"ok": False, "message": "Tiến trình batch đang dừng, vui lòng đợi hoàn tất."}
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
                    if s in self.skipped_suspicious_stems:
                        self.skipped_suspicious_stems = [x for x in self.skipped_suspicious_stems if x != s]
                    if (
                        s in self.running_stems
                        or s in self._judge_running_stems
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

            if not unique_stems:
                return {"ok": False, "message": "Danh sách file rỗng."}
            self.cfg.reload()
            files_map = self._files_resolver(self.cfg)
            runnable_stems: list[str] = []
            prio_runnable: list[str] = []
            normal_runnable: list[str] = []
            skipped_susp: list[str] = []
            for s in unique_stems:
                blocked, _ = self._is_stem_suspicious_blocked(s, files_map)
                if blocked:
                    skipped_susp.append(s)
                else:
                    if (s in priority_set) or self._is_stem_stale_abstract(s, files_map):
                        prio_runnable.append(s)
                    else:
                        normal_runnable.append(s)
            runnable_stems = prio_runnable + normal_runnable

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

            provider_now = _cfg_mod.get_llm_provider(self.cfg)
            proxy_wait_at_start: dict | None = None
            proxy_lock_sum: dict | None = None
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

            self._pipeline_active = True
            self._pipeline_run_seq += 1
            self._pipeline_auto_started_judge = False
            self.stop_requested = False
            self._batch_use_mock = bool(use_mock)
            self._proxy_lock_stopped_reason = ""
            if proxy_wait_at_start is not None:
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
            judge_running_now = self._judge_active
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
        judge_note = " (chạy song song cùng đợt chấm bù G-Eval)" if judge_running_now else ""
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
                    f"({active_ep_n} TK Proxy mở{lock_note}){stale_note}{judge_note}{skip_note}."
                ),
            }
        return {
            "ok": True,
            "priority_stems": prio_runnable,
            "skipped_suspicious": skipped_susp,
            "message": (
                f"Đã khởi động xử lý {len(runnable_stems)} file trên {eff_concurrency} luồng "
                f"(pool {scaling['key_count']} keys){stale_note}{judge_note}{skip_note}."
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
    ) -> list[str] | None:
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
        if self._judge_active and not self._judge_stop_requested:
            self._maybe_enqueue_pipeline_stem_for_judge_unlocked(stem, res)
        elif (
            isinstance(res, dict)
            and not self._batch_use_mock
            and (res.get("judge_deferred") or is_state_eligible_for_judge_backfill(st))
        ):
            return self._start_auto_parallel_judge_unlocked(stem, client)
        return []

    def _run_all(self, stems: list[str], use_mock: bool):
        files_map = self._files_resolver(self.cfg)
        client = self._client_factory(self.cfg, force_mock=use_mock)
        with self._slot_cv:
            self._active_batch_client = client
        if hasattr(client, "reset_endpoint_health"):
            client.reset_endpoint_health()
        retry_until_draft = self._is_retry_until_draft_enabled(client)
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

        def _process_one(
            stem: str,
            cancel_ev: threading.Event,
            is_probe: bool = False,
            defer_judge: bool = False,
        ):
            res: dict | None = None
            exc_caught: Exception | None = None
            auto_spawn_judge_stems: list[str] = []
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
                with bind_cancel_event(cancel_ev), bind_defer_judge_context(defer_judge):
                    res = process_file(
                        docx_path,
                        self.cfg,
                        client,
                        force=True,
                        only_step=None,
                        ignore_mismatch=False,
                        skip_suspicious=True,
                    )
            except Exception as e:
                exc_caught = e
            finally:
                with self._slot_cv:
                    if not (cancel_ev.is_set() or self.stop_requested):
                        auto_spawn_judge_stems = (
                            self._handle_process_one_result_unlocked(
                                stem,
                                res,
                                exc_caught,
                                client,
                                max_auto_retries,
                                retry_until_draft=retry_until_draft,
                            )
                            or []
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
                if auto_spawn_judge_stems:
                    threading.Thread(
                        target=self._run_judge_all,
                        args=(auto_spawn_judge_stems, False),
                        daemon=True,
                        name="tomtat_judge_dispatcher",
                    ).start()

        # Điều phối từng file qua pool dùng chung: luôn nhường lượt cho các file đang chờ từ 5 nút AI
        # và tuyệt đối không vượt tổng số luồng cho phép (running_stems + judge_running_stems + rerun_stems <= allowed_workers).
        in_flight: set[Future] = set()
        last_tail_judge_scan_key: tuple | None = None
        while True:
            tail_spawn_stems: list[str] = []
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
                    lane_caps = self._get_judge_batch_lane_caps_unlocked(allowed, client=client, now=now_dispatch)
                    pipe_non_judge_cap: int | None = None
                    if lane_caps is not None and lane_caps["non_judge_endpoints"] >= 1:
                        pipe_non_judge_cap = lane_caps["non_judge_cap"]
                    elif not use_mock:
                        is_disj_p, disj_info_p = self._is_disjoint_judge_only_pool_unlocked(
                            client=client, now=now_dispatch
                        )
                        if is_disj_p and isinstance(disj_info_p, dict):
                            nj_p = int(disj_info_p.get("non_judge_endpoints") or 0)
                            j_p = int(disj_info_p.get("judge_endpoints") or 0)
                            if nj_p >= 1 and j_p >= 1:
                                pipe_non_judge_cap = min(allowed, nj_p)
                    defer_judge_now = self._should_defer_pipeline_judge_unlocked(
                        client, use_mock=use_mock, now=now_dispatch
                    )
                    exec_cap = self.executor._max_workers if self.executor else allowed
                    while (
                        not self.stop_requested
                        and self._batch_pending
                        and self._active_slots_unlocked() < allowed
                        and len(self.running_stems) < exec_cap
                    ):
                        if pipe_non_judge_cap is not None:
                            # BUG-139 / BUG-142: Trên cụm có TK `judge_only` tách rời (vd 4 Pro + 1 Edu),
                            # đợt Chạy AI chính dùng tối đa `pipe_non_judge_cap` luồng Pro (để dành sẵn slot
                            # cho làn Chấm G-Eval song song trên TK Edu, không thả luồng thứ 5 ngồi chờ vô ích)
                            # và chỉ nhường lượt cho rerun ở làn `non_judge`/`inspect` (không bị kẹt bởi rerun `judge`).
                            active_nj_reruns = sum(
                                1
                                for stp in self.rerun_stems.values()
                                if str(stp or "").strip().lower() not in ("judge", "inspect")
                            )
                            if len(self.running_stems) + active_nj_reruns >= pipe_non_judge_cap:
                                break
                            if (
                                self._has_ready_queued_rerun_unlocked(now_dispatch, lane_key="non_judge")
                                or self._has_ready_queued_rerun_unlocked(now_dispatch, lane_key="inspect")
                            ):
                                break
                        else:
                            if self._has_ready_queued_rerun_unlocked(now_dispatch):
                                break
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
                                and cand not in self._judge_running_stems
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
                        fut = self.executor.submit(
                            _process_one,
                            chosen,
                            cancel_ev,
                            dispatch_as_probe,
                            defer_judge_now,
                        )
                        in_flight.add(fut)
                    if (
                        not self.stop_requested
                        and not use_mock
                        and not self._batch_pending
                        and not self._pending_retry_stems
                        and not self._judge_active
                        and in_flight
                    ):
                        tail_key = (
                            len(self.running_stems),
                            self._proxy_lock_change_seq,
                            len(self.rerun_stems),
                            len(self._queued_reruns),
                        )
                        if tail_key != last_tail_judge_scan_key:
                            last_tail_judge_scan_key = tail_key
                            tail_spawn_stems = self._start_auto_tail_pro_judge_unlocked(client)
                if not tail_spawn_stems:
                    self._slot_cv.wait(timeout=0.05)

            if tail_spawn_stems:
                threading.Thread(
                    target=self._run_judge_all,
                    args=(tail_spawn_stems, False),
                    daemon=True,
                    name="tomtat_judge_dispatcher",
                ).start()

        for f in list(in_flight):
            try:
                f.result()
            except Exception:
                pass

        auto_judge_spawn_stems: list[str] = []
        with self._slot_cv:
            ended_naturally = (
                not self.stop_requested
                and not self._proxy_lock_stopped_reason
                and self._judge_suppressed_for_pipeline_seq != self._pipeline_run_seq
            )
            is_judge_only_proxy = (
                not use_mock
                and getattr(client, "provider", "") == "openai_compat"
                and hasattr(client, "has_exclusive_judge_owner")
                and bool(client.has_exclusive_judge_owner())
            )
            judge_enabled_now = bool((self.cfg.get("judge") or {}).get("enabled", False))
            pro_backfill_end = self._is_pro_judge_backfill_enabled()
            auto_started_judge = False
            auto_judge_handoff = False
            auto_judge_count = 0

            # BUG-140 / BUG-141: Khi người dùng chủ động bật tùy chọn `allow_pro_judge_backfill=true`,
            # có ít nhất 1 TK chuyên chấm G-Eval (`judge_only`) và `judge.enabled=true`:
            # ngay khi đợt Chạy AI chính chạy xong hết lượt tự nhiên mà vẫn còn bài Đã có nháp thiếu G-Eval,
            # tự động khởi chạy (hoặc mở rộng ngay) làn Chấm bù G-Eval trên toàn bộ tài khoản mở (Pro/Ultra + Edu).
            if ended_naturally and is_judge_only_proxy and judge_enabled_now and pro_backfill_end:
                files_map_end = self._files_resolver(self.cfg)
                all_candidates_end = sorted(files_map_end.keys(), reverse=True)
                eligible_end: list[str] = []
                for s_cand in all_candidates_end:
                    blocked_c, _ = self._is_stem_suspicious_blocked(s_cand, files_map_end)
                    if blocked_c:
                        continue
                    if not self._is_stem_eligible_for_judge_backfill(s_cand, files_map_end):
                        continue
                    if s_cand in self.rerun_stems or self._is_stem_queued_unlocked(s_cand):
                        continue
                    eligible_end.append(s_cand)

                if self._judge_active and not self._judge_stop_requested:
                    for s_cand in eligible_end:
                        if (
                            s_cand in self._judge_cancelled_by_user
                            or s_cand in self._judge_running_stems
                            or s_cand in self._judge_pending
                            or s_cand in self._judge_completed_stems
                        ):
                            continue
                        self._judge_errors.pop(s_cand, None)
                        self._judge_err_count = len(self._judge_errors)
                        self._judge_pending.append(s_cand)
                        if s_cand not in self._judge_stems:
                            self._judge_stems.append(s_cand)
                    self._judge_total = len(self._judge_stems)
                    if self._pipeline_auto_started_judge:
                        auto_started_judge = True
                        auto_judge_handoff = True
                        auto_judge_count = len(self._judge_stems)
                    else:
                        auto_judge_count = len(self._judge_pending) + len(self._judge_running_stems)
                        if auto_judge_count > 0:
                            auto_judge_handoff = True
                elif not self._judge_active and eligible_end:
                    jw_auto: dict | None = None
                    if hasattr(client, "get_step_wait_info"):
                        try:
                            jw_auto = client.get_step_wait_info("judge", allow_all_accounts=True)
                        except TypeError:
                            jw_auto = client.get_step_wait_info("judge")
                    if jw_auto is None or jw_auto.get("recoverable"):
                        # Khởi tạo làn chấm bù nguyên tử TRƯỚC khi tắt _pipeline_active để không đứt SSE
                        self._judge_active = True
                        self._judge_run_seq += 1
                        self._judge_stop_requested = False
                        self._judge_use_mock = False
                        self._judge_auto_triggered = True
                        self._judge_all_accounts_active = not self._has_active_non_judge_work_unlocked(
                            include_pipeline=False
                        )
                        self._judge_stopped_reason = ""
                        if jw_auto is not None and jw_auto.get("recoverable"):
                            self._judge_pause_until = float(jw_auto.get("unlock_at_epoch") or 0.0)
                            self._judge_pause_label = str(jw_auto.get("label") or "Proxy")
                            self._judge_pause_until_vi = str(jw_auto.get("unlock_at_vi") or "")
                            self._judge_pause_reason = _format_judge_wait_reason_vi(jw_auto)
                            self._judge_waiting_state = "cooldown_pause"
                        else:
                            self._judge_pause_until = 0.0
                            self._judge_pause_label = ""
                            self._judge_pause_until_vi = ""
                            self._judge_pause_reason = ""
                            self._judge_waiting_state = ""
                        self._judge_stems = list(eligible_end)
                        self._judge_total = len(eligible_end)
                        self._judge_done_count = 0
                        self._judge_err_count = 0
                        self._judge_running_stems = set()
                        self._judge_pending = deque(eligible_end)
                        self._judge_cancelled_by_user.clear()
                        self._judge_completed_stems = []
                        self._judge_cancelled_stems = []
                        self._judge_errors = {}
                        scaling_end = get_pool_scaling(self.cfg)
                        full_cap_end = max(1, int(scaling_end.get("max_workers") or 1))
                        req_conc_end = (
                            max(1, min(int(self._batch_requested_concurrency), full_cap_end))
                            if self._batch_requested_concurrency
                            else full_cap_end
                        )
                        self._judge_requested_concurrency = req_conc_end
                        from ..llm.base import _effective_semaphore_limit
                        BaseClient.ensure_concurrency_limit(
                            _effective_semaphore_limit(self.cfg, scaling_end, requested_workers=req_conc_end)
                        )
                        self._judge_executor = ThreadPoolExecutor(
                            max_workers=max(1, req_conc_end),
                            thread_name_prefix="tomtat_judge_batch",
                        )
                        auto_started_judge = True
                        auto_judge_handoff = True
                        auto_judge_count = len(eligible_end)
                        auto_judge_spawn_stems = list(eligible_end)

            self._pipeline_last_finished_summary = {
                "run_seq": self._pipeline_run_seq,
                "total": self.total,
                "done_count": self.done_count,
                "err_count": self.err_count,
                "stopped": bool(self.stop_requested),
                "skipped_suspicious": list(self.skipped_suspicious_stems),
                "proxy_lock_stopped_reason": self._proxy_lock_stopped_reason,
                "auto_started_judge": auto_started_judge,
                "auto_judge_handoff": auto_judge_handoff,
                "auto_judge_count": auto_judge_count,
                "completed_at": time.time(),
            }
            self._last_finished_mode = "pipeline"
            self._judge_follow_pipeline = False
            self._pipeline_auto_started_judge = False
            self._pipeline_active = False
            self._batch_use_mock = False
            self._active_batch_client = None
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

        if auto_judge_spawn_stems:
            threading.Thread(
                target=self._run_judge_all,
                args=(auto_judge_spawn_stems, False),
                daemon=True,
                name="tomtat_judge_dispatcher",
            ).start()

    def _run_judge_all(self, stems: list[str], use_mock: bool):
        """Vòng điều phối làn Chấm bù G-Eval độc lập (BUG-128, BUG-138, BUG-139).

        - Trên cụm có TK `judge_only` tách rời: chạy song song cùng đợt `▶ Chạy AI` trên TK chuyên chấm,
          nhường ưu tiên tuyệt đối khi bài chính/rerun đang chấm hoặc chờ TK chuyên chấm.
        - Trên pool dùng chung (không có `judge_only`): tự chờ đợt `▶ Chạy AI` xong rồi chạy nối tiếp ngay.
        - Tự bỏ qua bài không còn cần chấm (đã duyệt / đã có điểm mới) và tự nhận thêm bài bị bỏ qua G-Eval
          từ đợt `▶ Chạy AI` đang chạy song song.
        """
        files_map = self._files_resolver(self.cfg)
        client = self._client_factory(self.cfg, force_mock=use_mock)
        with self._slot_cv:
            self._judge_client = client
        if hasattr(client, "reset_endpoint_health"):
            try:
                client.reset_endpoint_health(only_kinds={"connection", "session_expired", "auth"})
            except TypeError:
                client.reset_endpoint_health()

        def _process_judge_one(stem: str, cancel_ev: threading.Event, allow_all_accounts: bool = False):
            res: dict | None = None
            exc_caught: Exception | None = None
            try:
                if cancel_ev.is_set() or self._judge_stop_requested:
                    with self._slot_cv:
                        if stem not in self._judge_cancelled_stems:
                            self._judge_cancelled_stems.append(stem)
                    return
                docx_path = files_map.get(stem)
                if docx_path is None:
                    cand_path = self.cfg.input_dir / f"{stem}.docx"
                    if cand_path.exists():
                        docx_path = cand_path
                    else:
                        docx_path = self._files_resolver(self.cfg).get(stem) or cand_path
                prev_judge_snap: tuple[str, list, str | None] | None = None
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
                with (
                    bind_cancel_event(cancel_ev),
                    bind_judge_backfill_context(True),
                    bind_judge_all_accounts_context(allow_all_accounts),
                ):
                    res = process_file(
                        docx_path,
                        self.cfg,
                        client,
                        force=True,
                        only_step="judge",
                        ignore_mismatch=False,
                        skip_suspicious=True,
                    )
                if (
                    isinstance(res, dict)
                    and res.get("error")
                    and not res.get("cancelled")
                    and not (cancel_ev.is_set() or self._judge_stop_requested)
                ):
                    j_err_txt = str(res.get("error") or "")
                    step_wait = None
                    if hasattr(client, "get_step_wait_info"):
                        try:
                            step_wait = client.get_step_wait_info("judge", allow_all_accounts=allow_all_accounts)
                        except TypeError:
                            step_wait = client.get_step_wait_info("judge")
                    defer_to_pro_after_pipeline = False
                    if (
                        not allow_all_accounts
                        and self._is_pro_judge_backfill_enabled()
                        and isinstance(step_wait, dict)
                        and hasattr(client, "has_exclusive_judge_owner")
                        and bool(client.has_exclusive_judge_owner())
                        and hasattr(client, "get_step_wait_info")
                    ):
                        try:
                            sw_all = client.get_step_wait_info("judge", allow_all_accounts=True)
                        except TypeError:
                            sw_all = None
                        if sw_all is None or (isinstance(sw_all, dict) and sw_all.get("recoverable")):
                            defer_to_pro_after_pipeline = True
                    # BUG-128: Trong chấm bù G-Eval hàng loạt, TUYỆT ĐỐI không biến file Đã có nháp thành STATUS_ERROR
                    if prev_judge_snap is not None:
                        try:
                            ws_fix = FileWorkspace(self.cfg.work_dir, docx_path)
                            st_fix = ws_fix.load_state()
                            st_fix["status"] = prev_judge_snap[0]
                            st_fix["error_message"] = prev_judge_snap[2]
                            st_fix["current_step"] = None
                            restored_flags = list(prev_judge_snap[1])
                            if step_wait is None and not defer_to_pro_after_pipeline:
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
                    if defer_to_pro_after_pipeline:
                        res["_judge_requeue_wait_pipeline"] = True
                    elif isinstance(step_wait, dict):
                        if step_wait.get("recoverable"):
                            res["_judge_requeue_wait"] = step_wait
                        else:
                            res["_judge_hard_stop"] = step_wait
                    else:
                        res["_judge_single_skip"] = j_err_txt
                elif (
                    isinstance(res, dict)
                    and not res.get("cancelled")
                    and not (cancel_ev.is_set() or self._judge_stop_requested)
                    and (res.get("state") or {}).get("judge") is None
                    and res.get("judge_skipped_reason")
                ):
                    # BUG-147: Trong bước chấm G-Eval có bật `rewrite_once_if_below`, bản biên soạn vòng 2
                    # đã tự sửa thành công & xóa điểm G-Eval cũ (`judge=None`), nhưng lượt chấm lại vòng 2
                    # bị lỗi (từ chối/cooldown/quá hạn). Giữ nguyên bản biên soạn mới (KHÔNG hoàn tác
                    # prev_judge_snap) và KHÔNG ghi nhận là đã chấm xong trong `_judge_completed_stems`.
                    j_skip_txt = str(res.get("judge_skipped_reason") or "")
                    step_wait = None
                    if hasattr(client, "get_step_wait_info"):
                        try:
                            step_wait = client.get_step_wait_info("judge", allow_all_accounts=allow_all_accounts)
                        except TypeError:
                            step_wait = client.get_step_wait_info("judge")
                    defer_to_pro_after_pipeline = False
                    if (
                        not allow_all_accounts
                        and self._is_pro_judge_backfill_enabled()
                        and isinstance(step_wait, dict)
                        and hasattr(client, "has_exclusive_judge_owner")
                        and bool(client.has_exclusive_judge_owner())
                        and hasattr(client, "get_step_wait_info")
                    ):
                        try:
                            sw_all = client.get_step_wait_info("judge", allow_all_accounts=True)
                        except TypeError:
                            sw_all = None
                        if sw_all is None or (isinstance(sw_all, dict) and sw_all.get("recoverable")):
                            defer_to_pro_after_pipeline = True
                    if defer_to_pro_after_pipeline:
                        res["_judge_requeue_wait_pipeline"] = True
                    elif isinstance(step_wait, dict):
                        if step_wait.get("recoverable"):
                            res["_judge_requeue_wait"] = step_wait
                        else:
                            res["_judge_hard_stop"] = step_wait
                    else:
                        res["_judge_single_skip"] = j_skip_txt
            except Exception as e:
                exc_caught = e
            finally:
                with self._slot_cv:
                    if cancel_ev.is_set() or self._judge_stop_requested or (isinstance(res, dict) and res.get("cancelled")):
                        if stem not in self._judge_cancelled_stems:
                            self._judge_cancelled_stems.append(stem)
                    elif isinstance(res, dict) and res.get("_judge_requeue_wait_pipeline"):
                        if (
                            stem not in self._judge_cancelled_by_user
                            and stem not in self._judge_pending
                            and stem not in self._judge_completed_stems
                        ):
                            self._judge_pending.appendleft(stem)
                        self._judge_pause_until = 0.0
                        self._judge_pause_label = ""
                        self._judge_pause_until_vi = ""
                        self._judge_pause_reason = ""
                        if (
                            self._has_active_non_judge_work_unlocked()
                            and self._get_idle_pro_surplus_unlocked(client=client) <= 0
                        ):
                            self._judge_waiting_state = "waiting_pipeline_done"
                    elif isinstance(res, dict) and isinstance(res.get("_judge_requeue_wait"), dict):
                        requeue_wait = res["_judge_requeue_wait"]
                        if (
                            stem not in self._judge_cancelled_by_user
                            and stem not in self._judge_pending
                            and stem not in self._judge_completed_stems
                        ):
                            self._judge_pending.appendleft(stem)
                        ue = float(requeue_wait.get("unlock_at_epoch") or 0.0)
                        if ue > time.time():
                            self._judge_pause_until = ue
                            self._judge_pause_label = str(requeue_wait.get("label") or "Proxy")
                            self._judge_pause_until_vi = str(requeue_wait.get("unlock_at_vi") or "")
                            self._judge_pause_reason = _format_judge_wait_reason_vi(requeue_wait)
                            self._judge_waiting_state = "cooldown_pause"
                    elif isinstance(res, dict) and isinstance(res.get("_judge_hard_stop"), dict):
                        hard_stop = res["_judge_hard_stop"]
                        self._judge_pause_until = 0.0
                        self._judge_pause_label = ""
                        self._judge_pause_until_vi = ""
                        self._judge_pause_reason = ""
                        self._judge_stopped_reason = (
                            f"Đã dừng chấm bù G-Eval: {hard_stop.get('reason') or 'tài khoản chuyên chấm không khả dụng.'}"
                        )
                        self._judge_follow_pipeline = False
                        self._judge_pending.clear()
                    elif isinstance(res, dict) and res.get("_judge_single_skip"):
                        self._judge_errors[stem] = str(res["_judge_single_skip"])
                        self._judge_err_count = len(self._judge_errors)
                    elif exc_caught is not None:
                        self._judge_errors[stem] = str(exc_caught)
                        self._judge_err_count = len(self._judge_errors)
                    elif isinstance(res, dict) and res.get("error"):
                        self._judge_errors[stem] = str(res.get("error") or "")
                        self._judge_err_count = len(self._judge_errors)
                    else:
                        if stem in self._judge_errors:
                            self._judge_errors.pop(stem, None)
                            self._judge_err_count = len(self._judge_errors)
                        if stem not in self._judge_completed_stems:
                            self._judge_completed_stems.append(stem)
                            self._judge_done_count += 1
                    self._judge_running_stems.discard(stem)
                    self._cancel_events.pop(stem, None)
                    self._stopping_stems.discard(stem)
                    self._slot_cv.notify_all()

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
                if self._judge_stop_requested:
                    self._judge_follow_pipeline = False
                    self._judge_pending.clear()
                    self._judge_waiting_state = ""
                    if not in_flight:
                        break
                else:
                    if self._judge_cancelled_by_user and self._judge_pending:
                        self._judge_pending = deque(
                            s for s in self._judge_pending if s not in self._judge_cancelled_by_user
                        )
                    if not self._judge_pending and not in_flight:
                        if self._judge_follow_pipeline and self._pipeline_active and not self._judge_stop_requested:
                            self._judge_waiting_state = "waiting_next_draft"
                            self._slot_cv.wait(timeout=0.15)
                            continue
                        break
                    now_dispatch = time.time()
                    has_non_judge = self._has_active_non_judge_work_unlocked(now=now_dispatch)
                    is_disjoint_pool = bool(
                        not use_mock
                        and getattr(client, "provider", "") == "openai_compat"
                        and hasattr(client, "has_exclusive_judge_owner")
                        and client.has_exclusive_judge_owner()
                    )
                    pro_backfill_now = self._is_pro_judge_backfill_enabled()
                    idle_pro_surplus = self._get_idle_pro_surplus_unlocked(client=client, now=now_dispatch)
                    allow_all_now = bool(
                        is_disjoint_pool and pro_backfill_now and (not has_non_judge or idle_pro_surplus > 0)
                    )
                    self._judge_all_accounts_active = allow_all_now
                    if getattr(client, "provider", "") == "openai_compat" and not self._judge_stop_requested:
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
                                self._judge_pause_until = ue
                                self._judge_pause_label = lbl
                                self._judge_pause_until_vi = when_vi
                                self._judge_pause_reason = (
                                    f"Tất cả {lock_info.get('total_endpoints')} tài khoản Proxy đang khóa tạm — "
                                    f"chờ {lbl} tự mở lúc {when_vi}."
                                )
                                self._judge_waiting_state = "cooldown_pause"
                                rem_lock = max(0.05, ue - now_dispatch)
                                self._slot_cv.wait(timeout=min(0.5, rem_lock))
                                continue
                            self._judge_pause_until = 0.0
                            self._judge_pause_label = ""
                            self._judge_pause_until_vi = ""
                            self._judge_pause_reason = ""
                            self._judge_waiting_state = ""
                            self._judge_stopped_reason = (
                                f"Tất cả {lock_info.get('total_endpoints')} tài khoản Proxy đã bị khóa tạm "
                                "(chưa hẹn giờ mở) — đã dừng giao thêm file mới."
                            )
                            self._judge_follow_pipeline = False
                            self._judge_pending.clear()
                            if not in_flight:
                                break
                            self._slot_cv.wait(timeout=0.1)
                            continue
                        if hasattr(client, "get_step_wait_info"):
                            try:
                                step_wait = client.get_step_wait_info(
                                    "judge",
                                    allow_all_accounts=allow_all_now if is_disjoint_pool else None,
                                    now=now_dispatch,
                                )
                            except TypeError:
                                step_wait = client.get_step_wait_info("judge", now=now_dispatch)
                            if step_wait is not None:
                                # BUG-140 / BUG-141: Khi bật `allow_pro_judge_backfill` và bài chính đang chạy
                                # mà TK chuyên chấm bị khóa/cách ly/tạm nghỉ, nếu cụm TK Pro vẫn khả dụng
                                # (hoặc có hẹn giờ mở) thì xếp chờ sau bài chính thay vì dừng cứng làn chấm bù G-Eval.
                                if is_disjoint_pool and pro_backfill_now and not allow_all_now:
                                    try:
                                        step_wait_all = client.get_step_wait_info(
                                            "judge",
                                            allow_all_accounts=True,
                                            now=now_dispatch,
                                        )
                                    except TypeError:
                                        step_wait_all = None
                                    if step_wait_all is None or step_wait_all.get("recoverable"):
                                        self._judge_pause_until = 0.0
                                        self._judge_pause_label = ""
                                        self._judge_pause_until_vi = ""
                                        self._judge_pause_reason = ""
                                        self._judge_waiting_state = "waiting_pipeline_done"
                                        self._slot_cv.wait(timeout=0.15)
                                        continue
                                    step_wait = step_wait_all
                                if step_wait.get("recoverable"):
                                    ue = float(step_wait.get("unlock_at_epoch") or 0.0)
                                    lbl = str(step_wait.get("label") or "Proxy")
                                    when_vi = str(step_wait.get("unlock_at_vi") or format_unlock_at_vi(ue, now=now_dispatch))
                                    self._judge_pause_until = ue
                                    self._judge_pause_label = lbl
                                    self._judge_pause_until_vi = when_vi
                                    self._judge_pause_reason = _format_judge_wait_reason_vi(step_wait)
                                    self._judge_waiting_state = "cooldown_pause"
                                    rem_w = max(0.05, ue - now_dispatch)
                                    self._slot_cv.wait(timeout=min(0.5, rem_w))
                                    continue
                                self._judge_pause_until = 0.0
                                self._judge_pause_label = ""
                                self._judge_pause_until_vi = ""
                                self._judge_pause_reason = ""
                                self._judge_waiting_state = ""
                                self._judge_stopped_reason = (
                                    f"Đã dừng chấm bù G-Eval: {step_wait.get('reason') or 'không có tài khoản khả dụng.'}"
                                )
                                self._judge_follow_pipeline = False
                                self._judge_pending.clear()
                                if not in_flight:
                                    break
                                self._slot_cv.wait(timeout=0.1)
                                continue
                        if self._judge_pause_until > 0.0:
                            self._judge_pause_until = 0.0
                            self._judge_pause_label = ""
                            self._judge_pause_until_vi = ""
                            self._judge_pause_reason = ""

                    allowed = self._allowed_workers_unlocked()
                    lane_caps = self._get_judge_batch_lane_caps_unlocked(allowed, client=client, now=now_dispatch)
                    # BUG-139 / BUG-140: Khi không có làn tách riêng đang hoạt động mà vẫn có bài chính,
                    # xếp chờ nối tiếp — tự động huy động toàn bộ TK mở chấm bù ngay khi bài chính xong.
                    if lane_caps is None and (self._pipeline_active or (is_disjoint_pool and has_non_judge)):
                        self._judge_waiting_state = "waiting_pipeline_done"
                        self._slot_cv.wait(timeout=0.15)
                        continue

                    if lane_caps is not None:
                        eff_j_eps = int(
                            lane_caps.get("effective_judge_endpoints", lane_caps["judge_endpoints"]) or 0
                        )
                        judge_slot_limit = lane_caps["judge_cap"] if eff_j_eps >= 1 else allowed
                        if judge_slot_limit <= 0 and (self._pipeline_active or has_non_judge):
                            if not self._judge_running_stems:
                                self._judge_waiting_state = "waiting_pipeline_done"
                            self._slot_cv.wait(timeout=0.15)
                            continue
                    else:
                        judge_slot_limit = allowed
                        if hasattr(client, "get_eligible_endpoint_count"):
                            try:
                                j_ep_n = int(
                                    client.get_eligible_endpoint_count(
                                        "judge",
                                        allow_all_accounts=allow_all_now if is_disjoint_pool else None,
                                    )
                                    or 0
                                )
                            except TypeError:
                                j_ep_n = int(client.get_eligible_endpoint_count("judge") or 0)
                            if j_ep_n >= 1:
                                judge_slot_limit = min(judge_slot_limit, j_ep_n)

                    # BUG-139 / BUG-143: Khi chỉ chạy song song trên TK judge_only (chưa mượn TK Pro rảnh),
                    # ưu tiên tuyệt đối cho bài chính/rerun trên TK chuyên chấm. Khi đã mở rộng sang TK Pro dư rảnh
                    # (`allow_all_now=True`), không chặn các TK Pro rảnh chỉ vì TK Edu đang bận.
                    active_non_judge_reruns = sum(
                        1
                        for stp in self.rerun_stems.values()
                        if str(stp or "").strip().lower() not in ("judge", "inspect")
                    )
                    if (
                        lane_caps is not None
                        and not allow_all_now
                        and (self._pipeline_active or active_non_judge_reruns > 0)
                        and hasattr(client, "has_busy_or_waiting_judge_endpoint")
                        and client.has_busy_or_waiting_judge_endpoint(
                            exclude_stems=self._judge_running_stems,
                            now=now_dispatch,
                        )
                    ):
                        if not self._judge_running_stems:
                            self._judge_waiting_state = "yielding_to_pipeline"
                        self._slot_cv.wait(timeout=0.15)
                        continue

                    self._judge_waiting_state = ""
                    exec_cap = self._judge_executor._max_workers if self._judge_executor else allowed
                    while (
                        not self._judge_stop_requested
                        and self._judge_pending
                        and self._active_slots_unlocked() < allowed
                        and len(self._judge_running_stems) < exec_cap
                    ):
                        if lane_caps is not None:
                            active_j_reruns = sum(
                                1 for stp in self.rerun_stems.values() if self._is_judge_rerun_step(stp)
                            )
                            if len(self._judge_running_stems) + active_j_reruns >= judge_slot_limit:
                                break
                            active_nj_now = len(self.running_stems) + sum(
                                1
                                for stp in self.rerun_stems.values()
                                if str(stp or "").strip().lower() not in ("judge", "inspect")
                            )
                            if self._has_blocking_ready_rerun_for_judge_lane_unlocked(
                                now_dispatch, active_nj_now, lane_caps["non_judge_cap"]
                            ):
                                break
                        else:
                            if self._has_ready_queued_rerun_unlocked(now_dispatch):
                                break
                            if self._active_slots_unlocked() >= judge_slot_limit:
                                break

                        chosen = None
                        ineligible_drop: list[str] = []
                        for cand in list(self._judge_pending):
                            if (
                                cand in self._judge_running_stems
                                or cand in self.running_stems
                                or cand in self._batch_pending
                                or cand in self._pending_retry_stems
                                or cand in self.rerun_stems
                                or self._is_stem_queued_unlocked(cand)
                            ):
                                continue
                            if not self._is_stem_eligible_for_judge_backfill(cand, files_map):
                                ineligible_drop.append(cand)
                                continue
                            chosen = cand
                            break
                        if ineligible_drop:
                            drop_set = set(ineligible_drop)
                            self._judge_pending = deque(x for x in self._judge_pending if x not in drop_set)
                            self._judge_stems = [x for x in self._judge_stems if x not in drop_set]
                            self._judge_total = len(self._judge_stems)
                        if chosen is None:
                            break
                        self._judge_pending.remove(chosen)
                        self._judge_running_stems.add(chosen)
                        cancel_ev = threading.Event()
                        self._cancel_events[chosen] = cancel_ev
                        self._stopping_stems.discard(chosen)
                        fut = self._judge_executor.submit(_process_judge_one, chosen, cancel_ev, allow_all_now)
                        in_flight.add(fut)
                    if not self._judge_pending and not in_flight:
                        if not (
                            self._judge_follow_pipeline
                            and self._pipeline_active
                            and not self._judge_stop_requested
                        ):
                            break
                self._slot_cv.wait(timeout=0.05)

        for f in list(in_flight):
            try:
                f.result()
            except Exception:
                pass

        with self._slot_cv:
            self._judge_last_finished_summary = {
                "run_seq": self._judge_run_seq,
                "total": self._judge_total,
                "done_count": self._judge_done_count,
                "err_count": self._judge_err_count,
                "stopped": bool(self._judge_stop_requested),
                "stopped_reason": self._judge_stopped_reason,
                "completed_at": time.time(),
            }
            self._last_finished_mode = "judge"
            self._judge_active = False
            self._judge_use_mock = False
            self._judge_client = None
            self._judge_requested_concurrency = None
            self._judge_pending.clear()
            self._judge_cancelled_by_user.clear()
            self._judge_running_stems.clear()
            self._judge_pause_until = 0.0
            self._judge_pause_label = ""
            self._judge_pause_until_vi = ""
            self._judge_pause_reason = ""
            self._judge_waiting_state = ""
            self._judge_all_accounts_active = False
            self._judge_auto_triggered = False
            self._judge_follow_pipeline = False
            self._sync_rerun_concurrency_on_idle_unlocked()
            if self._judge_executor:
                self._judge_executor.shutdown(wait=False)
                self._judge_executor = None
            self._slot_cv.notify_all()

    def try_acquire_file(self, stem: str, step: str = "") -> tuple[bool, str | None]:
        """Đăng ký khóa chạy AI đơn lẻ cho 1 file; trả về (False, lý do) nếu file đang chạy hoặc đang chờ."""
        with self._slot_cv:
            if stem in self.running_stems or stem in self._judge_running_stems:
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
            if stem in self.running_stems or stem in self._judge_running_stems:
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
            eff_step = step or "all"
            is_outage_paused = (outage_wait_s > 0.0) or must_wait_probe
            slot_ok, fifo_lane_key, lane_queue_reason = self._evaluate_rerun_slot_unlocked(
                eff_step, llm_step, allowed, client, now_ts
            )
            has_ready_ahead = self._has_ready_queued_rerun_unlocked(now_ts, lane_key=fifo_lane_key)
            can_run_now = (not is_outage_paused) and (not has_ready_ahead) and slot_ok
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
                "lane_queue_reason": "" if (can_run_now or is_outage_paused) else lane_queue_reason,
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
                            need_single_probe = bool(
                                job.get("allow_outage_queue")
                                and is_non_lite_step
                                and (job.get("outage_waiting") or self._need_outage_probe)
                            )
                            lane_slot_ok, fifo_lane_key, lane_queue_reason = self._evaluate_rerun_slot_unlocked(
                                job.get("step"), j_llm_step, allowed, j_client, now_w
                            )
                            first_ready = None
                            for q_item in self._queued_reruns:
                                if q_item.get("outage_waiting") and float(q_item.get("outage_until") or 0.0) > now_w:
                                    continue
                                if (
                                    fifo_lane_key is not None
                                    and not need_single_probe
                                    and self._rerun_lane_key(q_item.get("step"), q_item.get("llm_step")) != fifo_lane_key
                                ):
                                    continue
                                first_ready = q_item
                                break
                            is_head = bool(first_ready is not None and first_ready["job_id"] == job["job_id"])
                            slot_ok = (
                                (self._active_slots_unlocked() == 0)
                                if need_single_probe
                                else lane_slot_ok
                            )
                            if is_head and slot_ok:
                                self._remove_queued_job_unlocked(job)
                                self.rerun_stems[stem] = job["step"]
                                job["status"] = "running"
                                job["outage_waiting"] = False
                                job["outage_until"] = 0.0
                                job["outage_reason"] = ""
                                job["lane_queue_reason"] = ""
                                if need_single_probe:
                                    self._need_outage_probe = False
                                    self._outage_probe_in_flight = True
                                    job["is_outage_probe"] = True
                                acquired_slot = True
                                self._slot_cv.notify_all()
                                break
                            job["lane_queue_reason"] = "" if need_single_probe else lane_queue_reason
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
            is_running = (
                (stem in self.running_stems)
                or (stem in self._judge_running_stems)
                or (stem in self.rerun_stems)
            )
            if ev is not None or is_running:
                if ev is None:
                    ev = threading.Event()
                    self._cancel_events[stem] = ev
                ev.set()
                self._stopping_stems.add(stem)
                if stem in self.running_stems or stem in self._batch_pending:
                    self._batch_cancelled_by_user.add(stem)
                if stem in self._judge_running_stems or stem in self._judge_pending:
                    self._judge_cancelled_by_user.add(stem)
                self._slot_cv.notify_all()
                return {
                    "ok": True,
                    "stem": stem,
                    "stopped": True,
                    "message": f"Đã gửi yêu cầu dừng chạy AI cho {stem}.docx.",
                }
            if stem in self._judge_pending:
                self._judge_cancelled_by_user.add(stem)
                self._judge_pending = deque(s for s in self._judge_pending if s != stem)
                if stem not in self._judge_cancelled_stems:
                    self._judge_cancelled_stems.append(stem)
                self._slot_cv.notify_all()
                return {
                    "ok": True,
                    "stem": stem,
                    "stopped": True,
                    "was_queued": True,
                    "message": f"Đã hủy chờ chấm bù G-Eval cho {stem}.docx.",
                }
            return {
                "ok": True,
                "stem": stem,
                "stopped": False,
                "message": f"File {stem}.docx hiện không có tiến trình AI nào đang chạy.",
            }

    def stop_judge(self) -> dict:
        """Dừng riêng làn Chấm bù G-Eval mà không ngắt đợt Chạy AI chính hay các lượt rerun khác (BUG-139)."""
        with self._slot_cv:
            if not self._judge_active:
                return {
                    "ok": True,
                    "stopped_stems": [],
                    "message": "Hiện không có đợt chấm bù G-Eval nào đang chạy.",
                }
            self._judge_stop_requested = True
            self._judge_follow_pipeline = False
            if self._pipeline_active:
                self._judge_suppressed_for_pipeline_seq = self._pipeline_run_seq
            self._judge_pending.clear()
            self._judge_pause_until = 0.0
            self._judge_pause_label = ""
            self._judge_pause_until_vi = ""
            self._judge_pause_reason = ""
            self._judge_waiting_state = ""
            self._judge_all_accounts_active = False
            active_j = sorted(self._judge_running_stems)
            for stem in active_j:
                ev = self._cancel_events.get(stem)
                if ev is None:
                    ev = threading.Event()
                    self._cancel_events[stem] = ev
                ev.set()
                self._stopping_stems.add(stem)
            self._slot_cv.notify_all()
            return {
                "ok": True,
                "stopped_stems": active_j,
                "message": "⏹ Đã gửi yêu cầu dừng riêng đợt chấm bù G-Eval (giữ nguyên đợt Chạy AI chính).",
            }

    def stop(self) -> dict:
        with self._slot_cv:
            if self._pipeline_active:
                self.stop_requested = True
            if self._judge_active:
                self._judge_stop_requested = True
            self._judge_follow_pipeline = False
            self._batch_pending.clear()
            self._pending_retry_stems.clear()
            self.retrying_stems.clear()
            self._judge_pending.clear()
            self._outage_pause_until = 0.0
            self._outage_pause_reason = ""
            self._proxy_lock_pause_until = 0.0
            self._proxy_lock_pause_label = ""
            self._proxy_lock_pause_until_vi = ""
            self._proxy_lock_pause_reason = ""
            self._judge_pause_until = 0.0
            self._judge_pause_label = ""
            self._judge_pause_until_vi = ""
            self._judge_pause_reason = ""
            self._judge_waiting_state = ""
            self._retry_pause_until = 0.0
            self._outage_probe_in_flight = False
            self._need_outage_probe = False
            active_stems = sorted(
                set(self.running_stems) | set(self._judge_running_stems) | set(self.rerun_stems)
            )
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
            pipeline_active = self._pipeline_active
            judge_active = self._judge_active
            is_active = pipeline_active or judge_active
            judge_primary = (judge_active and not pipeline_active) or (
                not is_active and self._last_finished_mode == "judge"
            )
            batch_mode = "judge" if (judge_active and not pipeline_active) else "pipeline"

            pipe_running_list = list(self.running_stems)
            judge_running_list = list(self._judge_running_stems)
            rerun_dict = dict(self.rerun_stems)
            stopping_list = sorted(self._stopping_stems)

            if judge_primary:
                running_list = list(judge_running_list)
                stems_list = list(self._judge_stems)
                completed_list = list(self._judge_completed_stems)
                cancelled_list = list(self._judge_cancelled_stems)
                skipped_suspicious_list = []
                errors_dict = dict(self._judge_errors)
                total = self._judge_total
                done_count = self._judge_done_count
                err_count = self._judge_err_count
                stopped = self._judge_stop_requested
                batch_pending_stems = list(self._judge_pending)
            else:
                running_list = list(pipe_running_list)
                stems_list = list(self.stems)
                completed_list = list(self.completed_stems)
                cancelled_list = list(self.cancelled_stems)
                skipped_suspicious_list = list(self.skipped_suspicious_stems)
                errors_dict = dict(self.errors)
                total = self.total
                done_count = self.done_count
                err_count = self.err_count
                stopped = self.stop_requested
                batch_pending_stems = list(self._batch_pending)

            retry_round = self.retry_round if not judge_primary else 0
            retrying_list = list(self.retrying_stems) if not judge_primary else []
            pending_retry_list = list(self._pending_retry_stems) if not judge_primary else []
            retry_until_draft_flag = bool(self._retry_until_draft) if not judge_primary else False
            allowed_workers = self._allowed_workers_unlocked()
            now_st = time.time()
            retry_pause_remaining_s = (
                max(0, int(round(self._retry_pause_until - now_st)))
                if (pipeline_active and self._retry_pause_until > now_st)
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
            batch_pending_count = len(batch_pending_stems)
            judge_pending_stems = list(self._judge_pending)
            batch_outage_rem = (
                max(0, int(round(self._outage_pause_until - now_st)))
                if (pipeline_active and self._outage_pause_until > now_st)
                else 0
            )
            pipe_proxy_lock_rem = (
                max(1, int(-(-(self._proxy_lock_pause_until - now_st) // 1)))
                if (pipeline_active and self._proxy_lock_pause_until > now_st)
                else 0
            )
            judge_pause_rem = (
                max(1, int(-(-(self._judge_pause_until - now_st) // 1)))
                if (judge_active and self._judge_pause_until > now_st)
                else 0
            )
            judge_pause_reason = self._judge_pause_reason if judge_pause_rem > 0 else ""
            judge_pause_label = self._judge_pause_label if judge_pause_rem > 0 else ""
            judge_pause_until_vi = self._judge_pause_until_vi if judge_pause_rem > 0 else ""
            rerun_proxy_lock_items = [
                q for q in queued_reruns if q.get("proxy_lock_waiting") and q["outage_remaining_s"] > 0
            ]
            if judge_primary and judge_pause_rem > 0:
                proxy_lock_pause_remaining_s = judge_pause_rem
                proxy_lock_pause_reason = judge_pause_reason
                proxy_lock_pause_label = judge_pause_label
                proxy_lock_pause_until_vi = judge_pause_until_vi
            elif not judge_primary and pipe_proxy_lock_rem > 0:
                proxy_lock_pause_remaining_s = pipe_proxy_lock_rem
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
            proxy_lock_stopped_reason = (
                self._judge_stopped_reason if judge_primary else self._proxy_lock_stopped_reason
            )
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
            judge_batch_snap = {
                "active": judge_active,
                "run_seq": self._judge_run_seq,
                "total": self._judge_total,
                "done_count": self._judge_done_count,
                "err_count": self._judge_err_count,
                "running": list(judge_running_list),
                "pending_stems": list(judge_pending_stems),
                "pending_count": len(judge_pending_stems),
                "completed": list(self._judge_completed_stems),
                "cancelled": list(self._judge_cancelled_stems),
                "errors": dict(self._judge_errors),
                "stopped": bool(self._judge_stop_requested),
                "pause_remaining_s": judge_pause_rem,
                "pause_reason": judge_pause_reason,
                "pause_label": judge_pause_label,
                "pause_until_vi": judge_pause_until_vi,
                "stopped_reason": self._judge_stopped_reason,
                "waiting_state": self._judge_waiting_state if judge_active else "",
                "all_accounts": bool(self._judge_all_accounts_active) if judge_active else False,
                "auto_triggered": bool(self._judge_auto_triggered) if judge_active else False,
                "last_finished": (
                    dict(self._judge_last_finished_summary)
                    if self._judge_last_finished_summary is not None
                    else None
                ),
            }
            pipeline_batch_snap = {
                "active": pipeline_active,
                "run_seq": self._pipeline_run_seq,
                "total": self.total,
                "done_count": self.done_count,
                "err_count": self.err_count,
                "stopped": bool(self.stop_requested),
                "last_finished": (
                    dict(self._pipeline_last_finished_summary)
                    if self._pipeline_last_finished_summary is not None
                    else None
                ),
            }

        running_steps: dict[str, str] = {}
        running_updated: dict[str, str] = {}
        for s in running_list:
            try:
                ws = FileWorkspace(self.cfg.work_dir, self.cfg.input_dir / f"{s}.docx")
                st = ws.load_state()
                running_steps[s] = str(st.get("current_step") or ("judge" if judge_primary else ""))
                running_updated[s] = str(st.get("updated_at") or "")
            except Exception:
                if judge_primary:
                    running_steps[s] = "judge"

        judge_running_steps: dict[str, str] = {}
        for s in judge_running_list:
            if s in running_steps:
                judge_running_steps[s] = running_steps[s] or "judge"
                continue
            try:
                ws = FileWorkspace(self.cfg.work_dir, self.cfg.input_dir / f"{s}.docx")
                st = ws.load_state()
                judge_running_steps[s] = str(st.get("current_step") or "judge")
                if s not in running_updated:
                    running_updated[s] = str(st.get("updated_at") or "")
            except Exception:
                judge_running_steps[s] = "judge"
        judge_batch_snap["running_steps"] = judge_running_steps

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

        all_running = sorted(set(pipe_running_list) | set(judge_running_list) | set(rerun_dict.keys()))
        all_running_steps = {**rerun_steps, **judge_running_steps, **running_steps}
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
            "pipeline_active": pipeline_active,
            "judge_active": judge_active,
            "pipeline_batch": pipeline_batch_snap,
            "judge_batch": judge_batch_snap,
            "judge_running": judge_running_list,
            "judge_running_steps": judge_running_steps,
            "judge_pending_stems": judge_pending_stems,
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
