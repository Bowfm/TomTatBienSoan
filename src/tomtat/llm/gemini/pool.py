"""Quản lý pool API key, con trỏ sticky, pacing RPM/QPS toàn cục và cooldown cho GeminiClient."""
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


class _MirrorCooldownDict(dict):
    """Dict tương thích ngược cho `_key_cooldown`: giữ API `.get()`/`.clear()`/`.pop()` cũ nhưng đồng bộ sạch với `_pair_cooldown`."""

    def __init__(self, owner: "GeminiClient"):
        super().__init__()
        self._owner = owner

    def __setitem__(self, key: str, value: float) -> None:
        self._owner._legacy_key_cooldown_keys.add(key)
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        self._owner._legacy_key_cooldown_keys.discard(key)
        self._owner._key_cooldown_reason.pop(key, None)
        for pair in [p for p in self._owner._pair_cooldown if p[0] == key]:
            self._owner._pair_cooldown.pop(pair, None)
            self._owner._pair_cooldown_reason.pop(pair, None)
        super().__delitem__(key)

    def pop(self, key: str, *args):
        self._owner._legacy_key_cooldown_keys.discard(key)
        self._owner._key_cooldown_reason.pop(key, None)
        for pair in [p for p in self._owner._pair_cooldown if p[0] == key]:
            self._owner._pair_cooldown.pop(pair, None)
            self._owner._pair_cooldown_reason.pop(pair, None)
        return super().pop(key, *args)

    def clear(self) -> None:
        self._owner._legacy_key_cooldown_keys.clear()
        self._owner._key_cooldown_reason.clear()
        self._owner._pair_cooldown.clear()
        self._owner._pair_cooldown_reason.clear()
        super().clear()

