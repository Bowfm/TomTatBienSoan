"""Mạch ngắt bão 503/timeout outage, theo dõi bước chậm (slow-step) và chọn thứ tự model cho GeminiClient."""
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

from .stream import _UNSET, _is_lite_model


class _GeminiOutageMixin:

    def _is_prioritized_primary_model(self, cur_model: str, step: str | None = None) -> bool:
        """Trả True nếu đang bật ưu tiên dùng cạn RPD model chính (non-lite) và `cur_model` là model đầu chuỗi của bước."""
        if not self.prioritize_primary_model_rpd:
            return False
        if _is_lite_model(cur_model):
            return False
        chain = self.models_chain_for_step(step)
        return bool(chain and cur_model == chain[0])

    def _effective_step_chain_unlocked(self, step: str | None = None) -> tuple[list[str], bool]:
        """Trả về `(active_chain, lite_reserved)` (gọi trong `_key_lock`).

        Khi `reserve_lite_until_non_lite_exhausted=True` và bước có cả model non-lite lẫn *-lite:
        - Nếu ít nhất 1 model non-lite vẫn còn >= 1 API key chưa cạn RPD (`_exhausted`), chỉ trả về
          danh sách các model non-lite (`lite_reserved=True`) — tuyệt đối không hạ xuống *-lite.
        - Khi toàn bộ model non-lite đều cạn RPD (0 key khả dụng), tự động mở khóa nhóm *-lite (`lite_reserved=False`).
        - Với bước chỉ có *-lite (vd `judge`), luôn giữ nguyên chuỗi (`lite_reserved=False`).
        """
        full_chain = self.models_chain_for_step(step)
        if not self.reserve_lite_until_non_lite_exhausted:
            return full_chain, False
        non_lite = [m for m in full_chain if not _is_lite_model(m)]
        lite = [m for m in full_chain if _is_lite_model(m)]
        if not non_lite or not lite:
            return full_chain, False
        has_non_lite_avail = any(
            any((k, m) not in self._exhausted for k in self._api_keys)
            for m in non_lite
        )
        if has_non_lite_avail:
            return non_lite, True
        return full_chain, False

    def _has_untried_available_key(self, model: str, tried: set[str] | None = None) -> bool:
        """Kiểm tra còn API key nào chưa bị khóa RPD và chưa thử trong vòng hiện tại cho `model` hay không."""
        with self._key_lock:
            return any(
                (k, model) not in self._exhausted and (not tried or k not in tried)
                for k in self._api_keys
            )

    def _has_other_outage_probe_unlocked(
        self,
        model: str,
        owner_token: object | None = None,
        *,
        exclude_self_active: bool = False,
    ) -> bool:
        """Trả True nếu `model` đang ở trạng thái half-open sau outage và đã có luồng khác nắm quyền probe."""
        if model not in self._model_recovering:
            return False
        cur_owner = self._model_outage_probe_owner.get(model)
        if cur_owner is not None:
            return cur_owner is not owner_token
        min_other = 2 if exclude_self_active else 1
        return self._active_model_calls.get(model, 0) >= min_other

    def _has_other_slow_probe_unlocked(
        self,
        model: str,
        step: str | None,
        owner_token: object | None = None,
        *,
        exclude_self_active: bool = False,
    ) -> bool:
        """Trả True nếu `model` đang ở trạng thái half-open sau slow_step ở bước nhẹ và đã có luồng khác nắm quyền probe."""
        if (
            not step
            or step not in self.slow_step_threshold_s
            or self._is_prioritized_primary_model(model, step)
            or model not in self._step_slow_recovering
        ):
            return False
        cur_owner = self._step_slow_probe_owner.get(model)
        if cur_owner is not None:
            return cur_owner is not owner_token
        min_other = 2 if exclude_self_active else 1
        # Không để cuộc gọi bước nặng đang chạy (vd abstract) chặn luồng bước nhẹ thăm dò hồi phục slow_step,
        # đồng thời vẫn tương thích ngược với kiểm tra/test chỉ tăng trực tiếp _active_model_calls.
        non_light_active = sum(
            len(starts)
            for (m_act, s_act), starts in self._active_step_calls.items()
            if m_act == model and s_act not in self.slow_step_threshold_s
        )
        light_or_legacy_active = max(0, self._active_model_calls.get(model, 0) - non_light_active)
        return light_or_legacy_active >= min_other

    def _has_non_outage_fallback_unlocked(
        self,
        cur_model: str,
        now: float,
        models_chain: list[str] | None = None,
        *,
        owner_token: object | None = None,
    ) -> bool:
        """Kiểm tra có model dự phòng nào còn key khả dụng, không đang hạ nhiệt bão 503/timeout
        và không bị luồng khác giữ probe half-open không (gọi trong _key_lock)."""
        chain = models_chain if models_chain is not None else self.models_chain
        for m in chain:
            if m == cur_model:
                continue
            if self._model_outage_until.get(m, 0.0) > now:
                continue
            if self._has_other_outage_probe_unlocked(m, owner_token):
                continue
            if any((k, m) not in self._exhausted for k in self._api_keys):
                return True
        return False

    def _mark_model_slow_steps_unlocked(
        self, cur_model: str, now_ts: float, *, escalate: bool = True
    ) -> None:
        """Đẩy model đang chậm sang cuối chuỗi cho toàn bộ bước nhẹ đã cấu hình trong `slow_step_threshold_s`
        (KHÔNG bao giờ hạ cấp `abstract`). Gọi bên trong `_key_lock`."""
        if self.backoff_max <= 0.5 or self.slow_step_cooldown_s <= 0.0 or not self.slow_step_threshold_s:
            return
        eligible_steps = [
            s for s in self.slow_step_threshold_s
            if not self._is_prioritized_primary_model(cur_model, s)
        ]
        if not eligible_steps:
            return
        already_cooling = any(
            self._step_slow_model_until.get((cur_model, s), 0.0) > now_ts
            for s in eligible_steps
        )
        if not already_cooling:
            s_strikes = self._step_slow_strikes.get(cur_model, 0) + 1
            self._step_slow_strikes[cur_model] = s_strikes
        else:
            s_strikes = max(1, self._step_slow_strikes.get(cur_model, 1))
        eff_slow_cd = (
            min(900.0, self.slow_step_cooldown_s * min(s_strikes, 3))
            if (escalate and self.backoff_max >= 2.0)
            else self.slow_step_cooldown_s
        )
        until_ts = now_ts + eff_slow_cd
        for s in eligible_steps:
            pair = (cur_model, s)
            if until_ts > self._step_slow_model_until.get(pair, 0.0):
                self._step_slow_model_until[pair] = until_ts
            self._step_slow_model_set_at[pair] = now_ts
        self._step_slow_recovering.add(cur_model)

    def _has_fast_healthy_fallback_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        models_chain: list[str] | None = None,
        *,
        owner_token: object | None = None,
    ) -> bool:
        """Kiểm tra có model dự phòng còn key, không outage, không đang probe half-open
        và không đang chậm (cooldown hoặc in-flight) ở `step` không (gọi trong `_key_lock`)."""
        chain = models_chain if models_chain is not None else self.models_chain
        for m in chain:
            if m == cur_model:
                continue
            if self._model_outage_until.get(m, 0.0) > now:
                continue
            if self._has_other_outage_probe_unlocked(m, owner_token):
                continue
            if self._step_slow_model_until.get((m, step), 0.0) > now:
                continue
            if self._has_other_slow_probe_unlocked(m, step, owner_token):
                continue
            if self._is_model_inflight_slow_unlocked(m, now):
                continue
            if any((k, m) not in self._exhausted for k in self._api_keys):
                return True
        return False

    def _is_model_inflight_slow_unlocked(self, model: str, now: float) -> bool:
        """Trả True nếu `model` đang có cuộc gọi bước nhẹ in-flight đã treo vượt ngưỡng `slow_step_threshold_s`."""
        if not self.slow_step_threshold_s or self.slow_step_cooldown_s <= 0.0:
            return False
        for s_cfg, thr in self.slow_step_threshold_s.items():
            starts = self._active_step_calls.get((model, s_cfg))
            if starts and any((now - st_ts) >= thr for st_ts in starts):
                return True
        return False

    def _get_outage_wake_event_unlocked(self, model: str) -> threading.Event:
        """Lấy Event dùng để đánh thức các luồng đang chờ RPM nếu `model` đột ngột vào outage bão 503."""
        ev = self._model_outage_events.get(model)
        if ev is None:
            ev = threading.Event()
            self._model_outage_events[model] = ev
        return ev

    def _notify_model_outage_unlocked(self, model: str) -> None:
        """Đánh thức toàn bộ luồng đang ngủ chờ RPM trên `model` khi model vừa vào trạng thái outage."""
        ev = self._model_outage_events.pop(model, None)
        if ev is not None:
            ev.set()

    def _compute_503_outage_cooldown_s(self, o_strikes: int) -> float:
        """Tính thời gian hạ nhiệt leo thang cho bão 503 (mặc định 180s -> 360s -> 720s -> 900s)."""
        base_cd = float(self.model_outage_cooldown_s or 0.0)
        if base_cd <= 0.0:
            return 0.0
        if self.backoff_max < 2.0:
            return base_cd
        explicit_max = float(self.model_outage_max_cooldown_s or 0.0)
        if explicit_max > 0.0:
            # Giữ tương thích với test/caller đặt riêng cooldown <= 90s mà không chỉnh max_cooldown_s (90->180->300)
            if base_cd <= 90.0 and explicit_max == 900.0:
                cap_cd = 300.0
            else:
                cap_cd = max(base_cd, explicit_max)
        else:
            cap_cd = max(300.0, base_cd * 5.0)
        exp_pow = min(max(0, int(o_strikes) - 1), 3)
        return min(cap_cd, base_cd * (2 ** exp_pow))

    def get_earliest_outage_remaining_s(
        self, step: str | None = None, *, model_override: str | None = None
    ) -> float:
        """Trả về số giây còn lại tới mốc model đầu tiên hết hạ nhiệt nếu TOÀN BỘ model khả dụng đang outage (0 nếu có model khỏe)."""
        strict_model = normalize_model_override(model_override) or get_active_model_override()
        with self._key_lock:
            now = _g().time.time()
            if strict_model:
                active_chain, lite_reserved = [strict_model], False
            else:
                active_chain, lite_reserved = self._effective_step_chain_unlocked(step)
            avail = [
                m for m in active_chain
                if any((k, m) not in self._exhausted for k in self._api_keys)
            ]
            if not avail:
                return 0.0
            rems: list[float] = []
            for m in avail:
                if (not strict_model) and self._is_prioritized_primary_model(m, step):
                    return 0.0
                rem = self._model_outage_until.get(m, 0.0) - now
                if rem <= 0.0:
                    return 0.0
                rems.append(rem)
            if (not strict_model) and self.allow_lite_on_all_non_lite_outage and lite_reserved:
                full_chain = self.models_chain_for_step(step)
                has_healthy_lite = any(
                    _is_lite_model(m)
                    and self._model_outage_until.get(m, 0.0) <= now
                    and any((k, m) not in self._exhausted for k in self._api_keys)
                    for m in full_chain
                )
                if has_healthy_lite:
                    return 0.0
            return min(rems) if rems else 0.0

    def _try_enter_model_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        *,
        downstream_models: list[str],
        probe_token: object,
        allow_outage_skip: bool = True,
    ) -> tuple[bool, bool, bool]:
        """Kiểm tra và giành quyền probe half-open một cách nguyên tử trước khi bước vào `cur_model` (gọi trong `_key_lock`).

        Trả về `(skip_model, claimed_outage_probe, claimed_slow_probe)`.
        """
        if self.backoff_max <= 0.5:
            return False, False, False

        self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now}
        expired_slow = [k for k, ts in self._step_slow_model_until.items() if ts <= now]
        for ek in expired_slow:
            self._step_slow_model_until.pop(ek, None)
            self._step_slow_model_set_at.pop(ek, None)

        claimed_outage = False
        claimed_slow = False
        is_primary_prio = self._is_prioritized_primary_model(cur_model, step)
        out_until = 0.0 if is_primary_prio else self._model_outage_until.get(cur_model, 0.0)
        if out_until > now:
            if allow_outage_skip or self._has_non_outage_fallback_unlocked(
                cur_model, now, models_chain=downstream_models, owner_token=probe_token
            ):
                return True, False, False
        elif (not is_primary_prio) and cur_model in self._model_recovering:
            if self._has_other_outage_probe_unlocked(cur_model, probe_token):
                if self._has_non_outage_fallback_unlocked(
                    cur_model, now, models_chain=downstream_models, owner_token=probe_token
                ):
                    return True, False, False
            else:
                self._model_outage_probe_owner[cur_model] = probe_token
                claimed_outage = True

        if (
            step in self.slow_step_threshold_s
            and not self._is_prioritized_primary_model(cur_model, step)
        ):
            slow_until = self._step_slow_model_until.get((cur_model, step), 0.0)
            if slow_until > now or self._is_model_inflight_slow_unlocked(cur_model, now):
                if self._has_fast_healthy_fallback_unlocked(
                    cur_model, step, now, models_chain=downstream_models, owner_token=probe_token
                ):
                    if claimed_outage and self._model_outage_probe_owner.get(cur_model) is probe_token:
                        self._model_outage_probe_owner.pop(cur_model, None)
                    return True, False, False
            elif cur_model in self._step_slow_recovering:
                if self._has_other_slow_probe_unlocked(cur_model, step, probe_token):
                    if self._has_fast_healthy_fallback_unlocked(
                        cur_model, step, now, models_chain=downstream_models, owner_token=probe_token
                    ):
                        if claimed_outage and self._model_outage_probe_owner.get(cur_model) is probe_token:
                            self._model_outage_probe_owner.pop(cur_model, None)
                        return True, False, False
                else:
                    self._step_slow_probe_owner[cur_model] = probe_token
                    claimed_slow = True

        return False, claimed_outage, claimed_slow

    def _evaluate_model_skip_unlocked(
        self,
        cur_model: str,
        step: str,
        now: float,
        *,
        fallback_models: list[str] | None,
        outage_baseline: float = 0.0,
        slow_baseline: float = 0.0,
        owner_token: object | None = None,
        exclude_self_active: bool = False,
        allow_outage_skip: bool = True,
    ) -> tuple[bool, bool]:
        """Kiểm tra dưới `_key_lock` xem `cur_model` có vừa rơi vào outage/probe-busy hoặc
        chậm bước nhẹ (cooldown mới / probe-busy / in-flight vượt ngưỡng) để bỏ qua sang model dự phòng không.

        Trả về `(entered_outage, entered_slow)`.
        """
        if self.backoff_max <= 0.5:
            return False, False
        if self._is_prioritized_primary_model(cur_model, step):
            return False, False

        out_until = self._model_outage_until.get(cur_model, 0.0)
        direct_outage = bool(out_until > outage_baseline and out_until > now)
        other_probe = self._has_other_outage_probe_unlocked(
            cur_model, owner_token, exclude_self_active=exclude_self_active
        )
        entered_outage = bool(
            (direct_outage and allow_outage_skip)
            or (
                (direct_outage or other_probe)
                and self._has_non_outage_fallback_unlocked(
                    cur_model, now, models_chain=fallback_models, owner_token=owner_token
                )
            )
        )
        if entered_outage:
            return True, False

        if (
            not step
            or step not in self.slow_step_threshold_s
            or self._is_prioritized_primary_model(cur_model, step)
        ):
            return False, False

        slow_until = self._step_slow_model_until.get((cur_model, step), 0.0)
        slow_triggered = (
            (slow_until > slow_baseline and slow_until > now)
            or self._has_other_slow_probe_unlocked(
                cur_model, step, owner_token, exclude_self_active=exclude_self_active
            )
            or self._is_model_inflight_slow_unlocked(cur_model, now)
        )
        entered_slow = bool(
            slow_triggered
            and self._has_fast_healthy_fallback_unlocked(
                cur_model, step, now, models_chain=fallback_models, owner_token=owner_token
            )
        )
        return False, entered_slow

    def _unregister_active_call(self, cur_model: str, step: str, active_t0: float) -> None:
        """Giảm bộ đếm cuộc gọi in-flight và gỡ mốc `active_t0` khỏi `_active_step_calls`."""
        active_pair = (cur_model, step)
        with self._key_lock:
            rem_m = self._active_model_calls.get(cur_model, 1) - 1
            if rem_m <= 0:
                self._active_model_calls.pop(cur_model, None)
            else:
                self._active_model_calls[cur_model] = rem_m
            s_list = self._active_step_calls.get(active_pair)
            if s_list:
                try:
                    s_list.remove(active_t0)
                except ValueError:
                    pass
                if not s_list:
                    self._active_step_calls.pop(active_pair, None)

    def _ordered_models_for_call(self, step: str | None = None) -> list[str]:
        """Ưu tiên các model khỏe và nhanh; đẩy model quá chậm ở bước nhẹ (slow_step), model đang có probe hồi phục
        (half-open single-probe gate) và model đang bão 503/timeout xuống cuối.
        Tôn trọng rào chắn `reserve_lite_until_non_lite_exhausted` và `prioritize_primary_model_rpd`."""
        with self._key_lock:
            chain, _ = self._effective_step_chain_unlocked(step)
            if self.backoff_max <= 0.5:
                return list(chain)
            if (
                not self._model_outage_until
                and not self._step_slow_model_until
                and not self._model_recovering
                and not self._step_slow_recovering
                and not self._model_outage_probe_owner
                and not self._step_slow_probe_owner
                and not self._active_step_calls
            ):
                return list(chain)
            now = _g().time.time()
            self._model_outage_until = {m: ts for m, ts in self._model_outage_until.items() if ts > now}
            expired_slow = [k for k, ts in self._step_slow_model_until.items() if ts <= now]
            for ek in expired_slow:
                self._step_slow_model_until.pop(ek, None)
                self._step_slow_model_set_at.pop(ek, None)
            step_is_light = bool(step and step in self.slow_step_threshold_s)
            healthy: list[str] = []
            slow_only: list[str] = []
            outage: list[str] = []
            for m in chain:
                is_prio_m = self._is_prioritized_primary_model(m, step)
                is_outage = (not is_prio_m) and (
                    m in self._model_outage_until
                    or self._has_other_outage_probe_unlocked(m)
                )
                if is_outage:
                    outage.append(m)
                    continue
                is_slow = False
                if step_is_light and not is_prio_m:
                    if (
                        (m, step) in self._step_slow_model_until
                        or self._has_other_slow_probe_unlocked(m, step)
                        or self._is_model_inflight_slow_unlocked(m, now)
                    ):
                        is_slow = True
                if is_slow:
                    slow_only.append(m)
                else:
                    healthy.append(m)
            if not slow_only and not outage:
                return list(chain)
            slow_only.sort(key=lambda m: self._step_slow_model_until.get((m, step), now + 1.0))
            outage.sort(key=lambda m: self._model_outage_until.get(m, now + 1.0))
            return healthy + slow_only + outage

    def _compute_wait_reason_unlocked(
        self,
        key: str,
        model: str,
        payload_sig: str,
        eff_wait_s: float,
        rpm_wait_s: float,
        now: float,
    ) -> str:
        """Phân loại nguyên nhân chờ thực tế trước khi gọi API để ghi log và hiển thị UI chính xác."""
        if eff_wait_s < 0.5:
            return ""
        pair_p = max(
            self._payload_model_penalty_ts.get((payload_sig, model), 0.0),
            self._payload_penalty_ts.get(payload_sig, 0.0),
        )
        if pair_p > now + 0.25 and (pair_p - now) >= max(rpm_wait_s - 0.3, 0.25):
            return "qps_payload"
        qps_gate_due = max(self._global_qps_next_ts, self._model_qps_next_ts.get(model, 0.0))
        if qps_gate_due > now + 0.25 and (qps_gate_due - now) >= max(rpm_wait_s - 0.3, 0.25):
            return "qps_gateway"
        if rpm_wait_s >= 0.4:
            cd_ts = self._get_cooldown_ts_unlocked(key, model)
            if cd_ts > now + 0.25 and (cd_ts - now) >= rpm_wait_s - 0.3:
                return "cooldown"
            return "rpm"
        return "dispatch_stagger"

    def _raise_cancelled_log(
        self,
        record: dict,
        log_dir: Path | None,
        log_path: Path | None,
        t_start: float,
        *,
        in_flight: bool,
        cur_key: str,
        cur_model: str,
        scheduled_ts: float,
    ) -> None:
        if in_flight:
            self._increment_rpd(cur_model, cur_key, category="transient")
        else:
            self._release_reserved_slot(cur_key, cur_model, scheduled_ts)
        record.update(
            in_progress=False,
            phase="done",
            status="cancelled",
            action="cancelled_in_flight" if in_flight else "cancelled_while_waiting",
            duration_s=round(_g().time.time() - t_start, 2),
            error="Đã dừng theo yêu cầu của người dùng.",
        )
        _g().write_log(log_dir, record, self._api_keys, log_path=log_path)
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")

    def _release_probe_leases(self, held_probes: list[tuple[str, object]]) -> None:
        """Giải phóng toàn bộ quyền probe half-open đang giữ bởi luồng hiện tại."""
        if not held_probes:
            return
        with self._key_lock:
            while held_probes:
                m_rel, tok_rel = held_probes.pop()
                if self._model_outage_probe_owner.get(m_rel) is tok_rel:
                    self._model_outage_probe_owner.pop(m_rel, None)
                if self._step_slow_probe_owner.get(m_rel) is tok_rel:
                    self._step_slow_probe_owner.pop(m_rel, None)
