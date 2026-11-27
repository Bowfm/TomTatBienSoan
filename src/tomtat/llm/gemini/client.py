"""GeminiClient — điều phối gọi Google AI Studio qua các mixin chuyên trách (pool, quota_sync, outage, stream)."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import random
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from .. import base as _base
from ..base import (
    BaseClient,
    LLMAllModelsOutageError,
    LLMAntiSweepError,
    LLMCancelledError,
    LLMError,
    LLMResult,
    _QUOTA_FILE_LOCK,
    _RPM_WINDOW_S,
    _is_503_overload_error,
    _is_connection_error,
    _is_server_deadline_exceeded,
    _is_timeout_error,
    _parse_json,
    _redact,
    _status_of,
    check_not_cancelled,
    get_active_cancel_event,
    get_active_model_override,
    is_transient,
    normalize_model_override,
    sleep_with_cancel,
)
from ..quota import (
    _disabled_keys_path,
    _load_disabled_keys,
    _load_manual_locked_keys,
    _load_manual_locked_keys_unlocked,
    _manual_locked_keys_path,
    _record_disabled_key,
    _record_zero_quota_cycle,
    _remove_disabled_keys,
    _remove_manual_locks_unlocked,
    _save_manual_locked_keys_unlocked,
    get_model_rpd_per_key,
    get_model_timeout_s,
)
from ..quota_logs import (
    _classify_permanent_key_error,
    _error_consumes_rpd,
    _format_key_label,
    _heal_qps_exhausted_items,
    _heal_regional_rpm_exhausted_items,
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
    _match_log_key_label,
    _reconcile_recent_rpm_from_logs,
    _reconcile_rpd_details_from_logs,
)

_RPM_WINDOW_SAFETY_S = 2.5
_MAX_CONTINUATION_HOPS = 8


def _g():
    return sys.modules[__package__]

from .outage import _GeminiOutageMixin
from .pool import _GeminiPoolMixin, _MirrorCooldownDict
from .quota_sync import _GeminiQuotaSyncMixin
from .stream import (
    _UNSET,
    _BackgroundInteractionError,
    _BackgroundUnsupported,
    _GeminiStreamMixin,
    _PreCallSkipped,
    _REAL_TIME_SLEEP,
    _StreamInteractionError,
    _extract_continuation_ids,
    _is_lite_model,
    _supports_streaming_create,
    _supports_streaming_get,
)


class GeminiClient(
    _GeminiQuotaSyncMixin,
    _GeminiPoolMixin,
    _GeminiOutageMixin,
    _GeminiStreamMixin,
    BaseClient,
):
    """Client thật hỗ trợ xoay vòng nhiều API Key (sticky/round-robin, pacing RPM/QPS & mạch ngắt 503)."""


    def __init__(self, cfg: dict, api_key: str | list[str]):
        super().__init__(cfg)
        from google import genai  # nhập muộn để chế độ mock không cần SDK
        from google.genai._gaos.utils.retries import RetryConfig

        if isinstance(api_key, str):
            raw_keys = [api_key]
        else:
            raw_keys = list(api_key)
        self._api_keys = [k.strip() for k in raw_keys if k and k.strip()]
        if not self._api_keys:
            raise ValueError("Cần ít nhất một API Key hợp lệ.")

        self._key_index = 0
        self._key_lock = threading.RLock()
        self._client_init_lock = threading.Lock()
        self._clients: dict[str, genai.Client] = {}  # lazy init: tạo khi cần
        self._genai = genai
        self._retry_config_cls = RetryConfig
        self._exhausted: set[tuple[str, str]] = set()  # (api_key, model) đã cạn hạn mức trong ngày
        self._exhausted_meta: dict[tuple[str, str], dict] = {}  # (api_key, model) -> {reason, error, at}
        self._rpd_counts: dict[str, int] = {}          # model -> số request đã sử dụng trong ngày (kể cả 503/Timeout/JSON lỗi)
        self._key_rpd_counts: dict[tuple[str, str], int] = {}  # (key, model) -> tổng request đã gọi trong ngày
        self._key_ok_counts: dict[tuple[str, str], int] = {}   # (key, model) -> số lượt gọi thành công/có phản hồi
        self._key_transient_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt lỗi 503/timeout/hủy
        self._key_qps_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 QPS payload
        self._key_regional_rpm_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 RPM theo vùng
        self._key_bg_429_counts: dict[tuple[str, str], int] = {}  # (key, model) -> số lượt bị 429 xử lý nền
        self._pair_cooldown: dict[tuple[str, str], float] = {}  # (key, model) -> timestamp hết cooldown (sau 429)
        self._pair_cooldown_reason: dict[tuple[str, str], str] = {}  # (key, model) -> nguyên nhân cooldown
        self._legacy_key_cooldown_keys: set[str] = set()  # các key có cooldown toàn key (legacy hoặc gán trực tiếp _key_cooldown)
        self._key_cooldown: dict[str, float] = _MirrorCooldownDict(self)  # mirror tương thích ngược theo key
        self._key_cooldown_reason: dict[str, str] = {}  # nguyên nhân cooldown toàn key (legacy)
        self._rpm_tracker: dict[str, list[float]] = {}  # key -> danh sách timestamp request gần đây (chung cho key)
        self._model_rpm_tracker: dict[tuple[str, str], list[float]] = {}  # (key, model) -> timestamps request gần đây
        self._next_allowed_ts: dict[tuple[str, str], float] = {}          # (key, model) -> thời điểm sớm nhất được gọi tiếp
        self._idle_429_strikes: dict[tuple[str, str], int] = {}  # đếm số lần lỗi 429 theo từng cặp (key, model)
        self._key_zero_regional_streak: dict[tuple[str, str], int] = {}  # chuỗi lỗi 429 RPM vùng với quota_limit_value=0
        self._disabled_keys: dict[str, dict] = {}  # key -> metadata khóa/vô hiệu hóa vĩnh viễn (disabled_keys.json)
        self._manual_locked_keys: dict[str, dict] = {}  # key -> metadata người dùng tự khóa cả key (manual_locked_keys.json)
        self._manual_locked_pairs: dict[tuple[str, str], dict] = {}  # (key, model) -> metadata người dùng tự khóa cặp
        self._model_cursor: dict[str, int] = {}  # model -> chỉ số key tiếp theo sẽ gọi (gọi tuần tự #1 -> #N rồi quay vòng)
        self._payload_next_ts: dict[str, float] = {}  # payload_sig -> thời điểm sớm nhất được gửi lại payload giống nhau
        self._payload_penalty_ts: dict[str, float] = {}  # payload_sig -> mốc phạt QPS thực tế (dùng để đánh thức/giãn lại luồng đang ngủ)
        self._payload_model_next_ts: dict[tuple[str, str], float] = {}  # (payload_sig, model) -> pacing/QPS backoff theo model
        self._payload_model_penalty_ts: dict[tuple[str, str], float] = {}  # (payload_sig, model) -> mốc phạt QPS thực tế theo model
        self._model_qps_next_ts: dict[str, float] = {}  # model -> thời điểm sớm nhất hết hạ nhiệt 429 QPS của model
        self._global_qps_next_ts: float = 0.0  # thời điểm sớm nhất cổng chung hết hạ nhiệt sau lỗi 429 QPS
        self._dispatch_slots: list[float] = []  # mốc thời gian gửi API gần nhất/đã đặt chỗ trên toàn bộ luồng
        self._model_503_streak: dict[str, int] = {}  # số lần lỗi 503/tạm thời liên tiếp trên toàn pool theo từng model
        self._model_timeout_streak: dict[str, int] = {}  # số lần lỗi timeout/504 liên tiếp trên toàn pool theo từng model
        self._model_outage_until: dict[str, float] = {}  # model -> timestamp hết thời gian tạm hạ nhiệt sau bão 503 / treo timeout
        self._model_outage_set_at: dict[str, float] = {}  # model -> timestamp đặt outage gần nhất (chặn sibling cũ xóa oan)
        self._model_outage_strikes: dict[str, int] = {}  # model -> số chu kỳ bão 503 liên tiếp chưa có 200 OK (leo thang cooldown)
        self._model_timeout_outage_strikes: dict[str, int] = {}  # model -> số chu kỳ timeout outage liên tiếp (leo thang 180s->360s->600s)
        self._model_recovering: set[str] = set()  # model vừa rời outage, chỉ cho 1 probe thăm dò tại một thời điểm (chống dẫm đạp)
        self._model_outage_probe_owner: dict[str, object] = {}  # model -> probe_token đang nắm quyền 1-probe half-open sau outage
        self._model_outage_events: dict[str, threading.Event] = {}  # model -> Event đánh thức luồng đang ngủ chờ RPM khi vừa mở outage
        self._outage_unlock_seq: int = 0  # tăng mỗi khi người dùng chủ động mở hạ nhiệt 503 trong modal RPD
        self._step_slow_model_until: dict[tuple[str, str], float] = {}  # (model, step) -> timestamp hết hạ nhiệt khi model quá chậm ở bước nhẹ
        self._step_slow_model_set_at: dict[tuple[str, str], float] = {}  # (model, step) -> timestamp đặt hạ nhiệt chậm (chặn sibling cũ xóa oan)
        self._step_slow_strikes: dict[str, int] = {}  # model -> số chu kỳ chậm liên tiếp ở bước nhẹ (leo thang 300s->600s->900s)
        self._step_slow_recovering: set[str] = set()  # model vừa hết slow cooldown, chỉ cho 1 probe bước nhẹ thăm dò
        self._step_slow_probe_owner: dict[str, object] = {}  # model -> probe_token đang nắm quyền 1-probe half-open bước nhẹ
        self._active_model_calls: dict[str, int] = {}  # model -> số cuộc gọi API đang in-flight
        self._active_step_calls: dict[tuple[str, str], list[float]] = {}  # (model, step) -> danh sách mốc t0 đang in-flight
        self._anti_sweep_events: list[tuple[float, str, str]] = []  # [(ts, key, reason)] theo dõi sự cố quét cụm
        self._anti_sweep_tripped: bool = False
        self._anti_sweep_reason: str = ""
        self._anti_sweep_tripped_at: str = ""

        self._api_key = self._api_keys[0]
        self._tls_timeout = threading.local()
        self._tls_use_background = threading.local()
        self._tls_used_background = threading.local()
        self._tls_used_stream = threading.local()
        self._tls_timeout_retries = threading.local()
        self._tls_call_key = threading.local()
        self._tls_api_hops = threading.local()
        self._tls_hop_epochs = threading.local()
        self._tls_payload_model = threading.local()
        self._tls_api_start_ts = threading.local()
        self._tls_progress_cb = threading.local()
        self._tls_cancel_cleanup = threading.local()
        self._cfg_gemini_snapshot: dict | None = None
        self._apply_gemini_config(cfg.get("gemini") or {})

        # File lưu danh sách (key, model) đã cạn quota và bộ đếm RPD trong ngày (theo chu kỳ 00:00 Pacific Time = 15:00 VN)
        work_path = cfg.work_dir if hasattr(cfg, "work_dir") else Path(cfg.get("paths", {}).get("work", "work"))
        self._exhausted_file = Path(work_path) / "quota_exhausted.json"
        self._disabled_keys_file = _disabled_keys_path(Path(work_path))
        self._manual_locked_keys_file = _manual_locked_keys_path(Path(work_path))
        self._disabled_keys_file_sig: tuple[bool, int, int] = (False, 0, 0)
        self._manual_locks_file_sig: tuple[bool, int, int] = (False, 0, 0)
        self._current_cycle_date = _g()._get_quota_cycle_date()
        self._load_exhausted()

    def generate_json(
        self,
        step,
        system,
        prompt,
        schema,
        *,
        log_dir=None,
        attempt=0,
        context=None,
        model_override: str | None = None,
    ):
        """Gọi model theo chiến lược TUẦN TỰ:

        - Model ưu tiên theo models_chain (4 Hydrogen -> 3.8 -> 3.6 -> ...), hoặc khóa cứng 1 model duy nhất
          khi `model_override` / `bind_model_override` được chỉ định (không tự fallback sang model khác).
        - Với mỗi model, gọi lần lượt từ con trỏ hiện tại (key kế tiếp sau key thành công gần nhất)
          tới key cuối, rồi quay vòng lại key #1, cho tới khi thành công.
        - 429 RPD/RPM -> đủ 3 lần trên cùng (key, model) mới đánh dấu hết RPD trong chu kỳ ngày.
        - 429 QPS payload trùng lặp -> lỗi tạm thời toàn cục, KHÔNG tính strike RPD và KHÔNG khóa key; chỉ lùi chờ theo payload.
        - 503 / timeout / 5xx / JSON lỗi -> chuyển sang key kế tiếp, vòng sau thử lại key này.
        - Khi mọi key đều hết RPD cho model -> chuyển sang model kế tiếp (trừ khi đang khóa cứng model).
        """
        held_probes: list[tuple[str, object]] = []
        try:
            return self._generate_json_loop(
                step, system, prompt, schema,
                log_dir=log_dir, attempt=attempt, context=context,
                held_probes=held_probes,
                model_override=model_override,
            )
        finally:
            self._release_probe_leases(held_probes)

    def _generate_json_loop(
        self,
        step,
        system,
        prompt,
        schema,
        *,
        log_dir=None,
        attempt=0,
        context=None,
        held_probes=None,
        model_override: str | None = None,
    ):
        if held_probes is None:
            held_probes = []
        self.sync_keys()
        self.sync_config()
        cancel_ev = get_active_cancel_event()
        check_not_cancelled(cancel_ev)
        if self._anti_sweep_tripped:
            raise LLMAntiSweepError(self._anti_sweep_reason or "Cầu dao Anti-Sweep đang kích hoạt.")
        strict_model = normalize_model_override(model_override) or get_active_model_override()
        last_exc: BaseException | None = None
        net_try = 0
        global_qps_hits = 0
        payload_sig = hashlib.sha256(
            f"{step}\0{system or ''}\0{prompt or ''}".encode("utf-8", errors="replace")
        ).hexdigest()[:24]
        step_chain = [strict_model] if strict_model else self.models_chain_for_step(step)
        eff_qps_recovery_rounds = self.max_qps_recovery_rounds if self.backoff_max > 0.5 else 0
        max_regional_recovery = max(0, self.max_rounds_per_model - 1) if self.max_rounds_per_model else 0
        max_non_reg_recovery = max(6, len(step_chain) * 2)
        qps_pass = 0
        regional_passes_used = 0
        non_reg_passes_used = 0
        routing_fallback_passes = 0
        all_outage_waited = 0
        tried_lite_outage_fallback = False
        forced_models_override: list[str] | None = None
        forced_allow_routing_skip: bool | None = None
        saw_regional_hit = False
        storm_errors = 0
        hit_error_cap = False
        active_chain = list(step_chain)
        lite_reserved_this_pass = False

        def _hit_storm_cap() -> bool:
            nonlocal storm_errors, hit_error_cap
            storm_errors += 1
            eff_cap = self._effective_max_errors_per_call()
            if eff_cap > 0 and storm_errors >= eff_cap:
                hit_error_cap = True
                return True
            return False

        def _inspect_all_outage_unlocked(chain_to_check: list[str], now_ts: float) -> tuple[bool, float, list[str], bool]:
            """Kiểm tra xem TOÀN BỘ model còn key trong `chain_to_check` có đang bị outage hoặc probe-busy không.
            Trả về `(all_blocked, earliest_wait_s, blocked_models, has_probe_busy)`."""
            self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now_ts}
            avail = [
                m for m in chain_to_check
                if any((k, m) not in self._exhausted for k in self._api_keys)
            ]
            if not avail:
                return False, 0.0, [], False
            rems: list[float] = []
            has_probe_busy = False
            for m in avail:
                if (not strict_model) and self._is_prioritized_primary_model(m, step):
                    return False, 0.0, [], False
                rem = self._model_outage_until.get(m, 0.0) - now_ts
                if rem > 0.0:
                    rems.append(rem)
                elif self._has_other_outage_probe_unlocked(m):
                    has_probe_busy = True
                    rems.append(min(10.0, max(1.0, float(self.all_outage_inline_wait_s or 10.0))))
                else:
                    return False, 0.0, [], False
            return True, (min(rems) if rems else 0.0), avail, has_probe_busy

        def _format_outage_error(avail_models: list[str], wait_s_val: float) -> LLMAllModelsOutageError:
            rem_int = max(1, int(round(wait_s_val)))
            mins, secs = divmod(rem_int, 60)
            rem_vi = f"{mins} phút {secs} giây" if mins > 0 else f"{secs} giây"
            if strict_model:
                return LLMAllModelsOutageError(
                    f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) "
                    f"đang hạ nhiệt sau bão 503 để bảo toàn RPD (còn ~{rem_vi}) — đã khóa cứng model nên "
                    f"không tự chuyển sang model khác. Hãy chọn model khác, chuyển về 'Tự động', hoặc mở hạ nhiệt trong bảng RPD.",
                    retry_after_s=wait_s_val,
                    outage_models=[strict_model],
                )
            lite_note = (
                " (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
                if lite_reserved_this_pass
                else ""
            )
            return LLMAllModelsOutageError(
                f"Gọi Gemini tạm nghỉ ở bước {step}: Toàn bộ model khả dụng ({', '.join(avail_models)}) "
                f"đều đang hạ nhiệt sau bão 503 để bảo toàn RPD (còn ~{rem_vi}).{lite_note}",
                retry_after_s=wait_s_val,
                outage_models=list(avail_models),
            )

        while True:
            with self._key_lock:
                self._check_and_reset_cycle()
                self._sync_external_locks_unlocked()
                if strict_model:
                    active_chain, lite_reserved_this_pass = [strict_model], False
                else:
                    active_chain, lite_reserved_this_pass = self._effective_step_chain_unlocked(step)
                all_out_now = False
                all_out_wait = 0.0
                all_out_models: list[str] = []
                all_out_probe_busy = False
                healthy_lite_fallback: list[str] = []
                if self.backoff_max > 0.5 and forced_models_override is None:
                    now_loop = _g().time.time()
                    all_out_now, all_out_wait, all_out_models, all_out_probe_busy = _inspect_all_outage_unlocked(
                        active_chain, now_loop
                    )
                    if (
                        all_out_now
                        and not strict_model
                        and self.allow_lite_on_all_non_lite_outage
                        and lite_reserved_this_pass
                        and not tried_lite_outage_fallback
                    ):
                        healthy_lite_fallback = [
                            m for m in step_chain
                            if _is_lite_model(m)
                            and self._model_outage_until.get(m, 0.0) <= now_loop
                            and not self._has_other_outage_probe_unlocked(m)
                            and any((k, m) not in self._exhausted for k in self._api_keys)
                        ]
            if healthy_lite_fallback:
                tried_lite_outage_fallback = True
                forced_models_override = healthy_lite_fallback
                forced_allow_routing_skip = True
            elif all_out_now:
                if (
                    not strict_model
                    and self.all_outage_inline_wait_s > 0.0
                    and all_out_wait <= self.all_outage_inline_wait_s
                    and all_outage_waited < (2 if all_out_probe_busy else 1)
                ):
                    all_outage_waited += 1
                    sleep_with_cancel(all_out_wait + 0.1, cancel_ev)
                    continue
                raise _format_outage_error(all_out_models, all_out_wait)

            ordered_models = (
                [strict_model]
                if strict_model
                else (
                    forced_models_override
                    if forced_models_override is not None
                    else self._ordered_models_for_call(step)
                )
            )
            allow_routing_skip = (
                False
                if strict_model
                else (
                    forced_allow_routing_skip
                    if forced_allow_routing_skip is not None
                    else (forced_models_override is None or len(ordered_models) > 1)
                )
            )
            forced_models_override = None
            forced_allow_routing_skip = None
            saw_regional_cooldown_skip = False
            skipped_routing_models: list[str] = []
            for model_idx, cur_model in enumerate(ordered_models):
                self._release_probe_leases(held_probes)
                if hit_error_cap:
                    break
                check_not_cancelled(cancel_ev)
                if not self._has_available_key(cur_model):
                    continue  # toàn bộ key đã hết RPD cho model này -> model kế tiếp

                downstream_models = ordered_models[model_idx + 1:] if allow_routing_skip else []
                probe_token = object()
                with self._key_lock:
                    skip_before_enter, claimed_outage_probe, claimed_slow_probe = self._try_enter_model_unlocked(
                        cur_model,
                        step,
                        _g().time.time(),
                        downstream_models=downstream_models,
                        probe_token=probe_token,
                        allow_outage_skip=allow_routing_skip,
                    )
                if skip_before_enter:
                    if cur_model not in skipped_routing_models:
                        skipped_routing_models.append(cur_model)
                    continue
                if claimed_outage_probe or claimed_slow_probe:
                    held_probes.append((cur_model, probe_token))

                round_no = 1
                tried_this_round: set[str] = set()
                regional_rpm_keys_this_round: set[str] = set()
                bg_overload_keys_this_round: set[str] = set()
                qps_keys_this_round: set[str] = set()
                skip_model = False
                made_api_call_on_model = False
                qps_streak = 0
                timeouts_on_model = 0
                transient_on_model = 0
                force_bg_next: bool | None = None

                while not skip_model:
                    check_not_cancelled(cancel_ev)
                    with self._key_lock:
                        self._check_and_reset_cycle()
                        now_skip_chk = _g().time.time()
                        slow_at_acquire = (
                            self._step_slow_model_until.get((cur_model, step), 0.0)
                            if step in self.slow_step_threshold_s
                            else 0.0
                        )
                        eff_slow_baseline = slow_at_acquire if force_bg_next is not None else 0.0
                        retry_skip_outage = False
                        retry_skip_slow = False
                        if tried_this_round:
                            retry_skip_outage, retry_skip_slow = self._evaluate_model_skip_unlocked(
                                cur_model,
                                step,
                                now_skip_chk,
                                fallback_models=downstream_models,
                                outage_baseline=0.0,
                                slow_baseline=eff_slow_baseline,
                                owner_token=probe_token,
                                allow_outage_skip=allow_routing_skip,
                            )
                        should_skip_cooled = (
                            False
                            if (retry_skip_outage or retry_skip_slow)
                            else (
                                self._should_skip_cooled_model_unlocked(
                                    cur_model, downstream_models, tried_this_round, now_skip_chk
                                )
                                if downstream_models
                                else False
                            )
                        )
                        all_regional_cooled = (
                            False
                            if (retry_skip_outage or retry_skip_slow or should_skip_cooled)
                            else self._all_remaining_keys_in_regional_cooldown_unlocked(
                                cur_model, ordered_models, model_idx, tried_this_round, now_skip_chk
                            )
                        )
                        if should_skip_cooled:
                            has_reg_reason = any(
                                self._get_cooldown_reason_unlocked(k, cur_model) == "regional_rpm"
                                for k in self._api_keys
                                if (k, cur_model) not in self._exhausted
                                and (not tried_this_round or k not in tried_this_round)
                            )
                            if has_reg_reason:
                                saw_regional_cooldown_skip = True
                        elif all_regional_cooled:
                            saw_regional_cooldown_skip = True
                    if retry_skip_outage or retry_skip_slow or should_skip_cooled or all_regional_cooled:
                        if (
                            not made_api_call_on_model
                            and not all_regional_cooled
                            and cur_model not in skipped_routing_models
                        ):
                            skipped_routing_models.append(cur_model)
                        skip_model = True
                        break
                    cur_key, cur_client, wait_s, scheduled_ts = self._acquire_paced_key_client_with_ts(
                        cur_model, skip=tried_this_round
                    )
                    if cur_key is None:
                        if not self._has_available_key(cur_model):
                            break  # mọi key đã hết RPD (429) -> model kế tiếp
                        with self._key_lock:
                            non_exh_tried = [
                                k for k in tried_this_round
                                if (k, cur_model) not in self._exhausted
                            ]
                        all_regional_in_round = (
                            bool(non_exh_tried)
                            and set(non_exh_tried).issubset(regional_rpm_keys_this_round)
                        )
                        if all_regional_in_round:
                            break  # toàn bộ key thử trong vòng đều gặp RPM vùng -> chuyển sang model dự phòng / vòng phục hồi
                        all_cooled_in_round = (
                            bool(non_exh_tried)
                            and bool(bg_overload_keys_this_round)
                            and set(non_exh_tried).issubset(
                                regional_rpm_keys_this_round | bg_overload_keys_this_round | qps_keys_this_round
                            )
                        )
                        if all_cooled_in_round:
                            break  # toàn bộ key khả dụng trong vòng đều gặp 429 xử lý nền / RPM vùng / QPS -> chuyển model dự phòng ngay
                        non_reg_tried = max(0, len(non_exh_tried) - len(regional_rpm_keys_this_round))
                        if (
                            self._is_prioritized_primary_model(cur_model, step)
                            and non_reg_tried > 0
                            and (
                                (timeouts_on_model > 0 and (timeouts_on_model + transient_on_model) >= non_reg_tried)
                                or (
                                    self.max_transient_per_model
                                    and transient_on_model >= self.max_transient_per_model
                                    and transient_on_model >= non_reg_tried
                                )
                            )
                        ):
                            break  # toàn bộ key khả dụng trong vòng đều timeout/503 -> tạm chuyển model dự phòng cho lượt gọi này
                        if (
                            self._is_prioritized_primary_model(cur_model, step)
                            and qps_streak >= 3
                            and qps_streak >= max(1, non_reg_tried)
                        ):
                            break  # đã quét hết 1 vòng toàn bộ key của model chính mà vẫn bị 429 QPS -> chuyển model dự phòng / vòng phục hồi
                        # Đã quét hết 1 vòng pool mà chưa thành công (503 / lỗi tạm thời) -> quay lại từ đầu
                        if self.max_rounds_per_model and round_no >= self.max_rounds_per_model:
                            break  # tạm hạ xuống model kế tiếp cho lượt gọi này (không đánh dấu hết RPD)
                        round_no += 1
                        tried_this_round.clear()
                        regional_rpm_keys_this_round.clear()
                        bg_overload_keys_this_round.clear()
                        qps_keys_this_round.clear()
                        sleep_with_cancel(max(0.0, min(self.backoff_max, self.backoff_base)), cancel_ev)
                        continue

                    prev_tls_pm = getattr(self._tls_payload_model, "value", _UNSET)
                    self._tls_payload_model.value = cur_model
                    try:
                        payload_wait_s = self._reserve_payload_wait(payload_sig, min_wait_s=wait_s)
                        gateway_wait_s = self._reserve_gateway_wait(min_wait_s=max(wait_s, payload_wait_s))
                    finally:
                        self._tls_payload_model.value = prev_tls_pm
                    eff_wait_s = max(wait_s, payload_wait_s, gateway_wait_s)
                    payload_reserved = wait_s <= 0.0

                    with self._key_lock:
                        self._sync_external_locks_unlocked()
                        now_pre_sleep = _g().time.time()
                        pre_sleep_outage, pre_sleep_slow = self._evaluate_model_skip_unlocked(
                            cur_model,
                            step,
                            now_pre_sleep,
                            fallback_models=downstream_models,
                            outage_baseline=0.0,
                            slow_baseline=eff_slow_baseline,
                            owner_token=probe_token,
                            allow_outage_skip=allow_routing_skip,
                        )
                        pre_sleep_cd = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                        pre_sleep_unusable = bool(
                            (cur_key, cur_model) in self._exhausted
                            or (pre_sleep_cd > scheduled_ts + 0.01 and pre_sleep_cd > now_pre_sleep)
                        )
                        init_wait_reason = (
                            self._compute_wait_reason_unlocked(
                                cur_key, cur_model, payload_sig, eff_wait_s, wait_s, now_pre_sleep
                            )
                            if not (pre_sleep_outage or pre_sleep_slow or pre_sleep_unusable)
                            else ""
                        )
                    if pre_sleep_outage or pre_sleep_slow:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        if not made_api_call_on_model and cur_model not in skipped_routing_models:
                            skipped_routing_models.append(cur_model)
                        skip_model = True
                        break
                    if pre_sleep_unusable:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        continue
                    if eff_wait_s > 0.0 and now_pre_sleep + eff_wait_s > scheduled_ts + 0.01:
                        target_sched_ts = now_pre_sleep + eff_wait_s
                        self._update_call_timestamp(cur_key, cur_model, scheduled_ts, target_sched_ts)
                        scheduled_ts = target_sched_ts

                    tried_this_round.add(cur_key)
                    net_try += 1
                    key_lbl = self._key_label(cur_key)
                    call_timeout = self._compute_call_timeout_s(
                        cur_model, system, prompt, timeout_retries=timeouts_on_model, step=step
                    )
                    will_use_bg = self._should_use_background(
                        call_timeout, cur_client, force_bg=force_bg_next, model_name=cur_model
                    )
                    inter_obj_init = getattr(cur_client, "interactions", None)
                    will_use_stream = bool(
                        self.use_streaming
                        and _supports_streaming_create(getattr(inter_obj_init, "create", None))
                        and (not will_use_bg or _supports_streaming_get(getattr(inter_obj_init, "get", None)))
                    )
                    if (
                        will_use_bg
                        and call_timeout is not None
                        and call_timeout >= 180.0
                        and self.background_min_wait_s > 0.0
                    ):
                        bg_floor = (
                            max(self.background_min_wait_s, 1200.0)
                            if timeouts_on_model >= 1
                            else self.background_min_wait_s
                        )
                        call_timeout = round(max(call_timeout, bg_floor), 1)
                    t_init = _g().time.time()
                    record = {
                        "step": step,
                        "attempt": attempt,
                        "net_try": net_try,
                        "model": cur_model,
                        **({"model_override": strict_model} if strict_model else {}),
                        "key_label": key_lbl,
                        "round": round_no,
                        "timeout_s": call_timeout,
                        **({"background": True} if will_use_bg else {}),
                        **({"stream": True} if will_use_stream else {}),
                        "started_at": datetime.now().isoformat(timespec="seconds"),
                        "started_epoch": round(t_init, 3),
                        "in_progress": True,
                        "phase": "waiting_rpm" if eff_wait_s >= 0.5 else "calling_api",
                        "wait_s": round(eff_wait_s, 1) if eff_wait_s >= 0.5 else 0,
                        **({"wait_reason": init_wait_reason} if init_wait_reason else {}),
                        "status": "waiting" if eff_wait_s >= 0.5 else "running",
                        "generation_config": self._gen_config(step, cur_model, timeout_retries=timeouts_on_model),
                        "system": system,
                        "prompt": prompt,
                        "schema": schema,
                    }
                    log_path = _g().write_log(log_dir, record, self._api_keys)

                    if eff_wait_s > 0:
                        with self._key_lock:
                            self._sync_external_locks_unlocked()
                            now_before_wait = _g().time.time()
                            cooldown_before_wait = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                            payload_penalty_before_wait = max(
                                self._payload_penalty_ts.get(payload_sig, 0.0),
                                self._payload_model_penalty_ts.get((payload_sig, cur_model), 0.0),
                            )
                            pre_wait_outage, pre_wait_slow = self._evaluate_model_skip_unlocked(
                                cur_model,
                                step,
                                now_before_wait,
                                fallback_models=downstream_models,
                                outage_baseline=0.0,
                                slow_baseline=eff_slow_baseline,
                                owner_token=probe_token,
                                allow_outage_skip=allow_routing_skip,
                            )
                            pre_wait_unusable = bool(
                                (cur_key, cur_model) in self._exhausted
                                or (cooldown_before_wait > scheduled_ts + 0.01 and cooldown_before_wait > now_before_wait)
                            )
                        if pre_wait_outage or pre_wait_slow or pre_wait_unusable:
                            self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="skipped",
                                action=(
                                    "fallback_model_outage"
                                    if pre_wait_outage
                                    else ("fallback_slow_model" if pre_wait_slow else "requeue_after_wait")
                                ),
                            )
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if pre_wait_outage or pre_wait_slow:
                                if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                    skipped_routing_models.append(cur_model)
                                skip_model = True
                                break
                            tried_this_round.discard(cur_key)
                            continue
                        total_waited_s = 0.0
                        rem_wait_s = eff_wait_s
                        abort_to_next_model = False
                        abort_to_next_key = False
                        with self._key_lock:
                            outage_wake_ev = self._get_outage_wake_event_unlocked(cur_model)
                        while rem_wait_s > 0:
                            sleep_target_s = rem_wait_s + 0.05
                            if _g().time.sleep is _REAL_TIME_SLEEP and self.backoff_max > 0.5 and sleep_target_s > 0.5:
                                slept_chunk_total = 0.0
                                while slept_chunk_total < sleep_target_s:
                                    if cancel_ev is not None and cancel_ev.is_set():
                                        self._raise_cancelled_log(
                                            record, log_dir, log_path, t_init,
                                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                        )
                                    if outage_wake_ev.is_set():
                                        break
                                    step_s = min(0.4, sleep_target_s - slept_chunk_total)
                                    if cancel_ev is not None:
                                        if cancel_ev.wait(timeout=step_s):
                                            self._raise_cancelled_log(
                                                record, log_dir, log_path, t_init,
                                                in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                            )
                                    else:
                                        if outage_wake_ev.wait(timeout=step_s):
                                            break
                                    slept_chunk_total += step_s
                                total_waited_s += min(rem_wait_s, slept_chunk_total)
                            else:
                                if cancel_ev is not None:
                                    if cancel_ev.wait(timeout=sleep_target_s):
                                        self._raise_cancelled_log(
                                            record, log_dir, log_path, t_init,
                                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                                        )
                                else:
                                    _g().time.sleep(sleep_target_s)
                                total_waited_s += rem_wait_s
                            # Trong lúc ngủ chờ, luồng khác có thể đã đánh dấu key cạn RPD, phạt cooldown mới,
                            # model vào bão 503/probe half-open/chậm bước nhẹ (cooldown hoặc in-flight),
                            # hoặc vừa gặp 429 QPS và đẩy _global_qps_next_ts / _model_qps_next_ts ra xa hơn.
                            with self._key_lock:
                                self._sync_external_locks_unlocked()
                                now_after_wait = _g().time.time()
                                cur_cd = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                                entered_outage, entered_slow = self._evaluate_model_skip_unlocked(
                                    cur_model,
                                    step,
                                    now_after_wait,
                                    fallback_models=downstream_models,
                                    outage_baseline=0.0,
                                    slow_baseline=eff_slow_baseline,
                                    owner_token=probe_token,
                                    allow_outage_skip=allow_routing_skip,
                                )
                                became_unusable = (
                                    (cur_key, cur_model) in self._exhausted
                                    or (cur_cd > scheduled_ts + 0.01 and cur_cd > now_after_wait)
                                )
                                need_qps_gate_wait = 0.0
                                need_pacing_wait = 0.0
                                cur_payload_penalty = max(
                                    self._payload_penalty_ts.get(payload_sig, 0.0),
                                    self._payload_model_penalty_ts.get((payload_sig, cur_model), 0.0),
                                )
                                if not (entered_outage or entered_slow or became_unusable):
                                    if self.backoff_max > 0.5:
                                        qps_due = max(
                                            self._global_qps_next_ts,
                                            self._model_qps_next_ts.get(cur_model, 0.0),
                                        )
                                        if cur_payload_penalty > payload_penalty_before_wait + 0.02:
                                            qps_due = max(qps_due, cur_payload_penalty)
                                        if qps_due > now_after_wait + 0.02:
                                            need_qps_gate_wait = qps_due - now_after_wait
                                    need_pacing_wait = self._sibling_pacing_wait_unlocked(
                                        cur_key, cur_model, scheduled_ts, now_after_wait
                                    )
                                aborted_qps_spiral = bool(
                                    self.backoff_max >= 2.0
                                    and not (entered_outage or entered_slow or became_unusable)
                                    and need_qps_gate_wait > 12.0
                                    and total_waited_s >= 10.0
                                    and self._has_non_outage_fallback_unlocked(
                                        cur_model, now_after_wait, models_chain=downstream_models, owner_token=probe_token
                                    )
                                )
                                if not (entered_outage or entered_slow or became_unusable or aborted_qps_spiral):
                                    req_prelim_wait = max(need_qps_gate_wait, need_pacing_wait)
                                    if req_prelim_wait > 0.0:
                                        prelim_sched_ts = now_after_wait + req_prelim_wait
                                        if prelim_sched_ts > scheduled_ts + 0.01:
                                            self._update_call_timestamp_unlocked(
                                                cur_key, cur_model, scheduled_ts, prelim_sched_ts
                                            )
                                            scheduled_ts = prelim_sched_ts
                            if entered_outage or entered_slow or became_unusable or aborted_qps_spiral:
                                self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                                record.update(
                                    in_progress=False,
                                    phase="done",
                                    status="skipped",
                                    action=(
                                        "fallback_model_outage"
                                        if entered_outage
                                        else (
                                            "fallback_slow_model"
                                            if entered_slow
                                            else ("fallback_qps_wait" if aborted_qps_spiral else "requeue_after_wait")
                                        )
                                    ),
                                )
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if entered_outage or entered_slow or aborted_qps_spiral:
                                    if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                        skipped_routing_models.append(cur_model)
                                    abort_to_next_model = True
                                else:
                                    tried_this_round.discard(cur_key)
                                    abort_to_next_key = True
                                break
                            if need_qps_gate_wait > 0.0 or need_pacing_wait > 0.0 or not payload_reserved:
                                prev_tls_pm_w = getattr(self._tls_payload_model, "value", _UNSET)
                                self._tls_payload_model.value = cur_model
                                try:
                                    extra_p_wait = 0.0
                                    if not payload_reserved:
                                        payload_reserved = True
                                        extra_p_wait = self._reserve_payload_wait(payload_sig, min_wait_s=0.0)
                                    req_extra_wait = max(need_qps_gate_wait, need_pacing_wait, extra_p_wait)
                                    if req_extra_wait > 0.0:
                                        payload_penalty_before_wait = max(payload_penalty_before_wait, cur_payload_penalty)
                                        extra_g_wait = self._reserve_gateway_wait(min_wait_s=req_extra_wait)
                                finally:
                                    self._tls_payload_model.value = prev_tls_pm_w
                                if req_extra_wait > 0.0:
                                    rem_wait_s = max(req_extra_wait, extra_g_wait)
                                    target_sched_ts = now_after_wait + rem_wait_s
                                    if target_sched_ts > scheduled_ts + 0.01:
                                        self._update_call_timestamp(cur_key, cur_model, scheduled_ts, target_sched_ts)
                                        scheduled_ts = target_sched_ts
                                    new_total_wait = total_waited_s + rem_wait_s
                                    if new_total_wait >= 0.5:
                                        with self._key_lock:
                                            up_reason = self._compute_wait_reason_unlocked(
                                                cur_key, cur_model, payload_sig, rem_wait_s, need_pacing_wait, now_after_wait
                                            )
                                        record.update(
                                            phase="waiting_rpm",
                                            status="waiting",
                                            wait_s=round(new_total_wait, 1),
                                            **({"wait_reason": up_reason} if up_reason else {}),
                                        )
                                        log_path = _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    continue
                            rem_wait_s = 0.0
                        if abort_to_next_model:
                            break
                        if abort_to_next_key:
                            continue

                    if cancel_ev is not None and cancel_ev.is_set():
                        self._raise_cancelled_log(
                            record, log_dir, log_path, t_init,
                            in_flight=False, cur_key=cur_key, cur_model=cur_model, scheduled_ts=scheduled_ts,
                        )

                    call_system, call_prompt = self._differentiate_request_payload(
                        step,
                        system,
                        prompt,
                        cur_model=cur_model,
                        key_lbl=key_lbl,
                        net_try=net_try,
                        attempt=attempt,
                        global_qps_hits=global_qps_hits,
                        qps_pass=qps_pass,
                        log_dir=log_dir,
                        context=context,
                    )

                    t0 = _g().time.time()
                    record.update(
                        started_at=datetime.now().isoformat(timespec="seconds"),
                        started_epoch=round(t0, 3),
                        in_progress=True,
                        phase="calling_api",
                        status="running",
                    )
                    log_path = _g().write_log(log_dir, record, self._api_keys, log_path=log_path)

                    used_bg = False
                    used_stream = False
                    api_call_t0 = t0
                    progress_lock = threading.Lock()
                    progress_state = {"closed": False, "last_write": 0.0, "last_phase": "", "last_reconn": 0}

                    def _on_live_progress(update: dict, *, force: bool = False) -> None:
                        if not isinstance(update, dict):
                            return
                        with progress_lock:
                            if progress_state["closed"]:
                                return
                            if cancel_ev is not None and cancel_ev.is_set():
                                return
                            now_p = _g().time.monotonic()
                            new_phase = str(update.get("stream_phase") or "")
                            new_reconn = int(update.get("stream_reconnects") or 0)
                            changed_state = (
                                new_phase != progress_state["last_phase"]
                                or new_reconn != progress_state["last_reconn"]
                            )
                            record.update(update)
                            if not (log_dir is not None and log_path is not None):
                                return
                            if not (force or changed_state or (now_p - progress_state["last_write"]) >= 2.0):
                                return
                            progress_state["last_write"] = now_p
                            progress_state["last_phase"] = new_phase
                            progress_state["last_reconn"] = new_reconn
                            snap = dict(record)
                        try:
                            _g().write_log(log_dir, snap, self._api_keys, log_path=log_path)
                        except Exception:
                            pass

                    try:
                        prev_tls_timeout = getattr(self._tls_timeout, "value", _UNSET)
                        prev_tls_bg = getattr(self._tls_use_background, "value", _UNSET)
                        prev_tls_used_bg = getattr(self._tls_used_background, "value", _UNSET)
                        prev_tls_used_stream = getattr(self._tls_used_stream, "value", _UNSET)
                        prev_tls_to_retries = getattr(self._tls_timeout_retries, "value", _UNSET)
                        prev_tls_key = getattr(self._tls_call_key, "value", _UNSET)
                        prev_tls_hops = getattr(self._tls_api_hops, "value", _UNSET)
                        prev_tls_ep = getattr(self._tls_hop_epochs, "value", _UNSET)
                        prev_tls_api_start = getattr(self._tls_api_start_ts, "value", _UNSET)
                        prev_tls_progress = getattr(self._tls_progress_cb, "value", None)
                        self._tls_timeout.value = call_timeout
                        self._tls_use_background.value = force_bg_next if force_bg_next is not None else _UNSET
                        self._tls_used_background.value = False
                        self._tls_used_stream.value = False
                        self._tls_timeout_retries.value = timeouts_on_model
                        self._tls_call_key.value = cur_key
                        self._tls_api_hops.value = 1
                        self._tls_hop_epochs.value = []
                        self._tls_api_start_ts.value = t0
                        self._tls_progress_cb.value = _on_live_progress
                        try:
                            if cancel_ev is None:
                                sem = self._semaphore
                                with sem:
                                    registered_active = False
                                    active_t0 = t0
                                    try:
                                        with self._key_lock:
                                            self._sync_external_locks_unlocked()
                                            now_pre_call = _g().time.time()
                                            cd_pre_call = self._get_cooldown_ts_unlocked(cur_key, cur_model)
                                            pre_call_outage, pre_call_slow = self._evaluate_model_skip_unlocked(
                                                cur_model,
                                                step,
                                                now_pre_call,
                                                fallback_models=downstream_models,
                                                outage_baseline=0.0,
                                                slow_baseline=eff_slow_baseline,
                                                owner_token=probe_token,
                                                allow_outage_skip=allow_routing_skip,
                                            )
                                            pre_call_unusable = bool(
                                                (cur_key, cur_model) in self._exhausted
                                                or cd_pre_call > now_pre_call
                                                or self._has_sibling_pacing_conflict_unlocked(
                                                    cur_key, cur_model, scheduled_ts, now_pre_call
                                                )
                                            )
                                            if not (pre_call_outage or pre_call_slow or pre_call_unusable):
                                                self._update_call_timestamp_unlocked(
                                                    cur_key, cur_model, scheduled_ts, now_pre_call
                                                )
                                                self._active_model_calls[cur_model] = (
                                                    self._active_model_calls.get(cur_model, 0) + 1
                                                )
                                                self._active_step_calls.setdefault((cur_model, step), []).append(
                                                    now_pre_call
                                                )
                                                registered_active = True
                                                active_t0 = now_pre_call
                                        if pre_call_outage or pre_call_slow or pre_call_unusable:
                                            raise _PreCallSkipped(
                                                entered_outage=pre_call_outage,
                                                entered_slow=pre_call_slow,
                                            )
                                        self._tls_api_start_ts.value = active_t0
                                        text, usage, status = self._call_once(
                                            cur_model, step, call_system, call_prompt, schema, client=cur_client
                                        )
                                    finally:
                                        if registered_active:
                                            self._unregister_active_call(cur_model, step, active_t0)
                            else:
                                text, usage, status = self._call_once_cancellable(
                                    cancel_ev, cur_model, step, call_system, call_prompt, schema, cur_client,
                                    cur_key, scheduled_ts, t_init, t0, record, log_dir, log_path,
                                    step_chain=downstream_models,
                                    outage_at_acquire=0.0,
                                    slow_at_acquire=eff_slow_baseline,
                                    probe_token=probe_token,
                                    allow_outage_skip=allow_routing_skip,
                                )
                            call_hops = max(1, int(getattr(self._tls_api_hops, "value", 1) or 1))
                            extra_hop_epochs = list(getattr(self._tls_hop_epochs, "value", []) or [])
                        finally:
                            with progress_lock:
                                progress_state["closed"] = True
                            raw_start_ts = getattr(self._tls_api_start_ts, "value", t0)
                            api_call_t0 = float(raw_start_ts) if isinstance(raw_start_ts, (int, float)) else t0
                            used_bg = bool(getattr(self._tls_used_background, "value", False))
                            used_stream = bool(getattr(self._tls_used_stream, "value", False))
                            self._tls_timeout.value = prev_tls_timeout
                            self._tls_use_background.value = prev_tls_bg
                            self._tls_used_background.value = prev_tls_used_bg
                            self._tls_used_stream.value = prev_tls_used_stream
                            self._tls_timeout_retries.value = prev_tls_to_retries
                            self._tls_call_key.value = prev_tls_key
                            self._tls_api_hops.value = prev_tls_hops
                            self._tls_hop_epochs.value = prev_tls_ep
                            self._tls_api_start_ts.value = prev_tls_api_start
                            self._tls_progress_cb.value = prev_tls_progress
                            if used_bg:
                                record["background"] = True
                            else:
                                record.pop("background", None)
                            if used_stream:
                                record["stream"] = True
                            else:
                                record.pop("stream", None)
                        made_api_call_on_model = True
                        qps_streak = 0
                        with self._key_lock:
                            self._idle_429_strikes.pop((cur_key, cur_model), None)
                            self._key_zero_regional_streak.pop((cur_key, cur_model), None)
                            self._clear_cooldown_unlocked(cur_key, model=cur_model)
                        if call_hops > 1:
                            record["api_hops"] = call_hops
                            record["hop_epochs"] = [round(api_call_t0, 3)] + extra_hop_epochs
                        self._increment_rpd(cur_model, cur_key, category="ok", count=call_hops)
                        now_ok = _g().time.time()
                        dur = now_ok - api_call_t0
                        is_light_step_ok = bool(
                            self.backoff_max > 0.5
                            and self.slow_step_cooldown_s > 0.0
                            and step in self.slow_step_threshold_s
                            and not self._is_prioritized_primary_model(cur_model, step)
                        )
                        if is_light_step_ok and dur >= self.slow_step_threshold_s[step]:
                            with self._key_lock:
                                self._mark_model_slow_steps_unlocked(cur_model, now_ok, escalate=True)
                        record.update(
                            in_progress=False,
                            phase="done",
                            duration_s=round(dur, 2),
                            response_text=text,
                            usage=usage,
                            status=str(status),
                            api_status=str(status) if status is not None else "",
                        )
                        if str(status or "").lower() == "incomplete" or not (text or "").strip():
                            thought_tok = (usage or {}).get("total_thought_tokens") or 0
                            out_tok = (usage or {}).get("total_output_tokens") or 0
                            max_tok = (record.get("generation_config") or {}).get("max_output_tokens")
                            if str(status or "").lower() == "incomplete" or (
                                max_tok and (thought_tok + out_tok) >= int(max_tok)
                            ):
                                err_msg = (
                                    f"Phản hồi bị cắt do chạm trần max_output_tokens={max_tok} "
                                    f"(api_status={status}, think={thought_tok}, out={out_tok}); "
                                    f"hãy tăng max_output_tokens hoặc giảm thinking_level"
                                )
                            else:
                                err_msg = (
                                    f"Phản hồi rỗng từ Gemini (api_status={status}, "
                                    f"think={thought_tok}, out={out_tok})"
                                )
                            self._touch_payload_gap_after_failure(payload_sig)
                            record.update(status="error", error=err_msg)
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            last_exc = LLMError(err_msg)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        data = _parse_json(text)
                        with self._key_lock:
                            outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                            if api_call_t0 >= outage_set_at - 1e-6:
                                had_saved_outage = cur_model in self._model_outage_until
                                self._model_503_streak.pop(cur_model, None)
                                self._model_timeout_streak.pop(cur_model, None)
                                self._model_outage_until.pop(cur_model, None)
                                self._model_outage_set_at.pop(cur_model, None)
                                self._model_outage_strikes.pop(cur_model, None)
                                self._model_timeout_outage_strikes.pop(cur_model, None)
                                self._model_recovering.discard(cur_model)
                                if self._model_outage_probe_owner.get(cur_model) is probe_token:
                                    self._model_outage_probe_owner.pop(cur_model, None)
                                if had_saved_outage:
                                    self._save_quota_state_unlocked()
                            if is_light_step_ok and dur < self.slow_step_threshold_s[step]:
                                # Chỉ dọn slow cooldown nếu cuộc gọi này thực sự bắt đầu sau mốc ghi nhận chậm gần nhất
                                # (tránh luồng anh em cũ tình cờ xong nhanh xóa mất cooldown luồng khác vừa đặt).
                                latest_set_at = max(
                                    (self._step_slow_model_set_at.get((cur_model, s), 0.0) for s in self.slow_step_threshold_s),
                                    default=0.0,
                                )
                                if api_call_t0 >= latest_set_at - 1e-6:
                                    for s in self.slow_step_threshold_s:
                                        self._step_slow_model_until.pop((cur_model, s), None)
                                        self._step_slow_model_set_at.pop((cur_model, s), None)
                                    self._step_slow_strikes.pop(cur_model, None)
                                    self._step_slow_recovering.discard(cur_model)
                                    if self._step_slow_probe_owner.get(cur_model) is probe_token:
                                        self._step_slow_probe_owner.pop(cur_model, None)
                        record["parsed_ok"] = True
                        _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                        return LLMResult(data=data, text=text, usage=usage, duration_s=dur, model=cur_model)
                    except LLMCancelledError:
                        raise
                    except _PreCallSkipped as skip_exc:
                        self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="skipped",
                            action=(
                                "fallback_model_outage"
                                if skip_exc.entered_outage
                                else ("fallback_slow_model" if skip_exc.entered_slow else "requeue_after_wait")
                            ),
                        )
                        _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                        if skip_exc.entered_outage or skip_exc.entered_slow:
                            if not made_api_call_on_model and cur_model not in skipped_routing_models:
                                skipped_routing_models.append(cur_model)
                            skip_model = True
                            break
                        tried_this_round.discard(cur_key)
                        continue
                    except json.JSONDecodeError as exc:
                        made_api_call_on_model = True
                        qps_streak = 0
                        self._touch_payload_gap_after_failure(payload_sig)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(_g().time.time() - api_call_t0, 2),
                            error=f"JSON không hợp lệ: {exc}",
                        )
                        _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                        last_exc = exc
                        if _hit_storm_cap():
                            skip_model = True
                            break
                        continue  # thử key kế tiếp
                    except Exception as exc:  # noqa: BLE001
                        made_api_call_on_model = True
                        err_str = _redact(f"{type(exc).__name__}: {exc}", self._api_keys)
                        st_code = _status_of(exc)
                        manual_hops_done = max(0, int(getattr(exc, "_tomtat_completed_hops", 0) or 0))
                        exc_c_ids = _extract_continuation_ids(exc)
                        extra_unpaced_hops = max(0, (len(exc_c_ids) - 1) - manual_hops_done) if exc_c_ids else 0
                        if extra_unpaced_hops > 0:
                            self._record_extra_hops(cur_key, cur_model, extra_unpaced_hops)
                        completed_hops = max(manual_hops_done, max(0, len(exc_c_ids) - 1) if exc_c_ids else 0)
                        if completed_hops > 0:
                            self._increment_rpd(cur_model, cur_key, category="ok", count=completed_hops)
                            record["completed_hops"] = completed_hops
                            record["api_hops"] = completed_hops + 1
                            hop_eps = getattr(exc, "_tomtat_hop_epochs", None)
                            if isinstance(hop_eps, list) and hop_eps:
                                record["hop_epochs"] = [round(api_call_t0, 3)] + hop_eps
                        # Lỗi 503 (high demand), 500, 502, 504 hoặc Timeout vẫn được tính vào ước tính RPD
                        if _error_consumes_rpd(err_str, st_code):
                            self._increment_rpd(cur_model, cur_key, category="transient")
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(_g().time.time() - api_call_t0, 2),
                            error=err_str,
                        )
                        last_exc = exc
                        err_lower = err_str.lower()
                        is_quota_429 = (
                            st_code == 429
                            or "resource_exhausted" in err_lower
                            or "resource has been exhausted" in err_lower
                            or "exceeded a quota" in err_lower
                            or "quota exceeded" in err_lower
                            or "too_many_requests" in err_lower
                        )
                        if is_quota_429:
                            if _is_payload_qps_429(err_lower):
                                # Giới hạn QPS theo payload giống nhau trên cổng Google: KHÔNG tính strike RPD, KHÔNG khóa key
                                with self._key_lock:
                                    self._key_qps_counts[(cur_key, cur_model)] = (
                                        self._key_qps_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    self._save_quota_state_unlocked()
                                qps_streak += 1
                                global_qps_hits += 1
                                qps_keys_this_round.add(cur_key)
                                qps_backoff_step = (qps_streak + qps_pass) if self.backoff_max >= 2.0 else global_qps_hits
                                self._schedule_payload_qps_backoff(payload_sig, qps_backoff_step, model=cur_model)
                                record["action"] = "backoff_payload_qps"
                                record["qps_retry"] = qps_streak
                                if qps_pass > 0:
                                    record["qps_recovery_round"] = qps_pass
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                if not getattr(self, "hop_key_on_transient", True):
                                    # Chế độ không nhảy key khi 429 QPS: ở lại đúng key hiện tại sau backoff, tối đa 2 lần rồi trượt model
                                    tried_this_round.discard(cur_key)
                                    if qps_streak >= 2:
                                        skip_model = True
                                    continue
                                if qps_streak >= 3:
                                    # Khi bật ưu tiên dùng hết model chính (vd gemini-4-hydrogen) và vẫn còn key chưa thử
                                    # trong vòng này, KHÔNG nhảy xuống model thấp hơn chỉ vì 3 lần 429 QPS tạm thời;
                                    # nhưng chặn tối đa primary_qps_cap lần/vòng (tính cả khi QPS xen kẽ nhiều lỗi nền BG429)
                                    # để tránh quét cạn hàng chục key trong một cơn bão QPS.
                                    primary_qps_cap = max(6, min(8, len(self._api_keys)))
                                    combined_qps_bg = qps_streak + (len(bg_overload_keys_this_round) if len(self._api_keys) > 6 else 0)
                                    if (
                                        combined_qps_bg < primary_qps_cap
                                        and self._is_prioritized_primary_model(cur_model, step)
                                        and self._has_untried_available_key(cur_model, tried_this_round)
                                    ):
                                        continue
                                    skip_model = True
                                continue
                            if _is_regional_rpm_429(err_lower):
                                if _is_zero_quota_limit_token(err_lower):
                                    # Project bị Google đặt hạn mức vùng = 0 (Warned/Restricted):
                                    # khóa ngay toàn bộ model của key trong chu kỳ hiện tại để tránh gửi lặp vô ích.
                                    with self._key_lock:
                                        self._key_regional_rpm_counts[(cur_key, cur_model)] = (
                                            self._key_regional_rpm_counts.get((cur_key, cur_model), 0) + 1
                                        )
                                        self._quarantine_zero_quota_key_unlocked(cur_key, cur_model, err_str)
                                        if self.backoff_max >= 2.0:
                                            t_zq_gap = _g().time.time() + 1.5
                                            if t_zq_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_zq_gap
                                        self._save_quota_state_unlocked()
                                    record["action"] = "mark_exhausted_rpd"
                                    record["rate_limit_kind"] = "zero_quota_regional"
                                    _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    if self._anti_sweep_tripped:
                                        raise LLMAntiSweepError(self._anti_sweep_reason)
                                    if _hit_storm_cap():
                                        skip_model = True
                                        break
                                    continue
                                # Giới hạn RPM theo vùng tạm thời ('Request limit per minute for a region', KHÔNG phải quota=0):
                                # KHÔNG đánh dấu _exhausted và KHÔNG tăng _idle_429_strikes.
                                # Không xóa qps_streak khi xen kẽ QPS + regional để tránh quét lặp vô hạn quá ngưỡng QPS.
                                saw_regional_hit = True
                                regional_rpm_keys_this_round.add(cur_key)
                                with self._key_lock:
                                    self._key_regional_rpm_counts[(cur_key, cur_model)] = (
                                        self._key_regional_rpm_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    self._record_zero_regional_and_cooldown_unlocked(cur_key, cur_model, err_lower)
                                    self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                    if self.backoff_max >= 2.0:
                                        t_rg_gap = _g().time.time() + 1.5
                                        if t_rg_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_rg_gap
                                    self._save_quota_state_unlocked()
                                record["action"] = "cooldown_regional_rpm"
                                record["rate_limit_kind"] = "regional_rpm"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if _is_transient_processing_429(err_lower):
                                # Trong chế độ background=True, Google trả về thông điệp chung
                                # 'RESOURCE_EXHAUSTED: There was a problem processing your request' cho cả khi
                                # key đã hết RPD ngày (20/20) lẫn quá tải xử lý nền tạm thời.
                                # Vì vậy phải đặt cooldown theo cặp (key, model) và đếm strike 429:
                                # đủ 3 lần liên tiếp không thành công xen giữa sẽ khóa (key, model) trong chu kỳ ngày.
                                # Giữ nguyên qps_streak nếu vừa xen kẽ 429 QPS để thoát xoáy QPS+BG429 đúng hạn mức.
                                bg_overload_keys_this_round.add(cur_key)
                                if (_g().time.time() - t0) < 4.0:
                                    self._touch_payload_gap_after_failure(payload_sig)
                                with self._key_lock:
                                    self._key_bg_429_counts[(cur_key, cur_model)] = (
                                        self._key_bg_429_counts.get((cur_key, cur_model), 0) + 1
                                    )
                                    prev_strikes = self._idle_429_strikes.get((cur_key, cur_model), 0)
                                    strikes = prev_strikes + 1
                                    self._idle_429_strikes[(cur_key, cur_model)] = strikes
                                    exhausted_now = strikes >= 3
                                    if exhausted_now:
                                        self._check_and_reset_cycle()
                                        self._exhausted.add((cur_key, cur_model))
                                        self._exhausted_meta[(cur_key, cur_model)] = {
                                            "reason": "429_bg_3x",
                                            "error": err_str[:500],
                                            "at": datetime.now().isoformat(timespec="seconds"),
                                        }
                                        self._idle_429_strikes.pop((cur_key, cur_model), None)
                                    else:
                                        if _g()._COOLDOWN_S > 0:
                                            if self.backoff_max > 0.5:
                                                cd_s = max(_g()._COOLDOWN_S, 180.0 if strikes == 1 else 300.0)
                                            else:
                                                cd_s = max(_g()._COOLDOWN_S, 65.0)
                                        else:
                                            cd_s = _g()._COOLDOWN_S
                                        self._set_cooldown(cur_key, cd_s, model=cur_model, reason="bg_overload")
                                    self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                    self._save_quota_state_unlocked()
                                record["action"] = "mark_exhausted_rpd" if exhausted_now else "cooldown_bg_overload"
                                record["rate_limit_kind"] = "bg_processing_429"
                                record["strikes_429"] = strikes
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            qps_streak = 0
                            self._touch_payload_gap_after_failure(payload_sig)
                            is_zero_quota_limit = (not _is_regional_rpm_429(err_lower)) and _is_zero_quota_limit_token(err_lower)
                            is_explicit_daily_quota = is_zero_quota_limit or any(tok in err_lower for tok in (
                                "per day", "per_day", "perday", "requests per day", "requestsperday",
                                "tokensperday", "daily", "rpd", "limit: 0",
                            ))
                            is_explicit_rpm_quota = (not is_zero_quota_limit) and any(tok in err_lower for tok in (
                                "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                                "tokensperminute", "rpm", "tpm",
                            ))
                            # Lỗi 429 hết RPD ngày (vd: "limit: 20 requests per day on Free Tier", "daily", "rpd",
                            # "limit: 0", hoặc 'quota_limit_value': '0') -> khóa NGAY cặp (key, model) ở lần đầu tiên
                            # trong chu kỳ ngày (đến 15:00 VN), tuyệt đối không chờ 3 lần và không gọi lại.
                            # Chỉ các lỗi 429 tạm thời (RPM/TPM hoặc project quota chung) mới đặt cooldown >= 65s và đếm 3 lần.
                            with self._key_lock:
                                prev_strikes = self._idle_429_strikes.get((cur_key, cur_model), 0)
                                strikes = max(3, prev_strikes + 1) if is_zero_quota_limit else (prev_strikes + 1)
                                exhausted_now = bool(is_explicit_daily_quota or strikes >= 3)
                                if exhausted_now:
                                    self._check_and_reset_cycle()
                                    self._exhausted.add((cur_key, cur_model))
                                    reason_code = (
                                        "429_daily"
                                        if is_explicit_daily_quota
                                        else ("429_rpm_3x" if is_explicit_rpm_quota else "429_project_3x")
                                    )
                                    self._exhausted_meta[(cur_key, cur_model)] = {
                                        "reason": reason_code,
                                        "error": err_str[:500],
                                        "at": datetime.now().isoformat(timespec="seconds"),
                                    }
                                    self._idle_429_strikes.pop((cur_key, cur_model), None)
                                    self._pair_cooldown.pop((cur_key, cur_model), None)
                                    self._pair_cooldown_reason.pop((cur_key, cur_model), None)
                                else:
                                    cd_s = (
                                        max(_g()._COOLDOWN_S, 65.0)
                                        if (
                                            (_g()._COOLDOWN_S > 0 and is_explicit_rpm_quota)
                                            or (_g()._COOLDOWN_S >= 1.0)
                                        )
                                        else _g()._COOLDOWN_S
                                    )
                                    cd_reason = "rpm" if is_explicit_rpm_quota else "project"
                                    self._set_cooldown(cur_key, cd_s, model=cur_model, reason=cd_reason)
                                    self._idle_429_strikes[(cur_key, cur_model)] = strikes
                                self._advance_sticky_cursor_past_unlocked(cur_key, cur_model)
                                self._save_quota_state_unlocked()
                            if exhausted_now:
                                record["action"] = "mark_exhausted_rpd"
                            elif is_explicit_rpm_quota:
                                record["action"] = "cooldown_rpm"
                            else:
                                record["action"] = "cooldown_project_quota"
                            record["strikes_429"] = strikes
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        qps_streak = 0
                        perm_kind = _classify_permanent_key_error(err_lower, st_code)
                        if perm_kind is not None:
                            # Key lỗi xác thực / bị suspended -> loại khỏi mọi model & lưu disabled_keys.json vĩnh viễn qua reset 15:00 VN
                            self._quarantine_disabled_key(cur_key, perm_kind, st_code, err_str)
                            if self.backoff_max >= 2.0:
                                with self._key_lock:
                                    t_inv_gap = _g().time.time() + 1.5
                                    if t_inv_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                        self._payload_next_ts[payload_sig] = t_inv_gap
                            record["action"] = "invalid_key"
                            record["disabled_kind"] = perm_kind
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if self._anti_sweep_tripped:
                                raise LLMAntiSweepError(self._anti_sweep_reason)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        if (_g().time.time() - api_call_t0) < 4.0:
                            self._touch_payload_gap_after_failure(payload_sig)
                        if st_code == 404:
                            record["action"] = "model_not_found"
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            _hit_storm_cap()
                            skip_model = True
                            continue
                        if _is_timeout_error(exc, err_lower, st_code):
                            self._evict_client(cur_key)
                            timeouts_on_model += 1
                            dur_s = round(_g().time.time() - api_call_t0, 2)
                            is_server_504 = _is_server_deadline_exceeded(exc, err_lower, st_code)
                            record["timeout_retry"] = timeouts_on_model

                            is_primary_priority = self._is_prioritized_primary_model(cur_model, step)
                            untried_keys_left = self._has_untried_available_key(cur_model, tried_this_round)

                            if is_primary_priority:
                                # Ưu tiên dùng hết RPD model chính trước: KHÔNG đóng băng cả model (_model_outage_until)
                                # và KHÔNG trượt model sau 1-2 lần timeout khi vẫn còn key khả dụng chưa thử.
                                hit_long_wall = False
                                reached_retry_limit = not untried_keys_left
                                hit_timeout_outage = False
                            else:
                                # Chỉ xem 504 deadline_exceeded từ cổng Google hoặc tường timeout nền streaming
                                # (hết trần 900s / kẹt queued quá 300s) là đụng tường thời gian;
                                # không cắt model vì dur_s >= 480s ở timeout polling thường khi chưa đạt max_timeouts_per_model.
                                is_bg_stream_timeout = bool(
                                    used_bg
                                    and used_stream
                                    and (
                                        "remained queued" in err_lower
                                        or "background stream timed out" in err_lower
                                        or is_server_504
                                    )
                                )
                                hit_long_wall = bool(
                                    is_bg_stream_timeout
                                    or (
                                        is_server_504
                                        and (used_bg or dur_s >= 300.0 or (call_timeout is not None and call_timeout >= 540.0))
                                    )
                                )
                                reached_retry_limit = bool(
                                    self.max_timeouts_per_model and timeouts_on_model >= self.max_timeouts_per_model
                                )
                                hit_timeout_outage = False
                                if self.backoff_max > 0.5:
                                    with self._key_lock:
                                        now_to = _g().time.time()
                                        already_in_outage = self._model_outage_until.get(cur_model, 0.0) > now_to
                                        outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                                        is_stale_pre_outage = bool(
                                            outage_set_at > 0.0 and api_call_t0 < outage_set_at - 1e-6
                                        )
                                        has_outage_fb = self._has_non_outage_fallback_unlocked(
                                            cur_model, now_to, models_chain=downstream_models, owner_token=probe_token
                                        )
                                        is_light_step = bool(
                                            step in self.slow_step_threshold_s
                                            and self.slow_step_cooldown_s > 0.0
                                            and not self._is_prioritized_primary_model(cur_model, step)
                                        )
                                        latest_slow_set_at = (
                                            max(
                                                (
                                                    self._step_slow_model_set_at.get((cur_model, s), 0.0)
                                                    for s in self.slow_step_threshold_s
                                                ),
                                                default=0.0,
                                            )
                                            if is_light_step
                                            else 0.0
                                        )
                                        is_stale_pre_slow = bool(
                                            latest_slow_set_at > 0.0 and api_call_t0 < latest_slow_set_at - 1e-6
                                        )
                                        is_half_open_slow = bool(
                                            is_light_step
                                            and not is_stale_pre_slow
                                            and cur_model in self._step_slow_recovering
                                            and self._step_slow_model_until.get((cur_model, step), 0.0) <= now_to
                                        )
                                        is_slow_light_timeout = bool(
                                            is_light_step
                                            and (
                                                dur_s >= self.slow_step_threshold_s[step]
                                                or is_half_open_slow
                                                or is_server_504
                                                or (call_timeout is not None and dur_s >= call_timeout * 0.8)
                                            )
                                        )
                                        if already_in_outage:
                                            # Model đã đang trong chu kỳ outage hiện hành -> KHÔNG đếm lặp
                                            # để leo thang strikes từ cùng một đợt lỗi đồng thời.
                                            if is_slow_light_timeout:
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=False)
                                            if has_outage_fb:
                                                hit_timeout_outage = True
                                        elif is_stale_pre_outage:
                                            # Luồng cũ khởi chạy TRƯỚC mốc outage gần nhất trả timeout muộn sau khi outage hết hạn:
                                            # không coi là probe half-open thất bại để tránh mở lại/leo thang mạch ngắt oan.
                                            if is_slow_light_timeout:
                                                self._mark_model_slow_steps_unlocked(
                                                    cur_model, now_to, escalate=not is_stale_pre_slow
                                                )
                                                if self._has_fast_healthy_fallback_unlocked(
                                                    cur_model,
                                                    step,
                                                    now_to,
                                                    models_chain=downstream_models,
                                                    owner_token=probe_token,
                                                ):
                                                    hit_timeout_outage = True
                                            if (
                                                not hit_timeout_outage
                                                and self._has_other_outage_probe_unlocked(cur_model, probe_token)
                                                and has_outage_fb
                                            ):
                                                hit_timeout_outage = True
                                        else:
                                            t_streak = self._model_timeout_streak.get(cur_model, 0) + 1
                                            self._model_timeout_streak[cur_model] = t_streak
                                            prev_503_streak = self._model_503_streak.get(cur_model, 0)
                                            if self.backoff_max >= 2.0:
                                                self._model_503_streak[cur_model] = prev_503_streak + 1
                                            is_half_open_outage = bool(
                                                cur_model in self._model_recovering
                                                and self._model_outage_until.get(cur_model, 0.0) <= now_to
                                            )
                                            is_mixed_503_then_long_timeout = bool(
                                                self.backoff_max >= 2.0
                                                and prev_503_streak >= 1
                                                and dur_s >= 30.0
                                                and self.model_timeout_outage_threshold
                                                and has_outage_fb
                                            )
                                            is_dead_stream_timeout = bool(
                                                used_stream
                                                and (
                                                    is_bg_stream_timeout
                                                    or (self.stream_idle_timeout_s is not None and has_outage_fb)
                                                )
                                            )
                                            should_cool = bool(
                                                (is_server_504 and dur_s >= 480.0)
                                                or is_dead_stream_timeout
                                                or (
                                                    self.model_timeout_outage_threshold
                                                    and t_streak >= self.model_timeout_outage_threshold
                                                )
                                                or (
                                                    is_half_open_outage
                                                    and self.model_timeout_outage_threshold
                                                    and has_outage_fb
                                                )
                                                or is_mixed_503_then_long_timeout
                                            )
                                            if should_cool:
                                                if self.model_timeout_outage_cooldown_s > 0.0:
                                                    to_strikes = self._model_timeout_outage_strikes.get(cur_model, 0) + 1
                                                    self._model_timeout_outage_strikes[cur_model] = to_strikes
                                                    eff_to_cd = (
                                                        min(600.0, self.model_timeout_outage_cooldown_s * (2 ** min(to_strikes - 1, 2)))
                                                        if self.backoff_max >= 2.0
                                                        else self.model_timeout_outage_cooldown_s
                                                    )
                                                    self._model_outage_until[cur_model] = max(
                                                        self._model_outage_until.get(cur_model, 0.0),
                                                        now_to + eff_to_cd,
                                                    )
                                                    self._model_outage_set_at[cur_model] = now_to
                                                    self._model_recovering.add(cur_model)
                                                    self._notify_model_outage_unlocked(cur_model)
                                                    self._save_quota_state_unlocked()
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=is_light_step)
                                                self._model_timeout_streak[cur_model] = 0
                                                self._model_503_streak[cur_model] = 0
                                                if has_outage_fb:
                                                    hit_timeout_outage = True
                                            elif is_slow_light_timeout:
                                                # Ngay ở lần timeout thật đầu tiên của bước nhẹ (label/extract),
                                                # lập tức đánh dấu model chậm cho toàn bộ bước nhẹ (KHÔNG chạm abstract).
                                                self._mark_model_slow_steps_unlocked(cur_model, now_to, escalate=True)
                                                if self._has_fast_healthy_fallback_unlocked(
                                                    cur_model,
                                                    step,
                                                    now_to,
                                                    models_chain=downstream_models,
                                                    owner_token=probe_token,
                                                ):
                                                    hit_timeout_outage = True

                            if not getattr(self, "hop_key_on_transient", True):
                                # Chế độ an toàn không nhảy key khi timeout: thử lại trên đúng key hiện tại tối đa max_timeouts_per_model lần rồi hạ model
                                tried_this_round.discard(cur_key)
                                max_to = max(1, int(self.max_timeouts_per_model or 2))
                                if timeouts_on_model >= max_to or hit_long_wall or hit_timeout_outage:
                                    record["action"] = "fallback_timeout"
                                    _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "retry_same_key_timeout"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if hit_long_wall or reached_retry_limit or hit_timeout_outage:
                                record["action"] = "fallback_timeout"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            if not used_bg and self.background_execution != "never" and (call_timeout is None or call_timeout >= 60.0):
                                force_bg_next = True
                            record["action"] = "next_key_timeout"
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        is_conn_err = _is_connection_error(exc, err_lower)
                        if is_conn_err:
                            self._evict_client(cur_key)
                        if is_transient(exc) or st_code is None:
                            # 503 high demand / 5xx (tốn RPD) vs lỗi kết nối cục bộ (0 RPD):
                            # - Với 503 (Google AI Studio vẫn tính vào RPD): trượt NGAY sau 1 lần gọi & mở mạch hạ nhiệt leo thang (180s->360s->720s->900s).
                            # - Với ConnectionError cục bộ (0 RPD): không đóng băng cả model 3 phút, chỉ retry nhẹ trên socket mới.
                            transient_on_model += 1
                            record["transient_retry"] = transient_on_model
                            is_primary_priority = self._is_prioritized_primary_model(cur_model, step)
                            untried_keys_left = self._has_untried_available_key(cur_model, tried_this_round)
                            is_503_err = _is_503_overload_error(exc, err_lower, st_code)
                            counts_for_503_outage = (not is_conn_err) and (
                                is_503_err or st_code in (500, 502) or _error_consumes_rpd(err_str, st_code)
                            )
                            hit_outage_breaker = False
                            tripped_outage_now = False
                            outage_cd_logged = 0.0
                            outage_strikes_logged = 0
                            if self.backoff_max > 0.5:
                                raw_tr = max(0.0, self.backoff_base * (1.5 ** min(max(0, transient_on_model - 1), 3)))
                                tr_jitter = random.uniform(0.05, min(0.6, self.backoff_max * 0.25))
                                tr_wait = min(self.backoff_max, raw_tr + tr_jitter)
                                with self._key_lock:
                                    now_tr = _g().time.time()
                                    if self.backoff_max >= 2.0:
                                        pair_tr = (payload_sig, cur_model)
                                        if now_tr + tr_wait > self._payload_model_next_ts.get(pair_tr, 0.0):
                                            self._payload_model_next_ts[pair_tr] = now_tr + tr_wait
                                    elif now_tr + tr_wait > self._payload_next_ts.get(payload_sig, 0.0):
                                        self._payload_next_ts[payload_sig] = now_tr + tr_wait
                                    if (not is_primary_priority) and counts_for_503_outage:
                                        tr_dur = now_tr - api_call_t0
                                        already_in_outage = self._model_outage_until.get(cur_model, 0.0) > now_tr
                                        outage_set_at = self._model_outage_set_at.get(cur_model, 0.0)
                                        is_stale_pre_outage = bool(
                                            outage_set_at > 0.0 and api_call_t0 < outage_set_at - 1e-6
                                        )
                                        has_outage_fb = self._has_non_outage_fallback_unlocked(
                                            cur_model, now_tr, models_chain=downstream_models, owner_token=probe_token
                                        )
                                        if already_in_outage:
                                            # Model đã đang hạ nhiệt outage -> KHÔNG cộng lặp strikes và KHÔNG retry lặp trên model đang outage.
                                            tripped_outage_now = True
                                            if has_outage_fb:
                                                hit_outage_breaker = True
                                        elif is_stale_pre_outage:
                                            # Luồng cũ bắt đầu TRƯỚC mốc outage vừa trả 503 muộn sau khi cooldown hết:
                                            # không coi là probe half-open thất bại để tránh leo thang mạch ngắt oan.
                                            if (
                                                self._has_other_outage_probe_unlocked(cur_model, probe_token)
                                                and has_outage_fb
                                            ):
                                                hit_outage_breaker = True
                                        else:
                                            streak = self._model_503_streak.get(cur_model, 0) + 1
                                            is_half_open_outage = bool(
                                                cur_model in self._model_recovering
                                                and self._model_outage_until.get(cur_model, 0.0) <= now_tr
                                            )
                                            # 1) Probe thăm dò half-open (_model_recovering) lỗi 503 đầu tiên, hoặc
                                            # 2) Một lỗi 503 treo rất lâu (>= 30s)
                                            # -> LUÔN mở lại/kích hoạt mạch ngắt ngay lập tức (kể cả khi các model sau cũng đang outage).
                                            if self.model_outage_threshold and (
                                                is_half_open_outage
                                                or (self.backoff_max >= 2.0 and tr_dur >= 30.0)
                                            ):
                                                streak = max(streak, self.model_outage_threshold)
                                            self._model_503_streak[cur_model] = streak
                                            if self.model_outage_threshold and streak >= self.model_outage_threshold:
                                                if self.model_outage_cooldown_s > 0.0:
                                                    o_strikes = self._model_outage_strikes.get(cur_model, 0) + 1
                                                    self._model_outage_strikes[cur_model] = o_strikes
                                                    eff_outage_cd = self._compute_503_outage_cooldown_s(o_strikes)
                                                    self._model_outage_until[cur_model] = max(
                                                        self._model_outage_until.get(cur_model, 0.0),
                                                        now_tr + eff_outage_cd,
                                                    )
                                                    self._model_outage_set_at[cur_model] = now_tr
                                                    self._model_recovering.add(cur_model)
                                                    self._notify_model_outage_unlocked(cur_model)
                                                    self._save_quota_state_unlocked()
                                                    outage_cd_logged = eff_outage_cd
                                                    outage_strikes_logged = o_strikes
                                                self._model_503_streak[cur_model] = 0
                                                self._model_timeout_streak[cur_model] = 0
                                                tripped_outage_now = True
                                                if has_outage_fb:
                                                    hit_outage_breaker = True
                            if outage_cd_logged > 0.0:
                                record["outage_cooldown_s"] = round(outage_cd_logged, 1)
                                record["outage_strikes"] = outage_strikes_logged
                            eff_503_cap = (
                                max(
                                    max(1, int(self.max_503_retries_per_model or 1)),
                                    int(self.model_outage_threshold or 0),
                                )
                                if (self.backoff_max > 0.5 and is_503_err and not is_primary_priority)
                                else 0
                            )
                            if not getattr(self, "hop_key_on_transient", True):
                                # Chế độ an toàn không nhảy key khi 503/tạm thời: giữ nguyên key hiện tại;
                                # với 503 (tốn RPD) và mạch ngắt bật: trượt ngay sau 1 lần gọi (eff_503_cap=1 / tripped_outage_now)
                                # thay vì đốt 2-3 lần RPD trên cùng model.
                                tried_this_round.discard(cur_key)
                                base_same_cap = max(1, int(self.max_retries or 2))
                                max_tr_same = min(base_same_cap, eff_503_cap) if eff_503_cap > 0 else base_same_cap
                                if hit_outage_breaker or tripped_outage_now or transient_on_model >= max_tr_same:
                                    if self.backoff_max >= 2.0:
                                        with self._key_lock:
                                            t_fb_gap = _g().time.time() + 1.5
                                            if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_fb_gap
                                    record["action"] = (
                                        "fallback_model_outage"
                                        if (hit_outage_breaker or tripped_outage_now)
                                        else "fallback_transient"
                                    )
                                    _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "retry_same_key"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if is_primary_priority:
                                # Ưu tiên chất lượng: thử hết TẤT CẢ các key khả dụng trên model chính (vd gemini-4-hydrogen)
                                # trước khi tạm chuyển xuống model non-lite kế tiếp (3.8-flash / 3.6-flash);
                                # KHÔNG đóng băng model chính trong _model_outage_until.
                                # Nếu pool chỉ còn rất ít key (< max_transient_per_model), vẫn cho phép thử thêm vòng theo max_rounds_per_model
                                # thay vì bỏ cuộc ngay sau 1-2 lần 503 thoáng qua.
                                if not untried_keys_left and self.max_transient_per_model and transient_on_model >= self.max_transient_per_model:
                                    if self.backoff_max >= 2.0:
                                        with self._key_lock:
                                            t_fb_gap = _g().time.time() + 1.5
                                            if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                                self._payload_next_ts[payload_sig] = t_fb_gap
                                    record["action"] = "fallback_transient"
                                    _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                    _hit_storm_cap()
                                    skip_model = True
                                    continue
                                record["action"] = "next_key"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                if _hit_storm_cap():
                                    skip_model = True
                                    break
                                continue
                            if hit_outage_breaker or tripped_outage_now:
                                if self.backoff_max >= 2.0:
                                    with self._key_lock:
                                        t_fb_gap = _g().time.time() + 1.5
                                        if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_fb_gap
                                record["action"] = "fallback_model_outage"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            eff_tr_limit = (
                                min(self.max_transient_per_model, eff_503_cap)
                                if (self.max_transient_per_model and eff_503_cap > 0)
                                else (eff_503_cap if eff_503_cap > 0 else self.max_transient_per_model)
                            )
                            if eff_tr_limit and transient_on_model >= eff_tr_limit:
                                if self.backoff_max >= 2.0:
                                    with self._key_lock:
                                        t_fb_gap = _g().time.time() + 1.5
                                        if t_fb_gap > self._payload_next_ts.get(payload_sig, 0.0):
                                            self._payload_next_ts[payload_sig] = t_fb_gap
                                record["action"] = "fallback_transient"
                                _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                                _hit_storm_cap()
                                skip_model = True
                                continue
                            record["action"] = "next_key"
                            _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                            if _hit_storm_cap():
                                skip_model = True
                                break
                            continue
                        # Lỗi không thể thử lại (vd 400) -> sẽ lặp lại trên mọi key, chuyển sang model kế tiếp
                        record["action"] = "next_model"
                        _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
                        _hit_storm_cap()
                        skip_model = True

                self._release_probe_leases(held_probes)

            self._release_probe_leases(held_probes)
            if hit_error_cap:
                break

            # Nếu lượt vừa rồi đang khóa nhóm *-lite (reserve_lite_until_non_lite_exhausted) và
            # toàn bộ các model non-lite vừa cạn RPD trong chính lượt gọi này -> mở khóa ngay nhóm *-lite!
            if lite_reserved_this_pass:
                with self._key_lock:
                    _, still_lite_reserved = self._effective_step_chain_unlocked(step)
                if not still_lite_reserved and any(
                    self._has_available_key(m) for m in step_chain if _is_lite_model(m)
                ):
                    continue

            # Nếu có model còn key nhưng vừa bị bỏ qua vì định tuyến (outage/slow/probe_busy/cooled)
            # trong khi toàn bộ model đứng sau lại cạn key giữa chừng (chưa gửi được lượt nào hoặc
            # không còn model nào khác có key), tuyệt đối không báo nhầm "tất cả API key đều đã hết RPD"
            # mà quét bù lại đúng các model khả dụng đã bị bỏ qua — TRỪ KHI mọi model còn lại đang hạ nhiệt bão 503.
            post_all_out = False
            post_out_wait = 0.0
            post_out_models: list[str] = []
            post_out_probe_busy = False
            if self.backoff_max > 0.5:
                with self._key_lock:
                    post_all_out, post_out_wait, post_out_models, post_out_probe_busy = _inspect_all_outage_unlocked(
                        active_chain, _g().time.time()
                    )

            last_exc_is_503 = bool(
                last_exc is not None
                and _is_503_overload_error(last_exc, str(last_exc).lower(), _status_of(last_exc))
            )
            if (
                skipped_routing_models
                and not saw_regional_cooldown_skip
                and routing_fallback_passes < max(2, len(active_chain))
            ):
                skipped_set = set(skipped_routing_models)
                skipped_with_keys = [m for m in skipped_routing_models if self._has_available_key(m)]
                other_avail = any(
                    self._has_available_key(m) for m in ordered_models if m not in skipped_set
                )
                # Không quét bù đâm ngược vào model đang hạ nhiệt 503 trừ khi model đứng sau vừa cạn key thật (429/401/403)
                block_sweep_by_outage = bool(
                    post_all_out and (last_exc is None or last_exc_is_503 or other_avail)
                )
                if skipped_with_keys and not block_sweep_by_outage and (last_exc is None or not other_avail):
                    routing_fallback_passes += 1
                    forced_models_override = skipped_with_keys
                    forced_allow_routing_skip = False
                    continue

            if post_all_out:
                if (
                    not strict_model
                    and self.allow_lite_on_all_non_lite_outage
                    and lite_reserved_this_pass
                    and not tried_lite_outage_fallback
                ):
                    with self._key_lock:
                        now_lite_chk = _g().time.time()
                        has_healthy_lite = any(
                            _is_lite_model(m)
                            and self._model_outage_until.get(m, 0.0) <= now_lite_chk
                            and any((k, m) not in self._exhausted for k in self._api_keys)
                            for m in step_chain
                        )
                    if has_healthy_lite:
                        continue
                if (
                    not strict_model
                    and self.all_outage_inline_wait_s > 0.0
                    and post_out_wait <= self.all_outage_inline_wait_s
                    and all_outage_waited < (2 if post_out_probe_busy else 1)
                ):
                    all_outage_waited += 1
                    sleep_with_cancel(post_out_wait + 0.1, cancel_ev)
                    continue
                raise _format_outage_error(post_out_models, post_out_wait)

            # Nếu kết thúc 1 vòng chuỗi model mà lỗi cuối là 429 QPS tạm thời và vẫn còn key khả dụng,
            # không bỏ cuộc dừng file ngay mà tiếp tục vòng phục hồi QPS sau khi hạ nhiệt cổng chung.
            can_recover_qps = (
                qps_pass < eff_qps_recovery_rounds
                and global_qps_hits > 0
                and (self.backoff_max < 2.0 or global_qps_hits < 16)
                and last_exc is not None
                and _is_payload_qps_429(str(last_exc).lower())
                and any(self._has_available_key(m) for m in active_chain)
            )
            if can_recover_qps:
                qps_pass += 1
                check_not_cancelled(cancel_ev)
                if self.backoff_max >= 2.0:
                    rec_wait = (
                        min(max(self.qps_global_cooldown_s, 15.0), max(12.0, 12.0 * qps_pass))
                        + random.uniform(1.0, 3.0)
                    )
                else:
                    rec_wait = min(self.backoff_max, max(0.15, self.qps_global_cooldown_s))
                with self._key_lock:
                    now_rec = _g().time.time()
                    rec_target = now_rec + rec_wait
                    g_rec_target = now_rec + min(rec_wait, 10.0) if self.backoff_max >= 2.0 else rec_target
                    if g_rec_target > self._global_qps_next_ts:
                        self._global_qps_next_ts = g_rec_target
                    if rec_target > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = rec_target
                    if rec_target > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = rec_target
                    for m_rec_qps in active_chain:
                        pair_q = (payload_sig, m_rec_qps)
                        if rec_target > self._payload_model_next_ts.get(pair_q, 0.0):
                            self._payload_model_next_ts[pair_q] = rec_target
                        if rec_target > self._payload_model_penalty_ts.get(pair_q, 0.0):
                            self._payload_model_penalty_ts[pair_q] = rec_target
                sleep_with_cancel(rec_wait, cancel_ev)
                continue

            is_reg_exc = (
                last_exc is not None
                and _is_regional_rpm_429(str(last_exc).lower())
                and not _is_zero_quota_limit_token(str(last_exc).lower())
            )
            if is_reg_exc:
                saw_regional_hit = True
            can_recover_regional = (
                regional_passes_used < max_regional_recovery
                and (is_reg_exc or saw_regional_cooldown_skip)
                and any(self._has_available_key(m) for m in active_chain)
            )
            if can_recover_regional:
                check_not_cancelled(cancel_ev)
                with self._key_lock:
                    now_rec = _g().time.time()
                    earliest_reg: float | None = None
                    earliest_other_strike: float | None = None
                    earliest_any: float | None = None
                    for m_rec in active_chain:
                        for k_rec in self._api_keys:
                            if (k_rec, m_rec) in self._exhausted:
                                continue
                            rts = self._earliest_ready_ts_unlocked(k_rec, m_rec, now_rec)
                            if earliest_any is None or rts < earliest_any:
                                earliest_any = rts
                            cd_ts = self._get_cooldown_ts_unlocked(k_rec, m_rec)
                            cd_reason = self._get_cooldown_reason_unlocked(k_rec, m_rec)
                            if cd_ts > now_rec and cd_reason == "regional_rpm":
                                if earliest_reg is None or rts < earliest_reg:
                                    earliest_reg = rts
                            elif cd_ts > now_rec or self._idle_429_strikes.get((k_rec, m_rec), 0) > 0:
                                if earliest_other_strike is None or rts < earliest_other_strike:
                                    earliest_other_strike = rts

                    wake_non_regional = (
                        earliest_reg is not None
                        and earliest_other_strike is not None
                        and earliest_other_strike < earliest_reg - 1.0
                        and non_reg_passes_used < max_non_reg_recovery
                    )
                    if wake_non_regional:
                        non_reg_passes_used += 1
                        target_ready = earliest_other_strike
                    else:
                        regional_passes_used += 1
                        target_ready = earliest_reg if earliest_reg is not None else earliest_any
                    cd_wait = (
                        max(0.0, (target_ready - now_rec) + 0.05)
                        if (target_ready is not None and target_ready > now_rec)
                        else 0.0
                    )
                base_wait = max(0.0, min(self.backoff_max, self.backoff_base))
                sleep_with_cancel(max(base_wait, cd_wait), cancel_ev)
                continue
            break

        with self._key_lock:
            now_err = _g().time.time()
            diag_chain = active_chain if active_chain else step_chain
            has_regional_cd_remaining = any(
                (k_err, m_err) not in self._exhausted
                and self._get_cooldown_reason_unlocked(k_err, m_err) == "regional_rpm"
                and self._get_cooldown_ts_unlocked(k_err, m_err) > now_err
                for m_err in diag_chain
                for k_err in self._api_keys
            )
            has_bg_cd_remaining = any(
                (k_err, m_err) not in self._exhausted
                and self._get_cooldown_reason_unlocked(k_err, m_err) == "bg_overload"
                and self._get_cooldown_ts_unlocked(k_err, m_err) > now_err
                for m_err in diag_chain
                for k_err in self._api_keys
            )
            has_any_avail = any(
                (k_err, m_err) not in self._exhausted
                for m_err in diag_chain
                for k_err in self._api_keys
            )

        if last_exc is None:
            if saw_regional_cooldown_skip or has_regional_cd_remaining:
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) hiện đang trong thời gian hạ nhiệt "
                        f"do giới hạn RPM theo vùng 'Request limit per minute for a region' trên tất cả API key khả dụng "
                        f"— đã khóa cứng model nên không tự chuyển sang model khác. Hãy đợi qua cửa sổ 60s hoặc chọn model khác."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Mọi API key khả dụng trên các model ({', '.join(diag_chain)}) "
                    f"đều đang trong thời gian hạ nhiệt do giới hạn RPM theo vùng 'Request limit per minute for a region' "
                    f"— đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác."
                )
            if has_bg_cd_remaining:
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đang tạm hạ nhiệt sau lỗi 429 xử lý nền "
                        f"trên tất cả API key khả dụng — đã khóa cứng model nên không tự chuyển sang model khác."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Mọi API key khả dụng trên các model ({', '.join(diag_chain)}) "
                    f"đều đang tạm hạ nhiệt sau lỗi 429 xử lý nền (nghi hết RPD hoặc quá tải nền); hãy đợi vài phút rồi thử lại hoặc kiểm tra bảng RPD."
                )
            if not has_any_avail:
                with self._key_lock:
                    reasons_in_chain = [
                        (self._exhausted_meta.get((k_err, m_err)) or {}).get("reason")
                        for m_err in diag_chain
                        for k_err in self._api_keys
                    ]
                has_manual_blk = any(r in ("manual_key", "manual_pair") for r in reasons_in_chain)
                all_manual_or_dis = bool(reasons_in_chain) and all(
                    r in ("manual_key", "manual_pair", "invalid_key") for r in reasons_in_chain
                )
                if has_manual_blk and all_manual_or_dis:
                    if strict_model:
                        raise LLMError(
                            f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) không có API key khả dụng "
                            f"(tất cả {len(self._api_keys)} key đều đang bị khóa thủ công hoặc vô hiệu hóa) — "
                            f"đã khóa cứng model nên không tự chuyển sang model khác. Hãy mở khóa trong bảng RPD hoặc chọn model khác."
                        )
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Tất cả {len(self._api_keys)} API key trên các model "
                        f"({', '.join(diag_chain)}) đều đang bị khóa thủ công hoặc vô hiệu hóa — không key nào được phép gọi Google API. "
                        f"Hãy mở khóa trong bảng RPD nếu muốn tiếp tục."
                    )
                if strict_model:
                    raise LLMError(
                        f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đã hết hạn mức RPD "
                        f"trên tất cả {len(self._api_keys)} API key — đã khóa cứng model nên không tự chuyển sang model khác. "
                        f"Hãy chọn model khác (hoặc chuyển về 'Tự động') hay chờ tới 15:00 giờ VN (reset hạn mức)."
                    )
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Tất cả {len(self._api_keys)} API key đều đã hết RPD (429) hoặc liên tục quá tải (503) "
                    f"trên mọi model ({', '.join(diag_chain)}). Vui lòng thử lại sau hoặc chờ tới 15:00 giờ VN (reset hạn mức)."
                )
            if strict_model:
                raise LLMError(
                    f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({strict_model}) đang tạm quá tải (503) hoặc tạm nghỉ "
                    f"— đã khóa cứng model nên không tự chuyển sang model khác. Hãy chọn model khác hoặc thử lại sau."
                )
            lite_note = (
                " (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
                if lite_reserved_this_pass
                else ""
            )
            raise LLMError(
                f"Gọi Gemini thất bại ở bước {step}: Các model ({', '.join(diag_chain)}) đang tạm quá tải (503) hoặc tạm nghỉ; "
                f"vui lòng thử lại sau.{lite_note}"
            )
        msg = _redact(f"{type(last_exc).__name__}: {last_exc}", self._api_keys)
        st = _status_of(last_exc)
        perm_kind_final = _classify_permanent_key_error(msg.lower(), st)
        hint = ""
        if perm_kind_final in ("suspended_sa", "suspended_project"):
            hint = (
                " (API key / Service account hoặc Project Google Cloud đã bị Google vô hiệu hóa/tạm ngưng; "
                "đã tự cách ly vĩnh viễn khỏi pool — vui lòng kiểm tra AI Studio / xóa key chết khỏi api_keys.txt)"
            )
        elif st in (401, 403) or perm_kind_final == "invalid_key":
            hint = " (kiểm tra GEMINI_API_KEY và quyền truy cập model)"
        elif st == 402:
            hint = " (Hết số dư tiền nạp trước trên Google AI Studio; vui lòng nạp thêm tiền tại https://ai.studio/projects hoặc https://ai.google.dev/gemini-api/docs/billing#prepay)"
        elif st == 404:
            step_primary = step_chain[0] if step_chain else self.model
            hint = f" (model '{step_primary}' không tồn tại hoặc tài khoản chưa được dùng; đổi gemini.model trong config.yaml)"
        elif (
            st == 429
            or _is_regional_rpm_429(msg.lower())
            or _is_payload_qps_429(msg.lower())
        ):
            low_msg = msg.lower()
            is_zero_q_msg = (not _is_regional_rpm_429(low_msg)) and _is_zero_quota_limit_token(low_msg)
            is_daily_msg = is_zero_q_msg or any(tok in low_msg for tok in (
                "per day", "per_day", "perday", "requests per day", "requestsperday",
                "tokensperday", "daily", "rpd", "limit: 0",
            ))
            is_rpm_msg = (not is_zero_q_msg) and (not is_daily_msg) and any(tok in low_msg for tok in (
                "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                "tokensperminute", "rpm", "tpm",
            ))
            if _is_payload_qps_429(low_msg):
                hint = " (Google đang giới hạn QPS do nội dung prompt giống nhau được gửi liên tiếp; hãy đợi vài giây rồi thử lại — RPD các key KHÔNG bị khóa)"
            elif _is_regional_rpm_429(low_msg):
                if _is_zero_quota_limit_token(low_msg):
                    hint = (
                        " (project của API key đang bị Google đặt quota vùng = 0 / nghi Warned hoặc Restricted; "
                        "đã tự khóa key trong chu kỳ — hãy xóa key khỏi api_keys.txt hoặc kiểm tra AI Studio)"
                    )
                else:
                    hint = " (Google đang giới hạn RPM theo vùng 'Request limit per minute for a region' trên các key đã thử — đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác)"
            elif _is_transient_processing_429(low_msg):
                hint = " (Google trả lỗi 429 khi xử lý tác vụ chạy nền 'There was a problem processing your request' — thường do key đã hết RPD ngày hoặc hệ thống nền đang quá tải; đủ 3 lần liên tiếp key sẽ tự động khóa đến 15:00 giờ VN)"
            elif has_any_avail and (saw_regional_cooldown_skip or has_regional_cd_remaining or saw_regional_hit):
                hint = " (Google đang giới hạn RPM theo vùng 'Request limit per minute for a region' trên các key còn lại — đây KHÔNG phải hết RPD ngày; hãy đợi qua cửa sổ 60s hoặc dùng key/region khác)"
            elif has_any_avail and is_rpm_msg:
                hint = (
                    f" (Google đang giới hạn tốc độ theo phút RPM/TPM tạm thời trên các key đã thử cho model '{strict_model}' "
                    "— vẫn còn API key khả dụng, KHÔNG phải hết RPD ngày; hãy thử lại sau ít giây)"
                    if strict_model
                    else " (Google đang giới hạn tốc độ theo phút RPM/TPM tạm thời trên các key đã thử "
                    "— vẫn còn API key khả dụng, KHÔNG phải hết RPD ngày; hãy thử lại sau ít giây)"
                )
            elif has_any_avail and hit_error_cap:
                hint = (
                    f" (vẫn còn API key khả dụng cho model '{strict_model}' chưa thử trong lượt này; hãy thử lại để tiếp tục sang key kế tiếp)"
                    if strict_model
                    else " (vẫn còn API key / model khả dụng chưa thử hết trong lượt này; hãy thử lại để tiếp tục sang key kế tiếp)"
                )
            else:
                if strict_model:
                    hint = (
                        f" (mọi key đều đã hết RPD cho model '{strict_model}'; "
                        "hãy chọn model khác, chuyển về 'Tự động', hoặc chờ tới 15:00 giờ VN)"
                    )
                else:
                    hint = " (mọi key đều đã hết RPD trên mọi model; chờ tới 15:00 giờ VN (reset hạn mức) hoặc thêm key mới)"
        elif _is_timeout_error(last_exc, msg.lower(), st):
            hint = (
                " (mọi model đã thử đều vượt quá thời gian chờ phản hồi hoặc gặp giới hạn 504 từ Google; "
                "hãy kiểm tra kết nối mạng, giữ background_execution: auto hoặc thử lại sau khi máy chủ bớt nghẽn)"
            )
        if strict_model:
            hint = f"{hint} (đã khóa cứng model '{strict_model}' theo lựa chọn của bạn nên không tự chuyển sang model khác)"
        elif lite_reserved_this_pass and has_any_avail:
            hint = f"{hint} (đang giữ chế độ không hạ xuống nhóm *-lite khi các model non-lite vẫn còn hạn mức RPD)"
        if hit_error_cap:
            hint = f"{hint} (đã dừng sớm sau {storm_errors} lỗi thử lại theo giới hạn max_errors_per_call)"
        raise LLMError(f"Gọi Gemini thất bại ở bước {step}: {msg}{hint}")