class _GeminiPoolMixin:

    def _record_request(self, key: str, model: str | None = None, *, count_rpd: bool = True) -> None:
        """Ghi nhận request vào bộ đếm RPM sliding window và bộ đếm RPD trong ngày (thread-safe)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            now = _g().time.time()
            self._rpm_tracker.setdefault(key, []).append(now)
            if model:
                self._model_rpm_tracker.setdefault((key, model), []).append(now)
                min_interval = _g().get_model_min_interval_s(model, self.cfg)
                cur_allowed = self._next_allowed_ts.get((key, model), 0.0)
                if now + min_interval > cur_allowed:
                    self._next_allowed_ts[(key, model)] = now + min_interval
                if count_rpd:
                    self._increment_rpd_unlocked(model, key, category="ok")

    def _effective_rpd_stop_limit(self, model: str) -> int:
        """Trả về ngưỡng dừng mềm RPD OK cho một model (rpd_limit - rpd_soft_cap_margin, tối thiểu 1)."""
        rpd_lim = get_model_rpd_per_key(model, self.cfg)
        if rpd_lim <= 0:
            return 0
        margins = getattr(self, "rpd_soft_cap_margin", None) or {}
        if model in margins:
            margin = max(0, int(margins[model]))
        elif _is_lite_model(model):
            margin = max(0, int(margins.get("default_lite", 0)))
        else:
            margin = max(0, int(margins.get("default_non_lite", 0)))
        return max(1, rpd_lim - margin)

    def _increment_rpd_unlocked(
        self, model: str, key: str | None = None, *, category: str = "ok", count: int = 1
    ) -> None:
        """Tăng bộ đếm RPD (gọi bên trong _key_lock).

        Không tự ý khóa (key, model) vào _exhausted chỉ theo bộ đếm cục bộ vì các lỗi 503/Timeout
        có thể không bị Google AI Studio trừ RPD hoặc giới hạn thực tế của key có thể khác cấu hình.
        Chỉ Google 429 (đủ 3 lần), 401/403 hoặc đạt ngưỡng mềm local_ok_rpd (khi bật stop_at_local_ok_rpd) mới đưa (key, model) vào _exhausted.
        """
        inc = max(1, int(count or 1))
        self._rpd_counts[model] = self._rpd_counts.get(model, 0) + inc
        if key:
            pair = (key, model)
            used_on_key = self._key_rpd_counts.get(pair, 0) + inc
            self._key_rpd_counts[pair] = used_on_key
            if category == "ok":
                ok_used = self._key_ok_counts.get(pair, 0) + inc
                self._key_ok_counts[pair] = ok_used
                if getattr(self, "stop_at_local_ok_rpd", False):
                    rpd_lim = get_model_rpd_per_key(model, self.cfg)
                    soft_lim = self._effective_rpd_stop_limit(model)
                    if soft_lim > 0 and ok_used >= soft_lim and pair not in self._exhausted:
                        self._exhausted.add(pair)
                        cap_note = f"{ok_used}/{rpd_lim} RPD OK (ngưỡng mềm {soft_lim})" if soft_lim < rpd_lim else f"{ok_used}/{rpd_lim} RPD OK"
                        self._exhausted_meta[pair] = {
                            "reason": "local_ok_rpd",
                            "error": f"Đã đạt đủ {cap_note} trong chu kỳ",
                            "at": datetime.now().isoformat(timespec="seconds"),
                        }
                        self._idle_429_strikes.pop(pair, None)
                        self._key_zero_regional_streak.pop(pair, None)
                        self._clear_cooldown_unlocked(key, model=model)
                        self._advance_sticky_cursor_past_unlocked(key, model)
            else:
                self._key_transient_counts[pair] = self._key_transient_counts.get(pair, 0) + inc
        self._save_quota_state_unlocked()

    def _increment_rpd(
        self, model: str, key: str | None = None, *, category: str = "ok", count: int = 1
    ) -> None:
        """Tăng bộ đếm RPD khi request đã tiêu tốn lượt gọi trên Google Gemini (kể cả 200 OK, 503, Timeout, JSON lỗi)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            self._increment_rpd_unlocked(model, key, category=category, count=count)

    def _record_extra_hops(self, key: str | None, model: str, extra_hops: int) -> None:
        """Ghi nhận các hop bổ sung vào bộ đếm RPM/pacing nếu SDK chạy nhiều hop trong 1 lần gọi."""
        extras = max(0, int(extra_hops or 0))
        if not key or extras <= 0:
            return
        with self._key_lock:
            now = _g().time.time()
            min_iv = _g().get_model_min_interval_s(model, self.cfg)
            for _ in range(extras):
                self._rpm_tracker.setdefault(key, []).append(now)
                self._model_rpm_tracker.setdefault((key, model), []).append(now)
            if min_iv > 0:
                self._next_allowed_ts[(key, model)] = max(
                    self._next_allowed_ts.get((key, model), 0.0),
                    now + min_iv,
                )
            self._save_quota_state_unlocked()

    def _reserve_specific_key_wait(self, key: str, model: str) -> tuple[float, float]:
        """Đặt chỗ trước slot RPM cho một cặp (key, model) cụ thể (dùng cho probe hoặc continuation hop)."""
        with self._key_lock:
            self._check_and_reset_cycle()
            now = _g().time.time()
            ready_ts = self._earliest_ready_ts_unlocked(key, model, now)
            scheduled_ts = max(now, ready_ts)
            wait_s = max(0.0, scheduled_ts - now)
            min_interval = _g().get_model_min_interval_s(model, self.cfg)
            self._rpm_tracker.setdefault(key, []).append(scheduled_ts)
            self._model_rpm_tracker.setdefault((key, model), []).append(scheduled_ts)
            if min_interval > 0:
                self._next_allowed_ts[(key, model)] = max(
                    self._next_allowed_ts.get((key, model), 0.0),
                    scheduled_ts + min_interval,
                )
            self._save_quota_state_unlocked()
            return wait_s, scheduled_ts

    def _rpm_count(self, key: str, model: str | None = None) -> int:
        """Đếm request của key (hoặc cặp key, model) trong 60s gần nhất, dọn entry cũ. Gọi bên trong _key_lock."""
        cutoff = _g().time.time() - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S)
        if model is not None:
            pair = (key, model)
            if pair in self._model_rpm_tracker:
                self._model_rpm_tracker[pair] = [t for t in self._model_rpm_tracker[pair] if t > cutoff]
                return len(self._model_rpm_tracker[pair])
            return 0
        if key in self._rpm_tracker:
            self._rpm_tracker[key] = [t for t in self._rpm_tracker[key] if t > cutoff]
            return len(self._rpm_tracker[key])
        return 0

    def _get_cooldown_ts_unlocked(self, key: str, model: str) -> float:
        """Lấy mốc hết cooldown của cặp (key, model), có dự phòng cooldown toàn key legacy."""
        pair_cd = self._pair_cooldown.get((key, model), 0.0)
        key_cd = dict.get(self._key_cooldown, key, 0.0) if key in self._legacy_key_cooldown_keys else 0.0
        return max(pair_cd, key_cd)

    def _clear_cooldown_unlocked(self, key: str, model: str | None = None) -> int:
        """Xóa cooldown theo (key, model) hoặc toàn bộ key và đồng bộ lại mirror `_key_cooldown`."""
        removed = 0
        if model is None:
            for pair in [p for p in self._pair_cooldown if p[0] == key]:
                self._pair_cooldown.pop(pair, None)
                self._pair_cooldown_reason.pop(pair, None)
                removed += 1
            if key in self._legacy_key_cooldown_keys:
                self._legacy_key_cooldown_keys.discard(key)
                removed = max(removed, 1)
            self._key_cooldown_reason.pop(key, None)
            if dict.pop(self._key_cooldown, key, None) is not None:
                removed = max(removed, 1)
            return removed
        pair = (key, model)
        if self._pair_cooldown.pop(pair, None) is not None:
            removed = 1
        self._pair_cooldown_reason.pop(pair, None)
        now = _g().time.time()
        rem_max = max(
            (ts for (pk, _), ts in self._pair_cooldown.items() if pk == key and ts > now),
            default=0.0,
        )
        if key in self._legacy_key_cooldown_keys:
            rem_max = max(rem_max, dict.get(self._key_cooldown, key, 0.0))
        if rem_max > now:
            dict.__setitem__(self._key_cooldown, key, rem_max)
        else:
            dict.pop(self._key_cooldown, key, None)
        return removed

    def _earliest_ready_ts_unlocked(self, key: str, model: str, now: float) -> float:
        """Tính thời điểm sớm nhất mà cặp (key, model) được phép gọi request tiếp theo (đảm bảo không vượt RPM và cách nhau >= min_interval_s)."""
        min_interval = _g().get_model_min_interval_s(model, self.cfg)
        rpm_limit = _g().get_model_rpm_per_key(model, self.cfg)
        ready = max(
            now,
            self._get_cooldown_ts_unlocked(key, model),
            self._next_allowed_ts.get((key, model), 0.0),
        )
        # Kiểm tra cửa sổ trượt 60s (+ đệm an toàn _RPM_WINDOW_SAFETY_S chống lệch đồng hồ & trễ mạng) của (key, model)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        pair = (key, model)
        cutoff = now - eff_window
        hist = sorted(t for t in self._model_rpm_tracker.get(pair, []) if t > cutoff)
        self._model_rpm_tracker[pair] = hist
        if len(hist) >= rpm_limit:
            # Phải chờ cho tới khi request cũ thứ (len - rpm_limit) trôi qua trọn cửa sổ an toàn
            oldest_blocking = hist[len(hist) - rpm_limit]
            ready = max(ready, oldest_blocking + eff_window)
        if hist and min_interval > 0:
            ready = max(ready, hist[-1] + min_interval)
        return ready

    def _should_skip_cooled_model_unlocked(
        self,
        cur_model: str,
        downstream_models: list[str],
        skip: set[str] | None,
        now: float,
    ) -> bool:
        """Trả True nếu mọi key còn lại trên `cur_model` đều đang kẹt cooldown (> 1s) trong khi model dự phòng sẵn sàng sớm hơn."""
        if not downstream_models:
            return False
        cands = [
            k for k in self._api_keys
            if (k, cur_model) not in self._exhausted and (not skip or k not in skip)
        ]
        if not cands:
            return False
        if not all(self._get_cooldown_ts_unlocked(k, cur_model) > now for k in cands):
            return False
        cur_earliest = min(self._earliest_ready_ts_unlocked(k, cur_model, now) for k in cands)
        if cur_earliest - now <= 1.0:
            return False
        for fb_m in downstream_models:
            for k in self._api_keys:
                if (k, fb_m) in self._exhausted:
                    continue
                fb_rts = self._earliest_ready_ts_unlocked(k, fb_m, now)
                if fb_rts <= now + 1.0 or fb_rts < cur_earliest - 1.0:
                    return True
        return False

    def _get_cooldown_reason_unlocked(self, key: str, model: str) -> str:
        """Lấy nguyên nhân cooldown của cặp (key, model) hoặc toàn key legacy (gọi trong `_key_lock`)."""
        reason = self._pair_cooldown_reason.get((key, model), "")
        if not reason and key in self._legacy_key_cooldown_keys:
            reason = self._key_cooldown_reason.get(key, "")
        return reason

    def _all_remaining_keys_in_regional_cooldown_unlocked(
        self,
        cur_model: str,
        ordered_models: list[str],
        model_idx: int,
        skip: set[str] | None,
        now: float,
    ) -> bool:
        """Trả True nếu mọi key khả dụng còn lại trên `cur_model` đều đang cooldown sâu do RPM vùng (> 15s)
        hoặc một model ưu tiên đứng trước trong chuỗi sẽ sẵn sàng sớm hơn/cùng lúc, tránh ngủ lặp theo từng model."""
        cands = [
            k for k in self._api_keys
            if (k, cur_model) not in self._exhausted and (not skip or k not in skip)
        ]
        if not cands:
            return False
        for k in cands:
            if self._get_cooldown_ts_unlocked(k, cur_model) <= now + 1.0:
                return False
            if self._get_cooldown_reason_unlocked(k, cur_model) != "regional_rpm":
                return False
        cur_earliest = min(self._earliest_ready_ts_unlocked(k, cur_model, now) for k in cands)
        if cur_earliest - now > 15.0:
            return True
        for prev_m in ordered_models[:model_idx]:
            for k in self._api_keys:
                if (k, prev_m) in self._exhausted:
                    continue
                if self._earliest_ready_ts_unlocked(k, prev_m, now) <= cur_earliest + 1.0:
                    return True
        return False

    def _set_cooldown(
        self,
        key: str,
        duration_s: float | None = None,
        *,
        model: str | None = None,
        reason: str = "",
    ) -> None:
        """Đặt cooldown cho cặp (key, model) (hoặc toàn key khi model=None) sau khi bị 429."""
        cd = _g()._COOLDOWN_S if duration_s is None else duration_s
        if cd > 0:
            until = _g().time.time() + cd
            if model is not None:
                pair = (key, model)
                self._pair_cooldown[pair] = max(self._pair_cooldown.get(pair, 0.0), until)
                if reason:
                    self._pair_cooldown_reason[pair] = reason
                dict.__setitem__(
                    self._key_cooldown,
                    key,
                    max(dict.get(self._key_cooldown, key, 0.0), until),
                )
            else:
                self._legacy_key_cooldown_keys.add(key)
                dict.__setitem__(
                    self._key_cooldown,
                    key,
                    max(dict.get(self._key_cooldown, key, 0.0), until),
                )
                if reason:
                    self._key_cooldown_reason[key] = reason

    def _next_key_client(self) -> tuple[str, any]:
        with self._key_lock:
            k = self._api_keys[self._key_index % len(self._api_keys)]
            self._key_index += 1
            return k, self._get_or_create_client(k)

    def _is_suspected_zero_regional_unlocked(self, key: str, model: str) -> bool:
        """Trả True nếu cặp (key, model) đang có chuỗi lỗi quota_limit_value=0 theo vùng mà chưa có lượt OK."""
        pair = (key, model)
        return (
            self._key_ok_counts.get(pair, 0) == 0
            and self._key_zero_regional_streak.get(pair, 0) >= 1
        )

    def _advance_sticky_cursor_past_unlocked(self, key: str, model: str) -> None:
        """Ở chế độ sticky, tiến con trỏ của `model` sang key kế tiếp sau `key` khi key vừa bị khóa/hạ nhiệt 429."""
        if getattr(self, "key_selection_strategy", "round_robin") != "sticky":
            return
        n = len(self._api_keys)
        if n <= 1:
            return
        try:
            idx = self._api_keys.index(key)
        except ValueError:
            return
        if self._model_cursor.get(model, 0) % n == idx:
            self._model_cursor[model] = (idx + 1) % n

    def _acquire_paced_key_client_with_ts(
        self, model: str, skip: set[str] | None = None
    ) -> tuple[str | None, any, float, float]:
        """Chọn API key TUẦN TỰ cho `model`: ưu tiên key khỏe sẵn sàng ngay từ con trỏ model,
        đẩy các key nghi quota_limit_value=0 vùng xuống sau key khỏe, nếu mọi key còn lại
        đều đang chờ RPM/cooldown thì chọn key sẵn sàng sớm nhất.

        - Bỏ qua các cặp (key, model) đã hết RPD và các key trong `skip` (đã thử trong vòng hiện tại).
        - Đặt chỗ (reserve) thời điểm gọi để mỗi (key, model) không bao giờ vượt RPM / min_interval_s.
        - Khởi tạo genai.Client() bên ngoài `_key_lock` để không chặn luồng khác và không ăn vào cửa sổ pacing.
        Trả về (key, client, wait_seconds, scheduled_ts); nếu không còn key phù hợp, trả về (None, None, 0.0, 0.0).
        """
        with self._key_lock:
            self._check_and_reset_cycle()
            n = len(self._api_keys)
            if n == 0:
                return None, None, 0.0, 0.0
            now = _g().time.time()
            is_sticky = getattr(self, "key_selection_strategy", "round_robin") == "sticky"
            start = self._model_cursor.get(model, 0) % n
            chosen_idx: int | None = None
            chosen_ready_ts: float = 0.0
            suspect_ready_idx: int | None = None
            suspect_wait_idx: int | None = None
            suspect_wait_ts: float = 0.0

            for off in range(n):
                idx = (start + off) % n
                cand = self._api_keys[idx]
                if (cand, model) in self._exhausted:
                    continue
                if skip and cand in skip:
                    continue
                ready_ts = self._earliest_ready_ts_unlocked(cand, model, now)
                is_zero_suspect = self._is_suspected_zero_regional_unlocked(cand, model)
                if is_zero_suspect:
                    if ready_ts <= now:
                        if suspect_ready_idx is None:
                            suspect_ready_idx = idx
                    elif suspect_wait_idx is None or ready_ts < suspect_wait_ts:
                        suspect_wait_idx = idx
                        suspect_wait_ts = ready_ts
                    continue
                if is_sticky:
                    # Chế độ Sticky-Key: bám chặt key khỏe đầu tiên (kể cả phải chờ min_interval_s)
                    # từ con trỏ model hiện tại; nhưng nếu key đang trong thời gian hạ nhiệt phạt 429
                    # (`cd_ts > now`) thì tạm xếp dự phòng và ưu tiên key khỏe kế tiếp không bị cooldown.
                    cd_ts = self._get_cooldown_ts_unlocked(cand, model)
                    if cd_ts <= now:
                        chosen_idx = idx
                        chosen_ready_ts = max(now, ready_ts)
                        break
                    if chosen_idx is None or ready_ts < chosen_ready_ts:
                        chosen_idx = idx
                        chosen_ready_ts = ready_ts
                    continue
                if ready_ts <= now:
                    chosen_idx = idx
                    chosen_ready_ts = now
                    break
                if chosen_idx is None or ready_ts < chosen_ready_ts:
                    chosen_idx = idx
                    chosen_ready_ts = ready_ts

            if chosen_idx is None:
                if suspect_ready_idx is not None:
                    chosen_idx = suspect_ready_idx
                    chosen_ready_ts = now
                elif suspect_wait_idx is not None:
                    chosen_idx = suspect_wait_idx
                    chosen_ready_ts = suspect_wait_ts
            elif (
                chosen_ready_ts > now + 20.0
                and suspect_ready_idx is not None
                and self._key_zero_regional_streak.get((self._api_keys[suspect_ready_idx], model), 0) < 3
            ):
                # Chỉ fallback sang key nghi 0 quota vùng khi streak < 3 và key khỏe phải chờ > 20s
                chosen_idx = suspect_ready_idx
                chosen_ready_ts = now

            if chosen_idx is None:
                return None, None, 0.0, 0.0

            k = self._api_keys[chosen_idx]
            # Chế độ sticky giữ nguyên con trỏ ở key đang bám; chế độ round_robin tiến sang key kế tiếp
            self._model_cursor[model] = chosen_idx if is_sticky else ((chosen_idx + 1) % n)

            min_interval = _g().get_model_min_interval_s(model, self.cfg)
            scheduled_ts = max(now, chosen_ready_ts)
            wait_s = max(0.0, scheduled_ts - now)

            # Đặt chỗ trước (pre-reserve) timestamp để không bao giờ vượt RPM của (key, model)
            self._rpm_tracker.setdefault(k, []).append(scheduled_ts)
            self._model_rpm_tracker.setdefault((k, model), []).append(scheduled_ts)
            if min_interval > 0:
                self._next_allowed_ts[(k, model)] = max(
                    self._next_allowed_ts.get((k, model), 0.0),
                    scheduled_ts + min_interval,
                )
            self._save_quota_state_unlocked()
            need_init = k not in self._clients

        sdk_client = self._get_or_create_client(k)
        if need_init and wait_s == 0.0:
            actual_now = _g().time.time()
            if actual_now > scheduled_ts + 0.02:
                self._update_call_timestamp(k, model, scheduled_ts, actual_now)
                scheduled_ts = actual_now

        return k, sdk_client, wait_s, scheduled_ts

    def _acquire_paced_key_client(
        self, model: str, skip: set[str] | None = None
    ) -> tuple[str | None, any, float]:
        """Wrapper giữ nguyên chữ ký 3-tuple (key, client, wait_seconds)."""
        k, client, wait_s, _ = self._acquire_paced_key_client_with_ts(model, skip=skip)
        return k, client, wait_s

    def _update_call_timestamp_unlocked(
        self, key: str, model: str, reserved_ts: float, actual_ts: float
    ) -> None:
        """Phiên bản không khóa của `_update_call_timestamp` (gọi khi đã giữ `self._key_lock`)."""
        if actual_ts <= reserved_ts:
            return
        for tracker in (
            self._rpm_tracker.get(key),
            self._model_rpm_tracker.get((key, model)),
        ):
            if tracker:
                try:
                    idx = tracker.index(reserved_ts)
                    tracker[idx] = actual_ts
                except ValueError:
                    tracker.append(actual_ts)
                tracker.sort()
        min_interval = _g().get_model_min_interval_s(model, self.cfg)
        if min_interval > 0:
            cur_allowed = self._next_allowed_ts.get((key, model), 0.0)
            if actual_ts + min_interval > cur_allowed:
                self._next_allowed_ts[(key, model)] = actual_ts + min_interval
        self._save_quota_state_unlocked()

    def _update_call_timestamp(self, key: str, model: str, reserved_ts: float, actual_ts: float) -> None:
        """Cập nhật timestamp thực tế khi request bắt đầu chạy (tránh trôi RPM do chờ semaphore/sleep)."""
        if actual_ts <= reserved_ts:
            return
        with self._key_lock:
            self._update_call_timestamp_unlocked(key, model, reserved_ts, actual_ts)

    def _other_rpm_timestamps_unlocked(
        self, key: str, model: str, scheduled_ts: float, now: float
    ) -> list[float]:
        """Lấy danh sách timestamp anh em (loại đúng 1 bản sao `scheduled_ts` của luồng hiện tại) trong cửa sổ hiệu dụng."""
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        cutoff = now - eff_window - 5.0
        raw = sorted(t for t in self._model_rpm_tracker.get((key, model), []) if t > cutoff)
        siblings: list[float] = []
        removed_self = False
        for ts in raw:
            if not removed_self and abs(ts - scheduled_ts) <= 1e-9:
                removed_self = True
                continue
            siblings.append(ts)
        return siblings

    def _sibling_pacing_wait_unlocked(
        self, key: str, model: str, scheduled_ts: float, now: float
    ) -> float:
        """Tính thời gian phải chờ thêm dưới `_key_lock` để tôn trọng `min_interval_s` và `rpm_limit`
        khi có slot anh em trên cùng `(key, model)` đã chạy hoặc đặt chỗ trước/tới hạn."""
        siblings = self._other_rpm_timestamps_unlocked(key, model, scheduled_ts, now)
        if not siblings:
            return 0.0
        # Chỉ xét slot anh em được đặt chỗ trước/cùng lúc với slot hiện tại hoặc đã tới hạn (<= now + 0.02),
        # bảo đảm thứ tự tất định và tránh hai luồng nhảy cóc vô hạn qua đầu nhau.
        blocking = [ts for ts in siblings if ts <= scheduled_ts + 1e-6 or ts <= now + 0.02]
        if not blocking:
            return 0.0
        min_interval = _g().get_model_min_interval_s(model, self.cfg)
        rpm_limit = _g().get_model_rpm_per_key(model, self.cfg)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        tol = min(0.02, min_interval * 0.1) if min_interval > 0 else 0.02
        need_wait = 0.0
        if min_interval > 0:
            latest = blocking[-1]
            if latest + min_interval > now + tol:
                need_wait = max(need_wait, (latest + min_interval) - now)
        if rpm_limit > 0:
            recent = [ts for ts in blocking if ts > now - eff_window]
            if len(recent) >= rpm_limit:
                oldest_blocking = recent[len(recent) - rpm_limit]
                if oldest_blocking + eff_window > now + 0.02:
                    need_wait = max(need_wait, (oldest_blocking + eff_window) - now)
        return need_wait

    def _has_sibling_pacing_conflict_unlocked(
        self, key: str, model: str, scheduled_ts: float, now_pre_call: float
    ) -> bool:
        """Kiểm tra ngay trước lúc gọi API xem có slot anh em nào khiến lượt gọi tại `now_pre_call`
        vi phạm `min_interval_s` hoặc `rpm_limit` hay không (gọi trong `self._key_lock`)."""
        siblings = self._other_rpm_timestamps_unlocked(key, model, scheduled_ts, now_pre_call)
        if not siblings:
            return False
        min_interval = _g().get_model_min_interval_s(model, self.cfg)
        rpm_limit = _g().get_model_rpm_per_key(model, self.cfg)
        eff_window = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S
        tol = min(0.02, min_interval * 0.1) if min_interval > 0 else 0.02
        if min_interval > 0:
            low_bound = now_pre_call - min_interval + tol
            high_bound = now_pre_call + 0.02
            for ts in siblings:
                if low_bound <= ts <= high_bound:
                    return True
        if rpm_limit > 0:
            recent = [ts for ts in siblings if (now_pre_call - eff_window) < ts <= (now_pre_call + 0.02)]
            if len(recent) >= rpm_limit:
                return True
        return False

    def _release_reserved_slot(self, key: str, model: str, reserved_ts: float) -> None:
        """Hoàn trả slot đã đặt chỗ nếu key bị đánh dấu cạn/cooldown trong lúc luồng đang ngủ chờ."""
        with self._key_lock:
            for tracker in (
                self._rpm_tracker.get(key),
                self._model_rpm_tracker.get((key, model)),
            ):
                if tracker:
                    try:
                        tracker.remove(reserved_ts)
                    except ValueError:
                        pass
            min_interval = _g().get_model_min_interval_s(model, self.cfg)
            pair = (key, model)
            if min_interval > 0 and pair in self._next_allowed_ts:
                cur_allowed = self._next_allowed_ts[pair]
                if cur_allowed <= reserved_ts + min_interval + 1e-3:
                    hist = self._model_rpm_tracker.get(pair) or []
                    if not hist:
                        self._next_allowed_ts.pop(pair, None)
                    else:
                        reverted = max(hist) + min_interval
                        if reverted <= _g().time.time():
                            self._next_allowed_ts.pop(pair, None)
                        else:
                            self._next_allowed_ts[pair] = reverted
            self._save_quota_state_unlocked()

    def _has_available_key(self, model: str) -> bool:
        with self._key_lock:
            self._check_and_reset_cycle()
            return any((k, model) not in self._exhausted for k in self._api_keys)

    def _get_available_key_client(self, model: str, *, wait: bool = True) -> tuple[str, any] | tuple[None, None]:
        k, client, wait_s = self._acquire_paced_key_client(model)
        if k is None:
            return None, None
        if wait and wait_s > 0:
            _g().time.sleep(wait_s)
        return k, client

    def _key_label(self, key: str) -> str:
        """Nhãn hiển thị an toàn của API key trong log (chỉ số thứ tự và 4 ký tự cuối)."""
        try:
            idx = self._api_keys.index(key) + 1
        except ValueError:
            idx = 1
        tail = key[-4:] if key and len(key) > 6 else "***"
        return f"Key #{idx} (...{tail})"

    def _reserve_payload_wait(
        self, payload_sig: str, min_wait_s: float = 0.0, *, model: str | None = None
    ) -> float:
        """Giãn nhịp tối thiểu giữa các request có nội dung giống hệt nhau để tránh vượt QPS payload trùng lặp."""
        eff_model = model if model is not None else getattr(self._tls_payload_model, "value", None)
        if isinstance(eff_model, object) and eff_model is _UNSET:
            eff_model = None
        if self.backoff_max >= 2.0:
            min_gap = min(self.backoff_max, max(3.5, self.backoff_base * 1.5))
        elif self.backoff_max > 0.5:
            min_gap = min(self.backoff_max, max(0.05, self.backoff_base * 1.5))
        elif self.backoff_max > 0.1:
            min_gap = min(1.2, self.backoff_max)
        else:
            min_gap = 0.0
        with self._key_lock:
            now = _g().time.time()
            if len(self._payload_next_ts) > 64:
                cutoff = now - 120.0
                self._payload_next_ts = {k: v for k, v in self._payload_next_ts.items() if v > cutoff}
            if len(self._payload_penalty_ts) > 64:
                cutoff = now - 120.0
                self._payload_penalty_ts = {k: v for k, v in self._payload_penalty_ts.items() if v > cutoff}
            if len(self._payload_model_next_ts) > 128:
                cutoff = now - 120.0
                self._payload_model_next_ts = {k: v for k, v in self._payload_model_next_ts.items() if v > cutoff}
            if len(self._payload_model_penalty_ts) > 128:
                cutoff = now - 120.0
                self._payload_model_penalty_ts = {k: v for k, v in self._payload_model_penalty_ts.items() if v > cutoff}
            if eff_model:
                pair = (payload_sig, eff_model)
                p_ready = max(
                    self._payload_next_ts.get(payload_sig, 0.0),
                    self._payload_penalty_ts.get(payload_sig, 0.0),
                    self._payload_model_next_ts.get(pair, 0.0),
                    self._payload_model_penalty_ts.get(pair, 0.0),
                )
            else:
                p_ready = max(
                    self._payload_next_ts.get(payload_sig, 0.0),
                    self._payload_penalty_ts.get(payload_sig, 0.0),
                )
            earliest_start = max(now + max(0.0, min_wait_s), p_ready)
            if min_gap > 0.0 and min_wait_s <= 0.0:
                if eff_model:
                    self._payload_model_next_ts[(payload_sig, eff_model)] = earliest_start + min_gap
                else:
                    self._payload_next_ts[payload_sig] = earliest_start + min_gap
            return max(0.0, earliest_start - now)

    def _reserve_gateway_wait(self, min_wait_s: float = 0.0, *, model: str | None = None) -> float:
        """Giãn nhịp toàn cục giữa các luồng và tôn trọng cooldown cổng API/model khi vừa gặp 429 QPS."""
        if self.backoff_max <= 0.5:
            return 0.0
        eff_model = model if model is not None else getattr(self._tls_payload_model, "value", None)
        if eff_model is _UNSET:
            eff_model = None
        with self._key_lock:
            now = _g().time.time()
            base_ts = now + max(0.0, min_wait_s)
            model_qps_due = self._model_qps_next_ts.get(eff_model, 0.0) if eff_model else 0.0
            earliest = max(base_ts, self._global_qps_next_ts, model_qps_due)
            j_lo, j_hi = getattr(self, "dispatch_jitter_s", (0.0, 0.0))
            dispatch_gap = self.global_min_dispatch_interval_s if len(self._api_keys) > 1 else 0.0
            if dispatch_gap > 0.0:
                cutoff = now - max(10.0, dispatch_gap * 2.0)
                slots = sorted(t for t in self._dispatch_slots if t > cutoff)
                t_cand = earliest
                # Giới hạn jitter tỉ lệ theo dispatch_gap hoặc dùng dispatch_jitter_s tự nhiên khi được cấu hình
                if j_hi > 0.0 and self.backoff_max >= 2.0:
                    jitter_min, jitter_cap = j_lo, j_hi
                else:
                    jitter_cap = min(0.25, max(0.02, dispatch_gap * 0.5))
                    jitter_min = min(0.05, jitter_cap * 0.5)
                for s in slots:
                    if t_cand + dispatch_gap <= s:
                        break
                    if t_cand < s + dispatch_gap:
                        t_cand = s + dispatch_gap + random.uniform(jitter_min, jitter_cap)
                slots.append(t_cand)
                self._dispatch_slots = slots
                earliest = t_cand
            return max(0.0, earliest - now)

    def _schedule_payload_qps_backoff(
        self, payload_sig: str, qps_hits: int, *, model: str | None = None
    ) -> float:
        """Đặt thời gian lùi lũy thừa theo cặp (payload, model), kèm hạ nhiệt model & burst gate ngắn cho luồng khác."""
        if self.backoff_base <= 0:
            qps_backoff = 0.0
        elif self.backoff_max <= 0.5:
            qps_backoff = min(self.backoff_max, self.backoff_base * (2 ** min(max(0, qps_hits - 1), 3)))
        elif self.backoff_max < 2.0:
            raw_exp = self.backoff_base * (2 ** min(max(0, qps_hits), 4))
            qps_backoff = min(self.backoff_max, raw_exp)
        else:
            raw_exp = max(5.0, self.backoff_base * (2 ** min(max(0, qps_hits), 4)))
            qps_backoff = min(35.0, raw_exp) + random.uniform(0.3, 1.2)
        if qps_backoff > 0.0:
            with self._key_lock:
                now = _g().time.time()
                target = now + qps_backoff
                if model and self.backoff_max >= 2.0:
                    pair = (payload_sig, model)
                    if target > self._payload_model_next_ts.get(pair, 0.0):
                        self._payload_model_next_ts[pair] = target
                    if target > self._payload_model_penalty_ts.get(pair, 0.0):
                        self._payload_model_penalty_ts[pair] = target
                    brief_sig = now + min(qps_backoff, 10.0)
                    if brief_sig > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = brief_sig
                    if brief_sig > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = brief_sig
                else:
                    if target > self._payload_next_ts.get(payload_sig, 0.0):
                        self._payload_next_ts[payload_sig] = target
                    if target > self._payload_penalty_ts.get(payload_sig, 0.0):
                        self._payload_penalty_ts[payload_sig] = target
                if self.backoff_max > 0.5 and self.qps_global_cooldown_s > 0.0:
                    if self.backoff_max >= 2.0:
                        # Giữ _global_qps_next_ts ngắn (4-10s) để tránh đóng băng chéo toàn bộ các hồ sơ khác,
                        # còn chính model vừa dính 429 QPS hạ nhiệt dài hơn (tới qps_global_cooldown_s).
                        if self.qps_global_cooldown_s >= 5.0:
                            global_cd = min(
                                self.qps_global_cooldown_s,
                                max(4.0, min(10.0, self.backoff_base * 3.0)),
                            ) + random.uniform(0.2, 0.6)
                        else:
                            global_cd = self.qps_global_cooldown_s
                        if model:
                            model_cd = min(
                                max(self.qps_global_cooldown_s, 15.0),
                                max(8.0, min(self.qps_global_cooldown_s, qps_backoff)),
                            )
                            m_target = now + model_cd
                            if m_target > self._model_qps_next_ts.get(model, 0.0):
                                self._model_qps_next_ts[model] = m_target
                    else:
                        global_cd = min(self.qps_global_cooldown_s, max(4.0, qps_backoff))
                    g_target = now + global_cd
                    if g_target > self._global_qps_next_ts:
                        self._global_qps_next_ts = g_target
        return qps_backoff

    def _touch_payload_gap_after_failure(self, payload_sig: str) -> None:
        """Đảm bảo sau một lượt gọi lỗi (đặc biệt khi background/timeout chạy lâu làm trôi mốc đặt trước),
        lượt thử lại kế tiếp vẫn giữ khoảng giãn nhịp tối thiểu tính từ thời điểm kết thúc lượt lỗi."""
        if self.backoff_max < 2.0:
            return
        min_gap = min(self.backoff_max, max(3.5, self.backoff_base * 1.5)) + random.uniform(0.15, 0.75)
        with self._key_lock:
            now = _g().time.time()
            target = now + min_gap
            if target > self._payload_next_ts.get(payload_sig, 0.0):
                self._payload_next_ts[payload_sig] = target

    def _differentiate_request_payload(
        self,
        step: str,
        system: str,
        prompt: str,
        *,
        cur_model: str,
        key_lbl: str,
        net_try: int,
        attempt: int,
        global_qps_hits: int,
        qps_pass: int = 0,
        log_dir: Path | None = None,
        context: dict | None = None,
    ) -> tuple[str, str]:
        """Giữ nguyên sạch 100% system_instruction và prompt gốc gửi lên Gemini (không xáo trộn hoặc chèn thẻ nhân tạo)."""
        _ = (step, cur_model, key_lbl, net_try, attempt, global_qps_hits, qps_pass, log_dir, context)
        return (system or ""), (prompt or "")
