"""Quản lý pool nhiều tài khoản Proxy (endpoint state, cooldown, cách ly và giãn nhịp)."""
from __future__ import annotations

from dataclasses import dataclass, field
import random
import time

from ...config import get_openai_compat_config
from ..base import (
    check_not_cancelled,
    get_active_cancel_event,
    is_judge_all_accounts_context,
    is_judge_backfill_context,
    sleep_with_cancel,
)
from .json_repair import _normalize_reasoning_effort, _strip_model_prefix
from .locks import (
    build_proxy_lock_reason,
    format_remaining_vi,
    format_unlock_at_vi,
    load_proxy_account_locks,
    lock_proxy_account_on_disk,
    normalize_proxy_url,
    unlock_proxy_accounts_on_disk,
)
from .policies import (
    policy_to_status_fields,
)
from .probe import _proxy_label, _proxy_short_tag


_EP_REFUSAL_DEFAULT_COOLDOWN_S = 600.0
_EP_REFUSAL_MAX_COOLDOWN_S = 1800.0
_EP_DOWNGRADE_DEFAULT_COOLDOWN_S = 900.0
_EP_DOWNGRADE_MAX_COOLDOWN_S = 3600.0
_EP_DOWNGRADE_STRIKE_THRESHOLD = 2
_EP_DOWNGRADE_SHORT_COOLDOWN_S = 30.0
_EP_MISSING_REASONING_COOLDOWN_S = 600.0
_EP_POST_FINISH_BREATHER_S = 3.0


@dataclass
class _ProxyEndpointState:
    base_url: str
    label: str
    in_flight: int = 0
    active_stem: str = ""
    active_step: str = ""
    active_model: str = ""
    next_dispatch_ts: float = 0.0
    rate_limited_until: float = 0.0
    disabled_reason: str = ""
    disabled_kind: str = ""
    disabled_at: float = 0.0
    disabled_models: set[str] = field(default_factory=set)
    manual_locked: bool = False
    manual_locked_at: str = ""
    manual_locked_at_epoch: float = 0.0
    manual_unlock_at: str = ""
    manual_unlock_at_epoch: float | None = None
    manual_lock_note: str = ""
    refusal_stems_by_model: dict[str, set[str]] = field(default_factory=dict)
    refusal_streak_by_model: dict[str, int] = field(default_factory=dict)
    refusal_cooldown_until_by_model: dict[str, float] = field(default_factory=dict)
    refusal_cooldown_until_wall_by_model: dict[str, float] = field(default_factory=dict)
    refusal_cooldown_reason_by_model: dict[str, str] = field(default_factory=dict)
    refusal_probe_in_flight_by_model: dict[str, bool] = field(default_factory=dict)
    refusal_cooldown_count_by_model: dict[str, int] = field(default_factory=dict)
    downgrade_streak_by_model: dict[str, int] = field(default_factory=dict)
    downgrade_cooldown_until_by_model: dict[str, float] = field(default_factory=dict)
    downgrade_cooldown_until_wall_by_model: dict[str, float] = field(default_factory=dict)
    downgrade_cooldown_reason_by_model: dict[str, str] = field(default_factory=dict)
    downgrade_probe_in_flight_by_model: dict[str, bool] = field(default_factory=dict)
    downgrade_cooldown_count_by_model: dict[str, int] = field(default_factory=dict)
    missing_reasoning_cooldown_until_by_model: dict[str, float] = field(default_factory=dict)
    missing_reasoning_cooldown_until_wall_by_model: dict[str, float] = field(default_factory=dict)
    missing_reasoning_cooldown_reason_by_model: dict[str, str] = field(default_factory=dict)
    missing_reasoning_probe_in_flight_by_model: dict[str, bool] = field(default_factory=dict)
    missing_reasoning_cooldown_count_by_model: dict[str, int] = field(default_factory=dict)
    policy_role: str = "full"
    policy_label: str = ""
    policy_allowed_steps: list[str] = field(default_factory=list)
    policy_allowed_steps_set: set[str] = field(default_factory=set)
    policy_disabled_models: list[str] = field(default_factory=list)
    policy_disabled_models_norm: set[str] = field(default_factory=set)
    policy_prefer_for_allowed_steps: bool = False
    policy_exclusive_for_allowed_steps: bool = False
    tool40_rejected: bool = False

class _OpenAIProxyPoolMixin:

    def sync_config(self, cfg: dict | None = None) -> None:
        if cfg is not None:
            self.cfg = cfg
        oc = get_openai_compat_config(self.cfg)
        urls = list(oc.get("base_urls") or ([] if not oc.get("base_url") else [oc["base_url"]]))
        self.base_url: str = oc["base_url"]
        self.base_urls: list[str] = urls
        self.api_key: str = oc["api_key"]
        self.model: str = oc["model"]
        self.fallback_models: list[str] = list(oc["fallback_models"])
        self.model_by_step: dict[str, str] = {
            str(k).strip(): str(v).strip()
            for k, v in (oc.get("model_by_step") or {}).items()
            if str(k).strip() and str(v or "").strip()
        }
        self.fallback_models_by_step: dict[str, list[str]] = {
            str(k).strip(): [str(m).strip() for m in v if str(m or "").strip()]
            for k, v in (oc.get("fallback_models_by_step") or {}).items()
            if str(k).strip() and isinstance(v, (list, tuple))
        }
        self.reasoning_effort_map: dict[str, str] = dict(oc.get("reasoning_effort") or {})
        self.reasoning_effort_by_model: dict[str, str | dict[str, str]] = {}
        raw_rem = oc.get("reasoning_effort_by_model")
        if isinstance(raw_rem, dict):
            for mk, mv in raw_rem.items():
                mks = _strip_model_prefix(mk)
                if not mks:
                    continue
                if isinstance(mv, str) and mv.strip():
                    self.reasoning_effort_by_model[mks] = mv.strip().lower()
                elif isinstance(mv, dict):
                    sub = {
                        str(sk).strip(): str(sv).strip().lower()
                        for sk, sv in mv.items()
                        if str(sk).strip() and sv is not None
                    }
                    if sub:
                        self.reasoning_effort_by_model[mks] = sub
        self.timeout_s: float = float(oc["timeout_s"])
        self.min_interval_s: float = float(oc["min_interval_s"])
        self.jitter_s: list[float] = list(oc["jitter_s"])
        self.max_retries: int = int(oc["max_retries"])
        self.max_deadline_retries: int = int(oc.get("max_deadline_retries", 1))
        self.backoff_base: float = float(oc["backoff_base_s"])
        self.backoff_max: float = float(oc["backoff_max_s"])
        self.strict_model: bool = bool(oc["strict_model"])
        self.require_reasoning: bool = bool(oc.get("require_reasoning", False))
        self.fallback_on_transient_errors: bool = bool(oc.get("fallback_on_transient_errors", True))
        self.model_outage_threshold: int = max(0, int(oc.get("model_outage_threshold", 0)))
        self.model_outage_cooldown_s: float = max(0.0, float(oc.get("model_outage_cooldown_s", 600.0)))
        self.send_system_as_user: bool = bool(oc["send_system_as_user"])
        self.temperature = oc.get("temperature")
        self.max_tokens = oc.get("max_tokens")
        self.endpoint_policies: dict[str, dict] = {
            str(k): dict(v)
            for k, v in (oc.get("endpoint_policies") or {}).items()
            if isinstance(v, dict)
        }
        self.key_label: str = _proxy_label(self.base_url)

        with self._pool_lock:
            existing_map = {ep.base_url: ep for ep in self._endpoints}
            new_eps: list[_ProxyEndpointState] = []
            for u in urls:
                if u in existing_map:
                    ep = existing_map[u]
                    if self._prev_strict_model and not self.strict_model and ep.disabled_kind == "downgrade":
                        self._clear_endpoint_downgrade_cooldown_unlocked(ep)
                    if self._prev_require_reasoning and not self.require_reasoning and ep.disabled_kind == "missing_reasoning":
                        self._clear_endpoint_missing_reasoning_cooldown_unlocked(ep)
                    self._apply_endpoint_policy_unlocked(ep, self.endpoint_policies.get(u))
                    new_eps.append(ep)
                else:
                    ep_new = _ProxyEndpointState(base_url=u, label=_proxy_label(u))
                    self._apply_endpoint_policy_unlocked(ep_new, self.endpoint_policies.get(u))
                    new_eps.append(ep_new)
            self._endpoints = new_eps
            if self._endpoints:
                self._rr_cursor %= len(self._endpoints)
            else:
                self._rr_cursor = 0
            self._prev_strict_model = self.strict_model
            self._prev_require_reasoning = self.require_reasoning
            self._ensure_outage_maps_unlocked()
            if self.model_outage_threshold <= 0 or self.model_outage_cooldown_s <= 0.0:
                self._clear_model_outages_unlocked()
            self._sync_manual_locks_unlocked()
            self._pool_cond.notify_all()

    def _ensure_outage_maps_unlocked(self) -> None:
        if not hasattr(self, "_model_congestion_streak"):
            self._model_congestion_streak: dict[str, int] = {}
        if not hasattr(self, "_model_outage_until"):
            self._model_outage_until: dict[str, float] = {}
        if not hasattr(self, "_model_outage_until_wall"):
            self._model_outage_until_wall: dict[str, float] = {}
        if not hasattr(self, "_model_outage_reason"):
            self._model_outage_reason: dict[str, str] = {}
        if not hasattr(self, "_model_outage_probe_in_flight"):
            self._model_outage_probe_in_flight: dict[str, bool] = {}
        if not hasattr(self, "_model_refusal_storm_streak"):
            self._model_refusal_storm_streak: dict[str, int] = {}
        if not hasattr(self, "_model_refusal_storm_stems"):
            self._model_refusal_storm_stems: dict[str, set[str]] = {}
        if not hasattr(self, "_high_priority_judge_waiters"):
            self._high_priority_judge_waiters: int = 0

    def _clear_model_outages_unlocked(self, models: set[str] | None = None) -> list[str]:
        self._ensure_outage_maps_unlocked()
        all_keys = (
            set(self._model_congestion_streak.keys())
            | set(self._model_outage_until.keys())
            | set(self._model_outage_until_wall.keys())
            | set(self._model_outage_reason.keys())
            | set(self._model_outage_probe_in_flight.keys())
            | set(self._model_refusal_storm_streak.keys())
            | set(self._model_refusal_storm_stems.keys())
        )
        targets = all_keys if models is None else (all_keys & models)
        cleared: list[str] = []
        for m in sorted(targets):
            was_active = bool(
                self._model_outage_until.get(m, 0.0) > 0.0
                or self._model_outage_probe_in_flight.get(m, False)
                or self._model_congestion_streak.get(m, 0) > 0
                or self._model_refusal_storm_streak.get(m, 0) > 0
                or bool(self._model_refusal_storm_stems.get(m))
            )
            self._model_congestion_streak.pop(m, None)
            self._model_outage_until.pop(m, None)
            self._model_outage_until_wall.pop(m, None)
            self._model_outage_reason.pop(m, None)
            self._model_outage_probe_in_flight.pop(m, None)
            self._model_refusal_storm_streak.pop(m, None)
            self._model_refusal_storm_stems.pop(m, None)
            if was_active:
                cleared.append(m)
        return cleared

    def reset_model_outages(self, models: list[str] | str | None = None) -> list[str]:
        """Xóa trạng thái tạm hạ nhiệt nghẽn của 1 hoặc toàn bộ model Proxy (kèm hạ nhiệt từ chối theo tài khoản) để thử lại ngay."""
        target_set: set[str] | None = None
        if isinstance(models, str) and models.strip():
            target_set = {models.strip()}
        elif isinstance(models, (list, tuple, set)):
            target_set = {str(m).strip() for m in models if str(m or "").strip()}
        with self._pool_lock:
            cleared = self._clear_model_outages_unlocked(target_set)
            ep_cleared = False
            for ep in self._endpoints:
                if self._clear_endpoint_refusal_cooldown_unlocked(ep, target_set):
                    ep_cleared = True
                if self._clear_endpoint_downgrade_cooldown_unlocked(ep, target_set):
                    ep_cleared = True
                if self._clear_endpoint_missing_reasoning_cooldown_unlocked(ep, target_set):
                    ep_cleared = True
            if cleared or ep_cleared:
                self._pool_cond.notify_all()
            return cleared

    @staticmethod
    def _clear_endpoint_refusal_cooldown_unlocked(
        ep: _ProxyEndpointState,
        models: set[str] | None = None,
    ) -> bool:
        all_keys = (
            set(ep.refusal_stems_by_model.keys())
            | set(ep.refusal_streak_by_model.keys())
            | set(ep.refusal_cooldown_until_by_model.keys())
            | set(ep.refusal_cooldown_until_wall_by_model.keys())
            | set(ep.refusal_cooldown_reason_by_model.keys())
            | set(ep.refusal_probe_in_flight_by_model.keys())
            | set(ep.refusal_cooldown_count_by_model.keys())
        )
        targets = all_keys if models is None else (all_keys & models)
        changed = False
        for m in targets:
            if (
                ep.refusal_cooldown_until_by_model.get(m, 0.0) > 0.0
                or ep.refusal_probe_in_flight_by_model.get(m, False)
                or ep.refusal_streak_by_model.get(m, 0) > 0
                or bool(ep.refusal_stems_by_model.get(m))
                or ep.refusal_cooldown_count_by_model.get(m, 0) > 0
            ):
                changed = True
            ep.refusal_stems_by_model.pop(m, None)
            ep.refusal_streak_by_model.pop(m, None)
            ep.refusal_cooldown_until_by_model.pop(m, None)
            ep.refusal_cooldown_until_wall_by_model.pop(m, None)
            ep.refusal_cooldown_reason_by_model.pop(m, None)
            ep.refusal_probe_in_flight_by_model.pop(m, None)
            ep.refusal_cooldown_count_by_model.pop(m, None)
        return changed

    def reset_endpoint_refusal_cooldowns(
        self,
        base_urls: list[str] | str | None = None,
        models: list[str] | str | None = None,
    ) -> list[str]:
        """Gỡ trạng thái tạm nghỉ do từ chối 0-Thinking của 1 hoặc toàn bộ tài khoản Proxy để thử lại ngay."""
        target_urls: set[str] | None = None
        if isinstance(base_urls, str) and base_urls.strip():
            target_urls = {normalize_proxy_url(base_urls)}
        elif isinstance(base_urls, (list, tuple, set)):
            cleaned_u = {normalize_proxy_url(str(u)) for u in base_urls if normalize_proxy_url(str(u))}
            target_urls = cleaned_u if cleaned_u else None
        target_models: set[str] | None = None
        if isinstance(models, str) and models.strip():
            target_models = {models.strip()}
        elif isinstance(models, (list, tuple, set)):
            cleaned_m = {str(m).strip() for m in models if str(m or "").strip()}
            target_models = cleaned_m if cleaned_m else None
        cleared_urls: list[str] = []
        with self._pool_lock:
            for ep in self._endpoints:
                if target_urls is not None and ep.base_url not in target_urls:
                    continue
                if self._clear_endpoint_refusal_cooldown_unlocked(ep, target_models):
                    cleared_urls.append(ep.base_url)
            if cleared_urls:
                self._pool_cond.notify_all()
        return cleared_urls

    def _endpoint_refusal_base_cooldown_s(self) -> float:
        return (
            float(self.model_outage_cooldown_s)
            if self.model_outage_cooldown_s > 0.0
            else _EP_REFUSAL_DEFAULT_COOLDOWN_S
        )

    @staticmethod
    def _is_endpoint_refusal_skipped_unlocked(
        ep: _ProxyEndpointState,
        model: str,
        now_m: float,
    ) -> tuple[bool, bool]:
        """Kiểm tra trạng thái tạm nghỉ do từ chối 0-Thinking trên `(ep, model)` dưới `_pool_lock`.

        Trả về `(should_skip, is_ep_probe_candidate)`:
        - `(True, False)`: tài khoản đang tạm nghỉ HOẶC đã có 1 luồng đang thăm dò tài khoản này -> bỏ qua.
        - `(False, True)`: đã hết thời gian tạm nghỉ và chưa có luồng nào thăm dò -> cho phép đúng 1 lượt thăm dò.
        - `(False, False)`: tài khoản đang bình thường.
        """
        if not model:
            return False, False
        until = float(ep.refusal_cooldown_until_by_model.get(model, 0.0))
        if until <= 0.0:
            return False, False
        if until > now_m:
            return True, False
        if ep.refusal_probe_in_flight_by_model.get(model, False):
            return True, False
        return False, True

    def _record_endpoint_zero_think_refusal(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
        reason: str,
        *,
        stem: str = "",
        is_ep_probe: bool = False,
        trigger_threshold: int = 2,
    ) -> tuple[bool, int, float]:
        """Ghi nhận lỗi từ chối tức thì `0-Thinking` / lỗi backend cục bộ trên 1 tài khoản Proxy (BUG-119).

        Chỉ tạm cách ly (cooldown leo thang `10p -> 20p -> 30p`) tài khoản lỗi khi pool có >= 2 tài khoản mở
        VÀ còn ít nhất 1 tài khoản mở khỏe khác không bị tạm nghỉ cho `model`, tránh tự bỏ đói toàn pool.
        Trả về `(cooldown_active_now, distinct_or_streak, remaining_cooldown_s)`.
        """
        if ep is None or not model:
            return False, 0, 0.0
        with self._pool_lock:
            unlocked_eps = [e for e in self._endpoints if not e.manual_locked]
            if len(unlocked_eps) < 2:
                if is_ep_probe:
                    ep.refusal_probe_in_flight_by_model.pop(model, None)
                    self._pool_cond.notify_all()
                return False, 0, 0.0
            now_m = time.monotonic()
            now_w = time.time()
            other_healthy_exists = any(
                e is not ep
                and not self._is_endpoint_disabled_for_model_unlocked(e, model)
                and float(e.refusal_cooldown_until_by_model.get(model, 0.0)) <= now_m
                for e in unlocked_eps
            )
            base_cd = self._endpoint_refusal_base_cooldown_s()
            need = max(2, int(trigger_threshold))

            if is_ep_probe:
                ep.refusal_probe_in_flight_by_model[model] = False
                if not other_healthy_exists:
                    self._pool_cond.notify_all()
                    return False, int(ep.refusal_streak_by_model.get(model, 0)), 0.0
                cnt = max(1, int(ep.refusal_cooldown_count_by_model.get(model, 0)) + 1)
                ep.refusal_cooldown_count_by_model[model] = cnt
                cd_s = min(_EP_REFUSAL_MAX_COOLDOWN_S, base_cd * (2 ** min(cnt - 1, 2)))
                ep.refusal_cooldown_until_by_model[model] = now_m + cd_s
                ep.refusal_cooldown_until_wall_by_model[model] = now_w + cd_s
                ep.refusal_cooldown_reason_by_model[model] = str(reason or "").strip()
                streak = max(need, int(ep.refusal_streak_by_model.get(model, 0)) + 1)
                ep.refusal_streak_by_model[model] = streak
                self._pool_cond.notify_all()
                return True, streak, cd_s

            clean_stem = str(stem or "").strip()
            if clean_stem:
                stems = ep.refusal_stems_by_model.setdefault(model, set())
                stems.add(clean_stem)
                streak = len(stems)
            else:
                streak = int(ep.refusal_streak_by_model.get(model, 0)) + 1
            ep.refusal_streak_by_model[model] = streak

            existing_until = float(ep.refusal_cooldown_until_by_model.get(model, 0.0))
            if existing_until > now_m:
                if reason:
                    ep.refusal_cooldown_reason_by_model[model] = str(reason).strip()
                return True, streak, max(0.0, existing_until - now_m)

            if streak >= need and other_healthy_exists:
                cnt = max(1, int(ep.refusal_cooldown_count_by_model.get(model, 0)) + 1)
                ep.refusal_cooldown_count_by_model[model] = cnt
                cd_s = min(_EP_REFUSAL_MAX_COOLDOWN_S, base_cd * (2 ** min(cnt - 1, 2)))
                ep.refusal_cooldown_until_by_model[model] = now_m + cd_s
                ep.refusal_cooldown_until_wall_by_model[model] = now_w + cd_s
                ep.refusal_cooldown_reason_by_model[model] = str(reason or "").strip()
                ep.refusal_probe_in_flight_by_model[model] = False
                self._pool_cond.notify_all()
                return True, streak, cd_s
            return False, streak, 0.0

    def _endpoint_downgrade_base_cooldown_s(self) -> float:
        custom = getattr(self, "_downgrade_base_cooldown_s", None)
        if custom is not None:
            return max(0.0, float(custom))
        return _EP_DOWNGRADE_DEFAULT_COOLDOWN_S

    @staticmethod
    def _clear_endpoint_downgrade_cooldown_unlocked(
        ep: _ProxyEndpointState,
        models: set[str] | None = None,
    ) -> bool:
        all_keys = (
            set(ep.downgrade_streak_by_model.keys())
            | set(ep.downgrade_cooldown_until_by_model.keys())
            | set(ep.downgrade_cooldown_until_wall_by_model.keys())
            | set(ep.downgrade_cooldown_reason_by_model.keys())
            | set(ep.downgrade_probe_in_flight_by_model.keys())
            | set(ep.downgrade_cooldown_count_by_model.keys())
            | (set(ep.disabled_models) if ep.disabled_kind == "downgrade" else set())
        )
        targets = all_keys if models is None else (all_keys & models)
        changed = False
        for m in targets:
            if (
                ep.downgrade_cooldown_until_by_model.get(m, 0.0) > 0.0
                or ep.downgrade_probe_in_flight_by_model.get(m, False)
                or ep.downgrade_streak_by_model.get(m, 0) > 0
                or ep.downgrade_cooldown_count_by_model.get(m, 0) > 0
                or (ep.disabled_kind == "downgrade" and m in ep.disabled_models)
            ):
                changed = True
            ep.downgrade_streak_by_model.pop(m, None)
            ep.downgrade_cooldown_until_by_model.pop(m, None)
            ep.downgrade_cooldown_until_wall_by_model.pop(m, None)
            ep.downgrade_cooldown_reason_by_model.pop(m, None)
            ep.downgrade_probe_in_flight_by_model.pop(m, None)
            ep.downgrade_cooldown_count_by_model.pop(m, None)
            if ep.disabled_kind == "downgrade":
                ep.disabled_models.discard(m)
        if ep.disabled_kind == "downgrade" and (models is None or not ep.disabled_models):
            if ep.disabled_reason or ep.disabled_kind:
                changed = True
            ep.disabled_kind = ""
            ep.disabled_reason = ""
            ep.disabled_at = 0.0
            ep.disabled_models.clear()
        return changed

    def reset_endpoint_downgrade_cooldowns(
        self,
        base_urls: list[str] | str | None = None,
        models: list[str] | str | None = None,
    ) -> list[str]:
        """Gỡ trạng thái tạm nghỉ/cách ly do hạ cấp model (`downgrade`) cho 1 hoặc toàn bộ tài khoản Proxy để thử lại ngay."""
        target_urls: set[str] | None = None
        if isinstance(base_urls, str) and base_urls.strip():
            target_urls = {normalize_proxy_url(base_urls)}
        elif isinstance(base_urls, (list, tuple, set)):
            cleaned_u = {normalize_proxy_url(str(u)) for u in base_urls if normalize_proxy_url(str(u))}
            target_urls = cleaned_u if cleaned_u else None
        target_models: set[str] | None = None
        if isinstance(models, str) and models.strip():
            target_models = {models.strip()}
        elif isinstance(models, (list, tuple, set)):
            cleaned_m = {str(m).strip() for m in models if str(m or "").strip()}
            target_models = cleaned_m if cleaned_m else None
        cleared_urls: list[str] = []
        with self._pool_lock:
            for ep in self._endpoints:
                if target_urls is not None and ep.base_url not in target_urls:
                    continue
                if self._clear_endpoint_downgrade_cooldown_unlocked(ep, target_models):
                    cleared_urls.append(ep.base_url)
            if cleared_urls:
                self._pool_cond.notify_all()
        return cleared_urls

    @staticmethod
    def _is_endpoint_downgrade_probe_ready_unlocked(
        ep: _ProxyEndpointState,
        model: str | None,
        now_m: float,
    ) -> bool:
        """Trả True nếu `(ep, model)` đang ở trạng thái tạm nghỉ hạ cấp đã hết thời gian và chưa có ai thăm dò."""
        if not model or ep.disabled_kind != "downgrade" or model not in ep.disabled_models:
            return False
        until = float(ep.downgrade_cooldown_until_by_model.get(model, 0.0))
        if until <= 0.0 or until > now_m:
            return False
        if ep.downgrade_probe_in_flight_by_model.get(model, False):
            return False
        return True

    def _record_endpoint_downgrade(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
        reason: str,
        *,
        is_dg_probe: bool = False,
        force_cooldown: bool = False,
        trigger_threshold: int = _EP_DOWNGRADE_STRIKE_THRESHOLD,
    ) -> tuple[bool, int, float]:
        """Ghi nhận 1 lần hạ cấp model (`strict_model`) trên `(ep, model)` (BUG-124).

        - Khi còn tài khoản Pro khỏe khác: lần 1 chỉ ghi nhận strike 1/2 + hạ nhiệt ngắn 30s
          (tránh hạ cấp thoáng qua 1 lượt từ Google Web làm liệt tài khoản suốt cả phiên);
          từ lần 2 liên tiếp (hoặc khi `force_cooldown=True` vì mọi TK đều hạ cấp) mới đưa
          `(ep, model)` vào tạm nghỉ hạ cấp leo thang `15p -> 30p -> 60p` có tự thăm dò hồi phục.
        - Trả về `(cooldown_active_now, streak, cooldown_s)`.
        """
        if ep is None or not model:
            return False, 0, 0.0
        with self._pool_lock:
            unlocked_eps = [e for e in self._endpoints if not e.manual_locked]
            now_m = time.monotonic()
            now_w = time.time()
            base_cd = self._endpoint_downgrade_base_cooldown_s()
            need = max(1, int(trigger_threshold))

            if len(unlocked_eps) <= 1 and not is_dg_probe:
                streak = int(ep.downgrade_streak_by_model.get(model, 0)) + 1
                ep.downgrade_streak_by_model[model] = streak
                return False, streak, 0.0

            if is_dg_probe:
                ep.downgrade_probe_in_flight_by_model[model] = False
                cnt = max(1, int(ep.downgrade_cooldown_count_by_model.get(model, 0)) + 1)
                ep.downgrade_cooldown_count_by_model[model] = cnt
                cd_s = min(_EP_DOWNGRADE_MAX_COOLDOWN_S, base_cd * (2 ** min(cnt - 1, 2)))
                ep.disabled_kind = "downgrade"
                ep.disabled_reason = str(reason or "").strip()
                ep.disabled_at = now_w
                ep.disabled_models.add(model)
                ep.downgrade_cooldown_until_by_model[model] = now_m + cd_s
                ep.downgrade_cooldown_until_wall_by_model[model] = now_w + cd_s
                ep.downgrade_cooldown_reason_by_model[model] = str(reason or "").strip()
                streak = max(need, int(ep.downgrade_streak_by_model.get(model, 0)) + 1)
                ep.downgrade_streak_by_model[model] = streak
                self._pool_cond.notify_all()
                return True, streak, cd_s

            streak = int(ep.downgrade_streak_by_model.get(model, 0)) + 1
            ep.downgrade_streak_by_model[model] = streak

            existing_until = float(ep.downgrade_cooldown_until_by_model.get(model, 0.0))
            if ep.disabled_kind == "downgrade" and model in ep.disabled_models and existing_until > now_m:
                if reason:
                    ep.disabled_reason = str(reason).strip()
                    ep.downgrade_cooldown_reason_by_model[model] = str(reason).strip()
                return True, streak, max(0.0, existing_until - now_m)

            if force_cooldown or streak >= need:
                cnt = max(1, int(ep.downgrade_cooldown_count_by_model.get(model, 0)) + 1)
                ep.downgrade_cooldown_count_by_model[model] = cnt
                cd_s = min(_EP_DOWNGRADE_MAX_COOLDOWN_S, base_cd * (2 ** min(cnt - 1, 2)))
                ep.disabled_kind = "downgrade"
                ep.disabled_reason = str(reason or "").strip()
                ep.disabled_at = now_w
                ep.disabled_models.add(model)
                ep.downgrade_cooldown_until_by_model[model] = now_m + cd_s
                ep.downgrade_cooldown_until_wall_by_model[model] = now_w + cd_s
                ep.downgrade_cooldown_reason_by_model[model] = str(reason or "").strip()
                ep.downgrade_probe_in_flight_by_model[model] = False
                self._pool_cond.notify_all()
                return True, streak, cd_s

            # Strike 1/2 khi vẫn còn tài khoản Pro khỏe -> chỉ hạ nhiệt ngắn 30s, chưa cách ly
            if self.backoff_max >= 5.0:
                short_cd = max(_EP_DOWNGRADE_SHORT_COOLDOWN_S, self.min_interval_s)
                until_short = now_m + short_cd
                if until_short > ep.next_dispatch_ts:
                    ep.next_dispatch_ts = until_short
            self._pool_cond.notify_all()
            return False, streak, 0.0

    def _promote_downgrade_cooldown_for_urls(
        self,
        base_urls: set[str],
        model: str,
        reason: str,
    ) -> None:
        """Đưa ngay các endpoint đã dính strike 1 trong cùng lượt gọi vào tạm nghỉ hạ cấp khi cả pool cùng hạ cấp."""
        if not base_urls or not model:
            return
        with self._pool_lock:
            now_m = time.monotonic()
            now_w = time.time()
            base_cd = self._endpoint_downgrade_base_cooldown_s()
            changed = False
            for ep in self._endpoints:
                if ep.manual_locked or ep.base_url not in base_urls:
                    continue
                if ep.disabled_kind == "downgrade" and model in ep.disabled_models:
                    continue
                cnt = max(1, int(ep.downgrade_cooldown_count_by_model.get(model, 0)) + 1)
                ep.downgrade_cooldown_count_by_model[model] = cnt
                cd_s = min(_EP_DOWNGRADE_MAX_COOLDOWN_S, base_cd * (2 ** min(cnt - 1, 2)))
                ep.disabled_kind = "downgrade"
                ep.disabled_reason = str(reason or "").strip()
                ep.disabled_at = now_w
                ep.disabled_models.add(model)
                ep.downgrade_cooldown_until_by_model[model] = now_m + cd_s
                ep.downgrade_cooldown_until_wall_by_model[model] = now_w + cd_s
                ep.downgrade_cooldown_reason_by_model[model] = str(reason or "").strip()
                ep.downgrade_probe_in_flight_by_model[model] = False
                changed = True
            if changed:
                self._pool_cond.notify_all()

    def _release_endpoint_downgrade_probe(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
    ) -> None:
        """Giải phóng cờ đang thăm dò hạ cấp nếu lượt thăm dò kết thúc vì hủy/lỗi khác."""
        if ep is None or not model:
            return
        with self._pool_lock:
            if ep.downgrade_probe_in_flight_by_model.get(model, False):
                ep.downgrade_probe_in_flight_by_model[model] = False
                self._pool_cond.notify_all()

    def _endpoint_missing_reasoning_cooldown_s(self) -> float:
        custom = getattr(self, "_missing_reasoning_base_cooldown_s", None)
        if custom is not None:
            return max(0.0, float(custom))
        return _EP_MISSING_REASONING_COOLDOWN_S

    @staticmethod
    def _clear_endpoint_missing_reasoning_cooldown_unlocked(
        ep: _ProxyEndpointState,
        models: set[str] | None = None,
    ) -> bool:
        all_keys = (
            set(ep.missing_reasoning_cooldown_until_by_model.keys())
            | set(ep.missing_reasoning_cooldown_until_wall_by_model.keys())
            | set(ep.missing_reasoning_cooldown_reason_by_model.keys())
            | set(ep.missing_reasoning_probe_in_flight_by_model.keys())
            | set(ep.missing_reasoning_cooldown_count_by_model.keys())
            | (set(ep.disabled_models) if ep.disabled_kind == "missing_reasoning" else set())
        )
        targets = all_keys if models is None else (all_keys & models)
        changed = False
        for m in targets:
            if (
                ep.missing_reasoning_cooldown_until_by_model.get(m, 0.0) > 0.0
                or ep.missing_reasoning_probe_in_flight_by_model.get(m, False)
                or ep.missing_reasoning_cooldown_count_by_model.get(m, 0) > 0
                or (ep.disabled_kind == "missing_reasoning" and m in ep.disabled_models)
            ):
                changed = True
            ep.missing_reasoning_cooldown_until_by_model.pop(m, None)
            ep.missing_reasoning_cooldown_until_wall_by_model.pop(m, None)
            ep.missing_reasoning_cooldown_reason_by_model.pop(m, None)
            ep.missing_reasoning_probe_in_flight_by_model.pop(m, None)
            ep.missing_reasoning_cooldown_count_by_model.pop(m, None)
            if ep.disabled_kind == "missing_reasoning":
                ep.disabled_models.discard(m)
        if ep.disabled_kind == "missing_reasoning" and (models is None or not ep.disabled_models):
            if ep.disabled_reason or ep.disabled_kind:
                changed = True
            ep.disabled_kind = ""
            ep.disabled_reason = ""
            ep.disabled_at = 0.0
            ep.disabled_models.clear()
        return changed

    def reset_endpoint_missing_reasoning_cooldowns(
        self,
        base_urls: list[str] | str | None = None,
        models: list[str] | str | None = None,
    ) -> list[str]:
        """Gỡ trạng thái tạm nghỉ/cách ly do mất Thinking (`missing_reasoning`) để thử lại ngay (BUG-128)."""
        target_urls: set[str] | None = None
        if isinstance(base_urls, str) and base_urls.strip():
            target_urls = {normalize_proxy_url(base_urls)}
        elif isinstance(base_urls, (list, tuple, set)):
            cleaned_u = {normalize_proxy_url(str(u)) for u in base_urls if normalize_proxy_url(str(u))}
            target_urls = cleaned_u if cleaned_u else None
        target_models: set[str] | None = None
        if isinstance(models, str) and models.strip():
            target_models = {models.strip()}
        elif isinstance(models, (list, tuple, set)):
            cleaned_m = {str(m).strip() for m in models if str(m or "").strip()}
            target_models = cleaned_m if cleaned_m else None
        cleared_urls: list[str] = []
        with self._pool_lock:
            for ep in self._endpoints:
                if target_urls is not None and ep.base_url not in target_urls:
                    continue
                if self._clear_endpoint_missing_reasoning_cooldown_unlocked(ep, target_models):
                    cleared_urls.append(ep.base_url)
            if cleared_urls:
                self._pool_cond.notify_all()
        return cleared_urls

    @staticmethod
    def _is_endpoint_missing_reasoning_probe_ready_unlocked(
        ep: _ProxyEndpointState,
        model: str | None,
        now_m: float,
    ) -> bool:
        """Trả True nếu `(ep, model)` đang tạm nghỉ mất Thinking đã hết 10 phút và chưa có ai thăm dò."""
        if not model or ep.disabled_kind != "missing_reasoning" or model not in ep.disabled_models:
            return False
        until = float(ep.missing_reasoning_cooldown_until_by_model.get(model, 0.0))
        if until <= 0.0 or until > now_m:
            return False
        if ep.missing_reasoning_probe_in_flight_by_model.get(model, False):
            return False
        return True

    def _record_endpoint_missing_reasoning(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
        reason: str,
        *,
        is_mr_probe: bool = False,
    ) -> tuple[bool, float]:
        """Đưa `(ep, model)` vào tạm nghỉ cố định 10 phút (`600s`) khi mất Thinking (`BUG-128`).

        - Hết mỗi chu kỳ 10 phút, tự thả đúng 1 lượt thăm dò đơn lẻ; vẫn mất Thinking thì nghỉ tiếp 10 phút.
        - Khi chỉ có 1 tài khoản mở (`unlocked <= 1`) và không phải probe: vẫn lưu mốc đếm ngược
          `missing_reasoning_cooldown_until_by_model` (để đợt chấm bù G-Eval tự chờ 10p) nhưng
          chưa đóng dấu `disabled_kind` để giữ tương thích hoàn toàn với `BUG-082`.
        Trả về `(quarantine_cooldown_active, cooldown_s)`.
        """
        if ep is None or not model:
            return False, 0.0
        with self._pool_lock:
            unlocked_eps = [e for e in self._endpoints if not e.manual_locked]
            now_m = time.monotonic()
            now_w = time.time()
            cd_s = self._endpoint_missing_reasoning_cooldown_s()
            clean_reason = str(reason or "").strip()
            cnt = max(1, int(ep.missing_reasoning_cooldown_count_by_model.get(model, 0)) + 1)
            ep.missing_reasoning_cooldown_count_by_model[model] = cnt
            ep.missing_reasoning_probe_in_flight_by_model[model] = False
            ep.missing_reasoning_cooldown_until_by_model[model] = now_m + cd_s
            ep.missing_reasoning_cooldown_until_wall_by_model[model] = now_w + cd_s
            ep.missing_reasoning_cooldown_reason_by_model[model] = clean_reason

            if len(unlocked_eps) <= 1 and not is_mr_probe:
                self._pool_cond.notify_all()
                return False, cd_s

            ep.disabled_kind = "missing_reasoning"
            ep.disabled_reason = clean_reason
            ep.disabled_at = now_w
            ep.disabled_models.add(model)
            self._pool_cond.notify_all()
            return True, cd_s

    def _release_endpoint_missing_reasoning_probe(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
    ) -> None:
        """Giải phóng cờ đang thăm dò mất Thinking nếu lượt thăm dò kết thúc vì hủy/lỗi khác."""
        if ep is None or not model:
            return
        with self._pool_lock:
            if ep.missing_reasoning_probe_in_flight_by_model.get(model, False):
                ep.missing_reasoning_probe_in_flight_by_model[model] = False
                self._pool_cond.notify_all()

    def _record_endpoint_success(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
        *,
        is_ep_probe: bool = False,
        is_dg_probe: bool = False,
        is_mr_probe: bool = False,
    ) -> bool:
        """Xóa sạch chuỗi lỗi từ chối & trạng thái tạm nghỉ từ chối / hạ cấp / mất Thinking của `(ep, model)` khi thành công."""
        if ep is None or not model:
            return False
        with self._pool_lock:
            was_cooling = bool(
                ep.refusal_cooldown_until_by_model.get(model, 0.0) > 0.0
                or ep.refusal_probe_in_flight_by_model.get(model, False)
                or is_ep_probe
                or ep.downgrade_cooldown_until_by_model.get(model, 0.0) > 0.0
                or ep.downgrade_probe_in_flight_by_model.get(model, False)
                or (ep.disabled_kind == "downgrade" and model in ep.disabled_models)
                or is_dg_probe
                or ep.missing_reasoning_cooldown_until_by_model.get(model, 0.0) > 0.0
                or ep.missing_reasoning_probe_in_flight_by_model.get(model, False)
                or (ep.disabled_kind == "missing_reasoning" and model in ep.disabled_models)
                or is_mr_probe
            )
            self._clear_endpoint_refusal_cooldown_unlocked(ep, {model})
            self._clear_endpoint_downgrade_cooldown_unlocked(ep, {model})
            self._clear_endpoint_missing_reasoning_cooldown_unlocked(ep, {model})
            if was_cooling:
                self._pool_cond.notify_all()
            return was_cooling

    def _release_endpoint_refusal_probe(
        self,
        ep: _ProxyEndpointState | None,
        model: str,
    ) -> None:
        """Giải phóng cờ đang thăm dò tài khoản nếu lượt thăm dò kết thúc do hủy/lỗi khác."""
        if ep is None or not model:
            return
        with self._pool_lock:
            if ep.refusal_probe_in_flight_by_model.get(model, False):
                ep.refusal_probe_in_flight_by_model[model] = False
                self._pool_cond.notify_all()

    def _is_model_congestion_skipped_unlocked(self, model: str, now_m: float) -> tuple[bool, bool]:
        """Kiểm tra trạng thái mạch ngắt nghẽn của `model` dưới `_pool_lock`.

        Trả về `(should_skip, is_probe_candidate)`:
        - `(True, False)`: đang trong thời gian hạ nhiệt HOẶC đã có 1 luồng đang thăm dò -> bỏ qua model này.
        - `(False, True)`: đã hết thời gian hạ nhiệt và chưa có ai thăm dò -> cho phép đúng 1 luồng thăm dò.
        - `(False, False)`: model đang bình thường (không bị mở mạch ngắt).
        """
        self._ensure_outage_maps_unlocked()
        if self.model_outage_threshold <= 0 or self.model_outage_cooldown_s <= 0.0 or not model:
            return False, False
        until = float(self._model_outage_until.get(model, 0.0))
        if until <= 0.0:
            return False, False
        if until > now_m:
            return True, False
        if self._model_outage_probe_in_flight.get(model, False):
            return True, False
        return False, True

    def _record_model_congestion_failure(
        self,
        model: str,
        reason: str,
        *,
        is_probe: bool = False,
    ) -> tuple[bool, int, float]:
        """Ghi nhận 1 lỗi nghẽn (`504`/`502` rỗng/timeout) trên `model`.

        Trả về `(outage_active_now, streak, remaining_cooldown_s)`.
        """
        with self._pool_lock:
            self._ensure_outage_maps_unlocked()
            if self.model_outage_threshold <= 0 or self.model_outage_cooldown_s <= 0.0 or not model:
                if is_probe and model:
                    self._model_outage_probe_in_flight.pop(model, None)
                    self._pool_cond.notify_all()
                return False, 0, 0.0
            now_m = time.monotonic()
            now_w = time.time()
            cd_s = float(self.model_outage_cooldown_s)
            if is_probe:
                self._model_outage_probe_in_flight[model] = False
                self._model_outage_until[model] = now_m + cd_s
                self._model_outage_until_wall[model] = now_w + cd_s
                self._model_outage_reason[model] = str(reason or "").strip()
                streak = max(self.model_outage_threshold, int(self._model_congestion_streak.get(model, 0)) + 1)
                self._model_congestion_streak[model] = streak
                self._pool_cond.notify_all()
                return True, streak, cd_s

            streak = int(self._model_congestion_streak.get(model, 0)) + 1
            self._model_congestion_streak[model] = streak
            existing_until = float(self._model_outage_until.get(model, 0.0))
            if existing_until > now_m:
                if reason:
                    self._model_outage_reason[model] = str(reason).strip()
                return True, streak, max(0.0, existing_until - now_m)
            if streak >= self.model_outage_threshold:
                self._model_outage_until[model] = now_m + cd_s
                self._model_outage_until_wall[model] = now_w + cd_s
                self._model_outage_reason[model] = str(reason or "").strip()
                self._model_outage_probe_in_flight[model] = False
                self._pool_cond.notify_all()
                return True, streak, cd_s
            return False, streak, 0.0

    def _record_model_zero_think_refusal_failure(
        self,
        model: str,
        reason: str,
        *,
        stem: str = "",
        is_probe: bool = False,
    ) -> tuple[bool, int, float]:
        """Ghi nhận 1 lượt thất bại do bão từ chối tức thì `0 Thinking` trên cụm `model` (BUG-118).

        Khác với refusal nội dung của 1 bài cá biệt (được bỏ qua theo BUG-117), khi **nhiều bài khác nhau**
        liên tiếp đều cạn vòng thử lại với câu từ chối cố định và `reasoning_text` rỗng (hoặc lượt thăm dò
        đơn lẻ `is_probe=True` gặp ngay 0-Thinking refusal), mở mạch ngắt nghẽn cố định `model_outage_cooldown_s`
        để toàn pool chuyển sang `fallback_models` thay vì kẹt hàng loạt.
        """
        with self._pool_lock:
            self._ensure_outage_maps_unlocked()
            if self.model_outage_threshold <= 0 or self.model_outage_cooldown_s <= 0.0 or not model:
                if is_probe and model:
                    self._model_outage_probe_in_flight.pop(model, None)
                    self._pool_cond.notify_all()
                return False, 0, 0.0
            now_m = time.monotonic()
            now_w = time.time()
            cd_s = float(self.model_outage_cooldown_s)
            min_storm = max(2, int(self.model_outage_threshold))
            if is_probe:
                self._model_outage_probe_in_flight[model] = False
                self._model_outage_until[model] = now_m + cd_s
                self._model_outage_until_wall[model] = now_w + cd_s
                self._model_outage_reason[model] = str(reason or "").strip()
                streak = max(
                    min_storm,
                    int(self._model_refusal_storm_streak.get(model, 0)) + 1,
                    int(self._model_congestion_streak.get(model, 0)) + 1,
                )
                self._model_refusal_storm_streak[model] = streak
                self._model_congestion_streak[model] = streak
                self._pool_cond.notify_all()
                return True, streak, cd_s

            clean_stem = str(stem or "").strip()
            if clean_stem:
                stems = self._model_refusal_storm_stems.setdefault(model, set())
                stems.add(clean_stem)
                streak = len(stems)
            else:
                streak = int(self._model_refusal_storm_streak.get(model, 0)) + 1
            self._model_refusal_storm_streak[model] = streak

            existing_until = float(self._model_outage_until.get(model, 0.0))
            if existing_until > now_m:
                if reason:
                    self._model_outage_reason[model] = str(reason).strip()
                return True, streak, max(0.0, existing_until - now_m)
            if streak >= min_storm:
                self._model_outage_until[model] = now_m + cd_s
                self._model_outage_until_wall[model] = now_w + cd_s
                self._model_outage_reason[model] = str(reason or "").strip()
                self._model_outage_probe_in_flight[model] = False
                self._model_congestion_streak[model] = max(
                    int(self._model_congestion_streak.get(model, 0)),
                    streak,
                )
                self._pool_cond.notify_all()
                return True, streak, cd_s
            return False, streak, 0.0

    def _record_model_congestion_success(self, model: str, *, is_probe: bool = False) -> bool:
        """Reset chuỗi lỗi nghẽn & đóng mạch ngắt ngay khi `model` trả lời thành công."""
        if not model:
            return False
        with self._pool_lock:
            self._ensure_outage_maps_unlocked()
            was_outage = bool(
                self._model_outage_until.get(model, 0.0) > 0.0
                or self._model_outage_probe_in_flight.get(model, False)
                or is_probe
            )
            self._model_congestion_streak.pop(model, None)
            self._model_outage_until.pop(model, None)
            self._model_outage_until_wall.pop(model, None)
            self._model_outage_reason.pop(model, None)
            self._model_outage_probe_in_flight.pop(model, None)
            self._model_refusal_storm_streak.pop(model, None)
            self._model_refusal_storm_stems.pop(model, None)
            if was_outage:
                self._pool_cond.notify_all()
            return was_outage

    def _release_model_probe(self, model: str) -> None:
        """Giải phóng cờ đang thăm dò (half-open) nếu lượt thăm dò kết thúc vì hủy/hạ cấp/lỗi phi-nghẽn."""
        if not model:
            return
        with self._pool_lock:
            self._ensure_outage_maps_unlocked()
            if self._model_outage_probe_in_flight.get(model, False):
                self._model_outage_probe_in_flight[model] = False
                self._pool_cond.notify_all()

    def get_model_outages_status(self) -> list[dict]:
        """Trả về danh sách các model đang ở trạng thái tạm hạ nhiệt nghẽn hoặc đang thăm dò lại."""
        with self._pool_lock:
            self._ensure_outage_maps_unlocked()
            if self.model_outage_threshold <= 0 or self.model_outage_cooldown_s <= 0.0:
                return []
            now_m = time.monotonic()
            now_w = time.time()
            out: list[dict] = []
            for m, until_m in list(self._model_outage_until.items()):
                if until_m <= 0.0:
                    continue
                rem_s = max(0.0, float(until_m) - now_m)
                probing = bool(self._model_outage_probe_in_flight.get(m, False))
                if probing:
                    state = "probing"
                elif rem_s > 0.0:
                    state = "cooldown"
                else:
                    state = "ready_to_probe"
                until_w = float(self._model_outage_until_wall.get(m, now_w + rem_s))
                fb_model = next((fm for fm in self.fallback_models if fm and fm != m), "")
                out.append(
                    {
                        "model": m,
                        "state": state,
                        "remaining_s": round(rem_s, 1),
                        "until_epoch": round(until_w, 3),
                        "cooldown_s": float(self.model_outage_cooldown_s),
                        "streak": int(self._model_congestion_streak.get(m, 0)),
                        "threshold": int(self.model_outage_threshold),
                        "reason": str(self._model_outage_reason.get(m, "") or ""),
                        "fallback_model": fb_model,
                    }
                )
            out.sort(key=lambda item: item["model"])
            return out

    @staticmethod
    def _clear_runtime_health_unlocked(ep: _ProxyEndpointState) -> None:
        ep.disabled_kind = ""
        ep.disabled_reason = ""
        ep.disabled_at = 0.0
        ep.disabled_models.clear()
        ep.rate_limited_until = 0.0
        ep.refusal_stems_by_model.clear()
        ep.refusal_streak_by_model.clear()
        ep.refusal_cooldown_until_by_model.clear()
        ep.refusal_cooldown_until_wall_by_model.clear()
        ep.refusal_cooldown_reason_by_model.clear()
        ep.refusal_probe_in_flight_by_model.clear()
        ep.refusal_cooldown_count_by_model.clear()
        ep.downgrade_streak_by_model.clear()
        ep.downgrade_cooldown_until_by_model.clear()
        ep.downgrade_cooldown_until_wall_by_model.clear()
        ep.downgrade_cooldown_reason_by_model.clear()
        ep.downgrade_probe_in_flight_by_model.clear()
        ep.downgrade_cooldown_count_by_model.clear()
        ep.missing_reasoning_cooldown_until_by_model.clear()
        ep.missing_reasoning_cooldown_until_wall_by_model.clear()
        ep.missing_reasoning_cooldown_reason_by_model.clear()
        ep.missing_reasoning_probe_in_flight_by_model.clear()
        ep.missing_reasoning_cooldown_count_by_model.clear()

    def _sync_manual_locks_unlocked(self, now: float | None = None) -> list[str]:
        """Đồng bộ trạng thái khóa tạm từ đĩa vào RAM; tự mở và xóa cách ly cũ khi tới giờ hẹn.

        Trả về danh sách URL vừa chuyển từ khóa -> mở khóa (do hết hạn hẹn giờ hoặc vừa mở tay).
        """
        cur_now = time.time() if now is None else float(now)
        active_locks, expired_urls = load_proxy_account_locks(self.cfg, now=cur_now, prune_expired=True)
        expired_set = set(expired_urls)
        unlocked_now: list[str] = []
        changed = False
        for ep in self._endpoints:
            meta = active_locks.get(ep.base_url)
            if meta is not None:
                new_unlock_ep = meta.get("unlock_at_epoch")
                new_unlock_at = str(meta.get("unlock_at") or "")
                new_note = str(meta.get("note") or "")
                if (
                    not ep.manual_locked
                    or ep.manual_unlock_at_epoch != new_unlock_ep
                    or ep.manual_unlock_at != new_unlock_at
                    or ep.manual_lock_note != new_note
                ):
                    changed = True
                ep.manual_locked = True
                ep.manual_locked_at = str(meta.get("locked_at") or "")
                ep.manual_locked_at_epoch = float(meta.get("locked_at_epoch") or 0.0)
                ep.manual_unlock_at = new_unlock_at
                ep.manual_unlock_at_epoch = float(new_unlock_ep) if new_unlock_ep is not None else None
                ep.manual_lock_note = new_note
            else:
                was_locked = ep.manual_locked
                if was_locked or ep.base_url in expired_set:
                    ep.manual_locked = False
                    ep.manual_locked_at = ""
                    ep.manual_locked_at_epoch = 0.0
                    ep.manual_unlock_at = ""
                    ep.manual_unlock_at_epoch = None
                    ep.manual_lock_note = ""
                    # Khi mở khóa (tay hoặc tự động tới giờ), xóa sạch cờ cách ly/cooldown cũ để chạy lại mới từ đầu
                    self._clear_runtime_health_unlocked(ep)
                    unlocked_now.append(ep.base_url)
                    changed = True
        if changed:
            self._pool_cond.notify_all()
        return unlocked_now

    def sync_manual_locks(self, now: float | None = None) -> list[str]:
        with self._pool_lock:
            return self._sync_manual_locks_unlocked(now=now)

    def lock_account(
        self,
        base_url: str,
        *,
        unlock_at: str | None = None,
        unlock_at_epoch: float | None = None,
        duration_minutes: float | None = None,
        note: str = "",
        now: float | None = None,
    ) -> dict:
        """Khóa tạm 1 tài khoản Proxy (lưu xuống đĩa và đồng bộ nóng vào pool; request đang dở sẽ chạy nốt rồi ngưng)."""
        u = normalize_proxy_url(base_url)
        entry = lock_proxy_account_on_disk(
            self.cfg,
            u,
            unlock_at=unlock_at,
            unlock_at_epoch=unlock_at_epoch,
            duration_minutes=duration_minutes,
            note=note,
            now=now,
        )
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=now)
            self._pool_cond.notify_all()
        return entry

    def unlock_account(
        self,
        base_urls: list[str] | str | None = None,
        *,
        now: float | None = None,
    ) -> list[str]:
        """Mở khóa 1 hoặc toàn bộ tài khoản Proxy đang khóa tạm và xóa sạch cách ly runtime cũ của chúng."""
        removed = unlock_proxy_accounts_on_disk(self.cfg, base_urls=base_urls, now=now)
        targets = (
            None
            if base_urls is None
            else (
                {normalize_proxy_url(base_urls)}
                if isinstance(base_urls, str)
                else {normalize_proxy_url(u) for u in base_urls if normalize_proxy_url(u)}
            )
        )
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=now)
            for ep in self._endpoints:
                if (targets is None or ep.base_url in targets) and not ep.manual_locked:
                    self._clear_runtime_health_unlocked(ep)
            self._pool_cond.notify_all()
        return removed

    def get_unlocked_endpoint_count(self, now: float | None = None) -> int:
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=now)
            return sum(1 for ep in self._endpoints if not ep.manual_locked)

    def get_all_locked_wait_info(self, now: float | None = None) -> dict | None:
        """Nếu TẤT CẢ endpoint đều đang khóa tạm, trả về thông tin khóa (kèm mốc tự mở sớm nhất nếu có)."""
        cur_now = time.time() if now is None else float(now)
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=cur_now)
            if not self._endpoints:
                return None
            if any(not ep.manual_locked for ep in self._endpoints):
                return None
            earliest: dict | None = None
            for idx, ep in enumerate(self._endpoints, start=1):
                ue = ep.manual_unlock_at_epoch
                if ue is not None and ue > cur_now:
                    if earliest is None or ue < earliest["unlock_at_epoch"]:
                        earliest = {
                            "index": idx,
                            "base_url": ep.base_url,
                            "label": ep.label,
                            "short_label": _proxy_short_tag(ep.base_url, idx),
                            "unlock_at": ep.manual_unlock_at,
                            "unlock_at_epoch": ue,
                            "unlock_at_vi": format_unlock_at_vi(ue, now=cur_now),
                            "remaining_s": round(max(0.0, ue - cur_now), 1),
                            "note": ep.manual_lock_note,
                        }
            return {
                "all_locked": True,
                "total_endpoints": len(self._endpoints),
                "has_schedule": earliest is not None,
                "earliest_unlock": earliest,
            }

    def _build_all_locked_error_message_unlocked(self, now: float | None = None) -> tuple[str, dict | None]:
        cur_now = time.time() if now is None else float(now)
        total = len(self._endpoints)
        earliest: dict | None = None
        for idx, ep in enumerate(self._endpoints, start=1):
            ue = ep.manual_unlock_at_epoch
            if ue is not None and ue > cur_now:
                if earliest is None or ue < earliest["unlock_at_epoch"]:
                    earliest = {
                        "index": idx,
                        "base_url": ep.base_url,
                        "label": ep.label,
                        "short_label": _proxy_short_tag(ep.base_url, idx),
                        "unlock_at": ep.manual_unlock_at,
                        "unlock_at_epoch": ue,
                        "unlock_at_vi": format_unlock_at_vi(ue, now=cur_now),
                        "remaining_s": round(max(0.0, ue - cur_now), 1),
                        "note": ep.manual_lock_note,
                    }
        if earliest is not None:
            rem_vi = format_remaining_vi(earliest["remaining_s"])
            msg = (
                f"Tất cả {total} tài khoản Proxy đều đang bị khóa tạm — "
                f"{earliest['short_label']} sẽ tự mở khóa lúc {earliest['unlock_at_vi']} (còn {rem_vi})."
            )
            return msg, earliest
        msg = (
            f"Tất cả {total} tài khoản Proxy đều đang bị khóa tạm (chưa hẹn giờ mở). "
            "Hãy mở khóa ít nhất 1 tài khoản để chạy AI."
        )
        return msg, None

    def reset_endpoint_health(
        self,
        urls: list[str] | None = None,
        *,
        only_kinds: set[str] | frozenset[str] | None = None,
    ) -> None:
        """Gỡ trạng thái cách ly runtime của các endpoint Proxy (KHÔNG bao giờ gỡ khóa tạm thủ công)."""
        target_set = {str(u).strip().rstrip("/") for u in urls} if urls is not None else None
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            for ep in self._endpoints:
                if target_set is not None and ep.base_url not in target_set:
                    continue
                if ep.manual_locked:
                    continue
                if only_kinds is not None and ep.disabled_kind not in only_kinds:
                    continue
                self._clear_runtime_health_unlocked(ep)
            if target_set is None and only_kinds is None:
                self._clear_model_outages_unlocked()
            self._pool_cond.notify_all()

    @staticmethod
    def _apply_endpoint_policy_unlocked(ep: _ProxyEndpointState, policy: dict | None) -> None:
        if not isinstance(policy, dict):
            ep.policy_role = "full"
            ep.policy_label = ""
            ep.policy_allowed_steps = []
            ep.policy_allowed_steps_set = set()
            ep.policy_disabled_models = []
            ep.policy_disabled_models_norm = set()
            ep.policy_prefer_for_allowed_steps = False
            ep.policy_exclusive_for_allowed_steps = False
            return
        ep.policy_role = str(policy.get("role") or "full")
        ep.policy_label = str(policy.get("label") or "").strip()
        steps = [str(s).strip().lower() for s in (policy.get("allowed_steps") or []) if str(s or "").strip()]
        ep.policy_allowed_steps = steps
        ep.policy_allowed_steps_set = set(steps)
        dis = [str(m).strip() for m in (policy.get("disabled_models") or []) if str(m or "").strip()]
        ep.policy_disabled_models = dis
        ep.policy_disabled_models_norm = {_strip_model_prefix(m).lower() for m in dis if _strip_model_prefix(m)}
        ep.policy_prefer_for_allowed_steps = bool(policy.get("prefer_for_allowed_steps", False)) and bool(steps)
        ep.policy_exclusive_for_allowed_steps = bool(policy.get("exclusive_for_allowed_steps", False)) and bool(steps)

    @staticmethod
    def _endpoint_policy_dict_unlocked(ep: _ProxyEndpointState) -> dict | None:
        if (
            ep.policy_role == "full"
            and not ep.policy_label
            and not ep.policy_allowed_steps
            and not ep.policy_disabled_models
            and not ep.policy_prefer_for_allowed_steps
            and not ep.policy_exclusive_for_allowed_steps
        ):
            return None
        return {
            "role": ep.policy_role,
            "label": ep.policy_label,
            "allowed_steps": list(ep.policy_allowed_steps),
            "disabled_models": list(ep.policy_disabled_models),
            "prefer_for_allowed_steps": bool(ep.policy_prefer_for_allowed_steps),
            "exclusive_for_allowed_steps": bool(ep.policy_exclusive_for_allowed_steps),
        }

    def _mark_endpoint_tool40_rejected(self, ep: _ProxyEndpointState | None, rejected: bool = True) -> None:
        if ep is None:
            return
        with self._pool_lock:
            ep.tool40_rejected = bool(rejected)

    def mark_endpoint_tool40_rejected_by_url(self, base_url: str, rejected: bool = True) -> None:
        u = normalize_proxy_url(base_url)
        if not u:
            return
        with self._pool_lock:
            for ep in self._endpoints:
                if ep.base_url == u:
                    ep.tool40_rejected = bool(rejected)
                    break

    @staticmethod
    def _is_endpoint_allowed_for_step_unlocked(ep: _ProxyEndpointState, step: str | None) -> bool:
        if not step or not ep.policy_allowed_steps_set:
            return True
        return str(step).strip().lower() in ep.policy_allowed_steps_set

    @staticmethod
    def _is_endpoint_policy_disabled_for_model_unlocked(ep: _ProxyEndpointState, model: str | None) -> bool:
        if not model or not ep.policy_disabled_models_norm:
            return False
        norm = _strip_model_prefix(str(model)).lower()
        return norm in ep.policy_disabled_models_norm

    @classmethod
    def _is_endpoint_eligible_for_policy_unlocked(
        cls,
        ep: _ProxyEndpointState,
        model: str | None = None,
        step: str | None = None,
    ) -> bool:
        if not cls._is_endpoint_allowed_for_step_unlocked(ep, step):
            return False
        if cls._is_endpoint_policy_disabled_for_model_unlocked(ep, model):
            return False
        return True

    def _step_exclusive_owner_urls_unlocked(self, step: str | None) -> set[str]:
        """Tập URL các tài khoản trong pool hiện hành được gán độc quyền (`exclusive_for_allowed_steps=True`)
        cho `step` (kể cả khi đang bận hoặc khóa tạm để bước đó tuyệt đối không tràn sang đốt quota TK Pro)."""
        norm_step = str(step or "").strip().lower()
        if not norm_step:
            return set()
        return {
            ep.base_url
            for ep in self._endpoints
            if ep.policy_exclusive_for_allowed_steps
            and norm_step in ep.policy_allowed_steps_set
        }

    @staticmethod
    def _is_judge_all_accounts_effective(
        step: str | None,
        allow_all_accounts: bool | None = None,
    ) -> bool:
        if str(step or "").strip().lower() != "judge":
            return False
        if allow_all_accounts is not None:
            return bool(allow_all_accounts)
        return is_judge_all_accounts_context()

    def has_exclusive_judge_owner(self) -> bool:
        """Trả True nếu pool hiện hành có ít nhất 1 tài khoản mang quyền độc quyền bước `judge` (`judge_only`)."""
        with self._pool_lock:
            return bool(self._step_exclusive_owner_urls_unlocked("judge"))

    def _is_endpoint_eligible_for_step_policy_unlocked(
        self,
        ep: _ProxyEndpointState,
        model: str | None = None,
        step: str | None = None,
        *,
        allow_all_accounts: bool | None = None,
    ) -> bool:
        if not self._is_endpoint_eligible_for_policy_unlocked(ep, model, step):
            return False
        if self._is_judge_all_accounts_effective(step, allow_all_accounts):
            return True
        owners = self._step_exclusive_owner_urls_unlocked(step)
        if owners and ep.base_url not in owners:
            return False
        return True

    @staticmethod
    def _is_endpoint_runtime_disabled_for_model_unlocked(ep: _ProxyEndpointState, model: str | None = None) -> bool:
        if not ep.disabled_reason:
            return False
        if ep.disabled_kind in ("downgrade", "missing_reasoning") and model and ep.disabled_models:
            return model in ep.disabled_models
        return True

    def _is_endpoint_disabled_for_model_unlocked(
        self,
        ep: _ProxyEndpointState,
        model: str | None = None,
        step: str | None = None,
        *,
        allow_all_accounts: bool | None = None,
    ) -> bool:
        if ep.manual_locked:
            return True
        if not self._is_endpoint_eligible_for_step_policy_unlocked(
            ep, model, step, allow_all_accounts=allow_all_accounts
        ):
            return True
        return self._is_endpoint_runtime_disabled_for_model_unlocked(ep, model)

    def has_any_healthy_endpoint(
        self,
        model: str | None = None,
        step: str | None = None,
        *,
        allow_all_accounts: bool | None = None,
    ) -> bool:
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            if not self._endpoints:
                return False
            unlocked_eps = [ep for ep in self._endpoints if not ep.manual_locked]
            if not unlocked_eps:
                return False
            now_m = time.monotonic()
            unlocked_count = len(unlocked_eps)
            if model is not None:
                return any(
                    self._is_endpoint_eligible_for_step_policy_unlocked(
                        ep, model, step, allow_all_accounts=allow_all_accounts
                    )
                    and (
                        unlocked_count == 1
                        or not self._is_endpoint_runtime_disabled_for_model_unlocked(ep, model)
                        or self._is_endpoint_downgrade_probe_ready_unlocked(ep, model, now_m)
                        or self._is_endpoint_missing_reasoning_probe_ready_unlocked(ep, model, now_m)
                    )
                    for ep in unlocked_eps
                )
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            if not primary_chain:
                return any(
                    self._is_endpoint_eligible_for_step_policy_unlocked(
                        ep, None, step, allow_all_accounts=allow_all_accounts
                    )
                    and (unlocked_count == 1 or not ep.disabled_reason)
                    for ep in unlocked_eps
                )
            return any(
                self._is_endpoint_eligible_for_step_policy_unlocked(
                    ep, m, step, allow_all_accounts=allow_all_accounts
                )
                and (
                    unlocked_count == 1
                    or not self._is_endpoint_runtime_disabled_for_model_unlocked(ep, m)
                    or self._is_endpoint_downgrade_probe_ready_unlocked(ep, m, now_m)
                    or self._is_endpoint_missing_reasoning_probe_ready_unlocked(ep, m, now_m)
                )
                for m in primary_chain
                for ep in unlocked_eps
            )

    def get_eligible_endpoint_count(
        self,
        step: str | None = None,
        now: float | None = None,
        *,
        allow_all_accounts: bool | None = None,
    ) -> int:
        """Số tài khoản Proxy đang mở hợp lệ cho `step` (vd trả về `1` khi chỉ có `TK#5` `judge_only`,
        hoặc toàn bộ số TK mở khi `allow_all_accounts=True` ở pha chấm G-Eval sau batch)."""
        cur_now = time.time() if now is None else float(now)
        norm_step = str(step or "").strip().lower() or None
        chain = (
            self.models_chain_for_step(norm_step, allow_all_accounts=allow_all_accounts)
            if norm_step
            else [m for m in [self.model, *self.fallback_models] if m]
        )
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=cur_now)
            unlocked_eps = [ep for ep in self._endpoints if not ep.manual_locked]
            if not unlocked_eps:
                return 0
            if not chain:
                return sum(
                    1
                    for ep in unlocked_eps
                    if self._is_endpoint_eligible_for_step_policy_unlocked(
                        ep, None, norm_step, allow_all_accounts=allow_all_accounts
                    )
                )
            return sum(
                1
                for ep in unlocked_eps
                if any(
                    self._is_endpoint_eligible_for_step_policy_unlocked(
                        ep, m, norm_step, allow_all_accounts=allow_all_accounts
                    )
                    for m in chain
                )
            )

    def get_judge_lane_capacity(self, now: float | None = None) -> dict:
        """Trả về năng lực 2 làn tách rời `judge` vs `non_judge` khi có TK `judge_only` độc quyền (BUG-138).

        `disjoint=True` khi có ít nhất 1 tài khoản mang `exclusive_for_allowed_steps=True` cho `judge`
        và MỌI tài khoản chủ sở hữu `judge` đều chỉ cho phép duy nhất bước `judge`
        (`policy_allowed_steps_set == {"judge"}`), bảo đảm 2 tập tài khoản hoàn toàn không giao nhau.
        """
        cur_now = time.time() if now is None else float(now)
        judge_chain = self.models_chain_for_step("judge", allow_all_accounts=False)
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=cur_now)
            unlocked_eps = [ep for ep in self._endpoints if not ep.manual_locked]
            owners = self._step_exclusive_owner_urls_unlocked("judge")
            is_disjoint = bool(owners) and all(
                ep.policy_allowed_steps_set == {"judge"}
                for ep in self._endpoints
                if ep.base_url in owners
            )
            if not unlocked_eps:
                return {
                    "disjoint": is_disjoint,
                    "judge_endpoints": 0,
                    "non_judge_endpoints": 0,
                    "unlocked_endpoints": 0,
                }
            if judge_chain:
                judge_eps = sum(
                    1
                    for ep in unlocked_eps
                    if any(
                        self._is_endpoint_eligible_for_step_policy_unlocked(
                            ep, m, "judge", allow_all_accounts=False
                        )
                        for m in judge_chain
                    )
                )
            else:
                judge_eps = sum(
                    1
                    for ep in unlocked_eps
                    if self._is_endpoint_eligible_for_step_policy_unlocked(ep, None, "judge")
                )
            non_judge_eps = (
                sum(
                    1
                    for ep in unlocked_eps
                    if ep.base_url not in owners and ep.policy_allowed_steps_set != {"judge"}
                )
                if is_disjoint
                else len(unlocked_eps)
            )
            return {
                "disjoint": is_disjoint,
                "judge_endpoints": judge_eps,
                "non_judge_endpoints": non_judge_eps,
                "unlocked_endpoints": len(unlocked_eps),
            }

    def has_busy_or_waiting_judge_endpoint(
        self,
        exclude_stems: set[str] | None = None,
        now: float | None = None,
    ) -> bool:
        """Trả True nếu đang có bài chính/rerun chờ hoặc chiếm hết tài khoản chấm G-Eval (BUG-139).

        Giúp đợt chấm bù G-Eval song song nhường ưu tiên tuyệt đối trên TK `judge_only` cho bài chính.
        """
        cur_now = time.time() if now is None else float(now)
        excl = set(exclude_stems or ())
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=cur_now)
            if int(getattr(self, "_high_priority_judge_waiters", 0) or 0) > 0:
                return True
            owners = self._step_exclusive_owner_urls_unlocked("judge")
            target_eps = (
                [ep for ep in self._endpoints if not ep.manual_locked and ep.base_url in owners]
                if owners
                else [
                    ep
                    for ep in self._endpoints
                    if not ep.manual_locked
                    and self._is_endpoint_eligible_for_step_policy_unlocked(ep, None, "judge")
                ]
            )
            if not target_eps:
                return False
            idle_or_ours = any(
                ep.in_flight == 0 or (excl and ep.active_stem in excl)
                for ep in target_eps
            )
            return not idle_or_ours

    def get_step_wait_info(
        self,
        step: str,
        *,
        models: list[str] | None = None,
        now: float | None = None,
        allow_all_accounts: bool | None = None,
    ) -> dict | None:
        """Kiểm tra xem `step` (vd `'judge'`) có đang bị chặn tạm thời trên MỌI tài khoản hợp lệ không (BUG-128).

        Trả về:
        - `None`: còn ít nhất 1 tài khoản sẵn sàng chạy ngay (hoặc đã đến giờ thăm dò hồi phục).
        - `{"recoverable": True, "kind": ..., "remaining_s": ..., "unlock_at_epoch": ..., "unlock_at_vi": ..., "label": ..., "reason": ...}`:
          toàn bộ tài khoản hợp lệ đều đang tạm nghỉ có hẹn giờ (mất Thinking 10p, hạ cấp, từ chối, 429, khóa tạm hẹn giờ).
        - `{"recoverable": False, "kind": ..., "label": ..., "reason": ...}`:
          toàn bộ tài khoản hợp lệ cần can thiệp tay (hết cookie, mất kết nối, 401/403, khóa tạm vô thời hạn, tắt model).
        """
        cur_wall = time.time() if now is None else float(now)
        norm_step = str(step or "").strip().lower()
        eff_all = self._is_judge_all_accounts_effective(norm_step, allow_all_accounts)
        chain = [
            str(m).strip()
            for m in (models or self.models_chain_for_step(norm_step, allow_all_accounts=eff_all))
            if str(m or "").strip()
        ]
        with self._pool_lock:
            self._sync_manual_locks_unlocked(now=cur_wall)
            if not self._endpoints or not chain:
                return {
                    "recoverable": False,
                    "kind": "no_endpoint",
                    "label": "",
                    "reason": "Chưa cấu hình tài khoản Proxy hoặc model hợp lệ.",
                }
            now_m = time.monotonic()
            owners = set() if eff_all else self._step_exclusive_owner_urls_unlocked(norm_step)
            step_eps = [
                (idx, ep)
                for idx, ep in enumerate(self._endpoints, start=1)
                if (not owners or ep.base_url in owners)
                and self._is_endpoint_allowed_for_step_unlocked(ep, norm_step)
            ]
            if not step_eps:
                return {
                    "recoverable": False,
                    "kind": "policy_blocked",
                    "label": "",
                    "reason": self._summarize_disabled_endpoints_error(
                        chain[0], step=norm_step, allow_all_accounts=eff_all
                    ),
                }

            earliest_wait: dict | None = None
            hard_blocker: dict | None = None

            def _offer_wait(kind: str, rem_s: float, wall_ts: float, label: str, reason: str) -> None:
                nonlocal earliest_wait
                rem = max(0.0, float(rem_s))
                if earliest_wait is None or rem < earliest_wait["remaining_s"]:
                    earliest_wait = {
                        "recoverable": True,
                        "kind": kind,
                        "remaining_s": round(rem, 1),
                        "unlock_at_epoch": round(wall_ts, 3),
                        "unlock_at_vi": format_unlock_at_vi(wall_ts, now=cur_wall),
                        "label": label,
                        "reason": reason,
                    }

            for idx, ep in step_eps:
                short_lbl = _proxy_short_tag(ep.base_url, idx)
                if ep.policy_label:
                    short_lbl = f"{short_lbl} ({ep.policy_label})"
                if ep.manual_locked:
                    ue = ep.manual_unlock_at_epoch
                    if ue is not None and float(ue) > cur_wall:
                        _offer_wait(
                            "manual_locked",
                            float(ue) - cur_wall,
                            float(ue),
                            short_lbl,
                            ep.manual_lock_note or f"{short_lbl} đang khóa tạm hẹn giờ",
                        )
                    elif hard_blocker is None:
                        hard_blocker = {
                            "recoverable": False,
                            "kind": "manual_locked",
                            "label": short_lbl,
                            "reason": f"{short_lbl} đang bị khóa tạm (chưa hẹn giờ mở).",
                        }
                    continue

                if ep.disabled_reason and ep.disabled_kind not in ("downgrade", "missing_reasoning"):
                    if hard_blocker is None:
                        hard_blocker = {
                            "recoverable": False,
                            "kind": ep.disabled_kind or "disabled",
                            "label": short_lbl,
                            "reason": ep.disabled_reason,
                        }
                    continue

                eligible_models = [
                    m for m in chain if not self._is_endpoint_policy_disabled_for_model_unlocked(ep, m)
                ]
                if not eligible_models:
                    if hard_blocker is None:
                        hard_blocker = {
                            "recoverable": False,
                            "kind": "policy_blocked",
                            "label": short_lbl,
                            "reason": f"Model '{chain[0]}' đang bị tắt trên {short_lbl}.",
                        }
                    continue

                for m in eligible_models:
                    # 1. Mất Thinking (kể cả khi unlocked_count == 1 đã lưu mốc đếm ngược)
                    mr_until = float(ep.missing_reasoning_cooldown_until_by_model.get(m, 0.0))
                    if mr_until > now_m:
                        mr_rem = mr_until - now_m
                        mr_wall = float(ep.missing_reasoning_cooldown_until_wall_by_model.get(m, cur_wall + mr_rem))
                        _offer_wait(
                            "missing_reasoning",
                            mr_rem,
                            mr_wall,
                            short_lbl,
                            ep.missing_reasoning_cooldown_reason_by_model.get(m) or ep.disabled_reason or "Mất Thinking (0 ký tự suy luận)",
                        )
                        continue
                    if ep.disabled_kind == "missing_reasoning" and m in ep.disabled_models and mr_until <= 0.0:
                        if hard_blocker is None:
                            hard_blocker = {
                                "recoverable": False,
                                "kind": "missing_reasoning",
                                "label": short_lbl,
                                "reason": ep.disabled_reason or "Thiếu Thinking",
                            }
                        continue

                    # 2. Hạ cấp model (downgrade)
                    dg_until = float(ep.downgrade_cooldown_until_by_model.get(m, 0.0))
                    if ep.disabled_kind == "downgrade" and m in ep.disabled_models:
                        if dg_until > now_m:
                            dg_rem = dg_until - now_m
                            dg_wall = float(ep.downgrade_cooldown_until_wall_by_model.get(m, cur_wall + dg_rem))
                            _offer_wait(
                                "downgrade",
                                dg_rem,
                                dg_wall,
                                short_lbl,
                                ep.downgrade_cooldown_reason_by_model.get(m) or ep.disabled_reason or "Hạ cấp model",
                            )
                            continue
                        if dg_until <= 0.0:
                            if hard_blocker is None:
                                hard_blocker = {
                                    "recoverable": False,
                                    "kind": "downgrade",
                                    "label": short_lbl,
                                    "reason": ep.disabled_reason or "Hạ cấp model",
                                }
                            continue

                    # 3. Tạm nghỉ từ chối 0-Thinking (refusal)
                    ref_until = float(ep.refusal_cooldown_until_by_model.get(m, 0.0))
                    if ref_until > now_m:
                        ref_rem = ref_until - now_m
                        ref_wall = float(ep.refusal_cooldown_until_wall_by_model.get(m, cur_wall + ref_rem))
                        _offer_wait(
                            "refusal",
                            ref_rem,
                            ref_wall,
                            short_lbl,
                            ep.refusal_cooldown_reason_by_model.get(m) or "Tạm nghỉ do từ chối 0-Thinking",
                        )
                        continue

                    # 4. Sẵn sàng chạy ngay (hoặc đã đến giờ thăm dò hồi phục)
                    return None

            if earliest_wait is not None:
                return earliest_wait
            return hard_blocker or {
                "recoverable": False,
                "kind": "unavailable",
                "label": "",
                "reason": self._summarize_disabled_endpoints_error(
                    chain[0], step=norm_step, allow_all_accounts=eff_all
                ),
            }

    def get_endpoints_status(self) -> list[dict]:
        with self._pool_lock:
            now_wall = time.time()
            self._sync_manual_locks_unlocked(now=now_wall)
            now = time.monotonic()
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            out: list[dict] = []
            for idx, ep in enumerate(self._endpoints, start=1):
                if ep.manual_locked:
                    meta = {
                        "locked_at": ep.manual_locked_at,
                        "locked_at_epoch": ep.manual_locked_at_epoch,
                        "unlock_at": ep.manual_unlock_at,
                        "unlock_at_epoch": ep.manual_unlock_at_epoch,
                        "note": ep.manual_lock_note,
                    }
                    unlock_rem = (
                        round(max(0.0, float(ep.manual_unlock_at_epoch) - now_wall), 1)
                        if ep.manual_unlock_at_epoch is not None
                        else None
                    )
                    out.append(
                        {
                            "index": idx,
                            "base_url": ep.base_url,
                            "label": ep.label,
                            "short_label": _proxy_short_tag(ep.base_url, idx),
                            "in_flight": ep.in_flight,
                            "active_stem": ep.active_stem if ep.in_flight > 0 else "",
                            "active_step": ep.active_step if ep.in_flight > 0 else "",
                            "active_model": ep.active_model if ep.in_flight > 0 else "",
                            "disabled": True,
                            "fully_disabled": True,
                            "disabled_kind": "manual_locked",
                            "disabled_reason": build_proxy_lock_reason(meta, now=now_wall),
                            "disabled_models": [],
                            "cooldown_remaining_s": 0.0,
                            "refusal_cooldown_remaining_s": 0.0,
                            "refusal_cooldown_until_epoch": None,
                            "refusal_cooldown_models": [],
                            "refusal_cooldown_state": "",
                            "refusal_cooldown_reason": "",
                            "downgrade_cooldown_remaining_s": 0.0,
                            "downgrade_cooldown_until_epoch": None,
                            "downgrade_cooldown_models": [],
                            "downgrade_cooldown_state": "",
                            "downgrade_cooldown_reason": "",
                            "missing_reasoning_cooldown_remaining_s": 0.0,
                            "missing_reasoning_cooldown_until_epoch": None,
                            "missing_reasoning_cooldown_models": [],
                            "missing_reasoning_cooldown_state": "",
                            "missing_reasoning_cooldown_reason": "",
                            "manual_locked": True,
                            "draining": ep.in_flight > 0,
                            "locked_at": ep.manual_locked_at,
                            "locked_at_epoch": ep.manual_locked_at_epoch,
                            "unlock_at": ep.manual_unlock_at,
                            "unlock_at_epoch": ep.manual_unlock_at_epoch,
                            "unlock_at_vi": format_unlock_at_vi(ep.manual_unlock_at_epoch, now=now_wall),
                            "unlock_remaining_s": unlock_rem,
                            "lock_note": ep.manual_lock_note,
                            **policy_to_status_fields(
                                self._endpoint_policy_dict_unlocked(ep),
                                tool40_rejected=ep.tool40_rejected,
                            ),
                        }
                    )
                    continue
                if not ep.disabled_reason:
                    fully_disabled = False
                elif ep.disabled_kind in ("downgrade", "missing_reasoning") and ep.disabled_models and primary_chain:
                    fully_disabled = all(
                        self._is_endpoint_disabled_for_model_unlocked(ep, m)
                        for m in primary_chain
                    )
                else:
                    fully_disabled = True
                ref_models: list[str] = []
                ref_max_rem = 0.0
                ref_max_wall: float | None = None
                ref_probing = False
                ref_ready_to_probe = False
                ref_reason = ""
                for rm, r_until in list(ep.refusal_cooldown_until_by_model.items()):
                    if r_until <= 0.0:
                        continue
                    ref_models.append(rm)
                    r_rem = max(0.0, float(r_until) - now)
                    if ep.refusal_probe_in_flight_by_model.get(rm, False):
                        ref_probing = True
                        if not ref_reason:
                            ref_reason = str(ep.refusal_cooldown_reason_by_model.get(rm, "") or "")
                    elif r_rem > 0.0:
                        if r_rem >= ref_max_rem:
                            ref_max_rem = r_rem
                            r_wall = float(ep.refusal_cooldown_until_wall_by_model.get(rm, now_wall + r_rem))
                            ref_max_wall = round(r_wall, 3)
                            ref_reason = str(ep.refusal_cooldown_reason_by_model.get(rm, "") or "")
                    else:
                        ref_ready_to_probe = True
                        if not ref_reason:
                            ref_reason = str(ep.refusal_cooldown_reason_by_model.get(rm, "") or "")
                if ref_probing:
                    ref_state = "probing"
                elif ref_max_rem > 0.0:
                    ref_state = "cooldown"
                elif ref_ready_to_probe:
                    ref_state = "ready_to_probe"
                else:
                    ref_state = ""
                dg_models: list[str] = []
                dg_max_rem = 0.0
                dg_max_wall: float | None = None
                dg_probing = False
                dg_ready_to_probe = False
                dg_reason = ""
                for dm, d_until in list(ep.downgrade_cooldown_until_by_model.items()):
                    if d_until <= 0.0:
                        continue
                    dg_models.append(dm)
                    d_rem = max(0.0, float(d_until) - now)
                    if ep.downgrade_probe_in_flight_by_model.get(dm, False):
                        dg_probing = True
                        if not dg_reason:
                            dg_reason = str(ep.downgrade_cooldown_reason_by_model.get(dm, "") or "")
                    elif d_rem > 0.0:
                        if d_rem >= dg_max_rem:
                            dg_max_rem = d_rem
                            d_wall = float(ep.downgrade_cooldown_until_wall_by_model.get(dm, now_wall + d_rem))
                            dg_max_wall = round(d_wall, 3)
                            dg_reason = str(ep.downgrade_cooldown_reason_by_model.get(dm, "") or "")
                    else:
                        dg_ready_to_probe = True
                        if not dg_reason:
                            dg_reason = str(ep.downgrade_cooldown_reason_by_model.get(dm, "") or "")
                if dg_probing:
                    dg_state = "probing"
                elif dg_max_rem > 0.0:
                    dg_state = "cooldown"
                elif dg_ready_to_probe:
                    dg_state = "ready_to_probe"
                elif ep.disabled_kind == "downgrade":
                    dg_state = "static"
                    dg_models = sorted(ep.disabled_models)
                    dg_reason = ep.disabled_reason
                else:
                    dg_state = ""
                mr_models: list[str] = []
                mr_max_rem = 0.0
                mr_max_wall: float | None = None
                mr_probing = False
                mr_ready_to_probe = False
                mr_reason = ""
                for mm, m_until in list(ep.missing_reasoning_cooldown_until_by_model.items()):
                    if m_until <= 0.0:
                        continue
                    mr_models.append(mm)
                    m_rem = max(0.0, float(m_until) - now)
                    if ep.missing_reasoning_probe_in_flight_by_model.get(mm, False):
                        mr_probing = True
                        if not mr_reason:
                            mr_reason = str(ep.missing_reasoning_cooldown_reason_by_model.get(mm, "") or "")
                    elif m_rem > 0.0:
                        if m_rem >= mr_max_rem:
                            mr_max_rem = m_rem
                            m_wall = float(ep.missing_reasoning_cooldown_until_wall_by_model.get(mm, now_wall + m_rem))
                            mr_max_wall = round(m_wall, 3)
                            mr_reason = str(ep.missing_reasoning_cooldown_reason_by_model.get(mm, "") or "")
                    else:
                        mr_ready_to_probe = True
                        if not mr_reason:
                            mr_reason = str(ep.missing_reasoning_cooldown_reason_by_model.get(mm, "") or "")
                if mr_probing:
                    mr_state = "probing"
                elif mr_max_rem > 0.0:
                    mr_state = "cooldown"
                elif mr_ready_to_probe:
                    mr_state = "ready_to_probe"
                elif ep.disabled_kind == "missing_reasoning":
                    mr_state = "static"
                    mr_models = sorted(ep.disabled_models)
                    mr_reason = ep.disabled_reason
                else:
                    mr_state = ""
                out.append(
                    {
                        "index": idx,
                        "base_url": ep.base_url,
                        "label": ep.label,
                        "short_label": _proxy_short_tag(ep.base_url, idx),
                        "in_flight": ep.in_flight,
                        "active_stem": ep.active_stem if ep.in_flight > 0 else "",
                        "active_step": ep.active_step if ep.in_flight > 0 else "",
                        "active_model": ep.active_model if ep.in_flight > 0 else "",
                        "disabled": bool(ep.disabled_reason),
                        "fully_disabled": fully_disabled,
                        "disabled_kind": ep.disabled_kind,
                        "disabled_reason": ep.disabled_reason,
                        "disabled_models": sorted(ep.disabled_models),
                        "cooldown_remaining_s": round(max(0.0, ep.rate_limited_until - now), 1),
                        "refusal_cooldown_remaining_s": round(ref_max_rem, 1),
                        "refusal_cooldown_until_epoch": ref_max_wall,
                        "refusal_cooldown_models": sorted(ref_models),
                        "refusal_cooldown_state": ref_state,
                        "refusal_cooldown_reason": ref_reason,
                        "downgrade_cooldown_remaining_s": round(dg_max_rem, 1),
                        "downgrade_cooldown_until_epoch": dg_max_wall,
                        "downgrade_cooldown_models": sorted(dg_models),
                        "downgrade_cooldown_state": dg_state,
                        "downgrade_cooldown_reason": dg_reason,
                        "missing_reasoning_cooldown_remaining_s": round(mr_max_rem, 1),
                        "missing_reasoning_cooldown_until_epoch": mr_max_wall,
                        "missing_reasoning_cooldown_models": sorted(mr_models),
                        "missing_reasoning_cooldown_state": mr_state,
                        "missing_reasoning_cooldown_reason": mr_reason,
                        "manual_locked": False,
                        "draining": False,
                        "locked_at": "",
                        "locked_at_epoch": 0.0,
                        "unlock_at": "",
                        "unlock_at_epoch": None,
                        "unlock_at_vi": "",
                        "unlock_remaining_s": None,
                        "lock_note": "",
                        **policy_to_status_fields(
                            self._endpoint_policy_dict_unlocked(ep),
                            tool40_rejected=ep.tool40_rejected,
                        ),
                    }
                )
            return out

    def _all_configured_models(self) -> list[str]:
        chain: list[str] = []
        for m in [self.model, *self.fallback_models]:
            if m and m not in chain:
                chain.append(m)
        for m in self.model_by_step.values():
            if m and m not in chain:
                chain.append(m)
        for fb_list in self.fallback_models_by_step.values():
            for m in fb_list:
                if m and m not in chain:
                    chain.append(m)
        return chain

    def _has_available_key(self, model: str | None = None) -> bool:  # noqa: ARG002
        if not (self.base_urls and self.model):
            return False
        return self.has_any_healthy_endpoint()

    def get_earliest_outage_remaining_s(self, step: str | None = None) -> float:  # noqa: ARG002
        return 0.0

    def models_chain_for_step(
        self,
        step: str,
        *,
        allow_all_accounts: bool | None = None,
    ) -> list[str]:
        if self._is_judge_all_accounts_effective(step, allow_all_accounts):
            # BUG-140: Khi huy động toàn bộ TK mở cho bước `judge`, mỗi TK dùng model chính tốt nhất
            # của mình (Pro/Ultra: model chính -> fallback; Edu tắt model chính -> tự trượt sang everyday-help).
            chain: list[str] = []
            step_primary = self.model_by_step.get(step)
            step_fbs = self.fallback_models_by_step.get(step, self.fallback_models)
            for m in (self.model, *self.fallback_models, step_primary, *step_fbs):
                if m and m not in chain:
                    chain.append(m)
            return chain
        primary = self.model_by_step.get(step) or self.model
        fbs = self.fallback_models_by_step.get(step, self.fallback_models)
        chain = [primary]
        for m in fbs:
            if m and m not in chain:
                chain.append(m)
        return chain

    def _reasoning_effort_for_step(self, step: str, model: str | None = None) -> str | None:
        if model:
            m_key = _strip_model_prefix(model)
            override = self.reasoning_effort_by_model.get(m_key)
            if isinstance(override, str):
                norm = _normalize_reasoning_effort(override)
                if norm:
                    return norm
            elif isinstance(override, dict):
                raw_m = override.get(step)
                if raw_m is None and step == "label_extract":
                    raw_m = override.get("extract") or override.get("label")
                if raw_m is None:
                    raw_m = override.get("default") or override.get("*")
                if raw_m is not None:
                    return _normalize_reasoning_effort(raw_m)
        raw = self.reasoning_effort_map.get(step)
        if raw is None and step == "label_extract":
            raw = self.reasoning_effort_map.get("extract") or self.reasoning_effort_map.get("label")
        return _normalize_reasoning_effort(raw)

    def _has_candidate_endpoint(
        self,
        exclude_urls: set[str],
        pin_url: str | None = None,
        for_model: str | None = None,
        for_step: str | None = None,
        require_non_tool40: bool = False,
    ) -> bool:
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            unlocked_count = sum(1 for ep in self._endpoints if not ep.manual_locked)
            if unlocked_count == 0:
                return False
            now_m = time.monotonic()
            for ep in self._endpoints:
                if ep.manual_locked:
                    continue
                if ep.base_url in exclude_urls:
                    continue
                if pin_url is not None and ep.base_url != pin_url:
                    continue
                if require_non_tool40 and ep.tool40_rejected:
                    continue
                if not self._is_endpoint_eligible_for_step_policy_unlocked(ep, for_model, for_step):
                    continue
                if (
                    unlocked_count > 1
                    and self._is_endpoint_runtime_disabled_for_model_unlocked(ep, for_model)
                    and not self._is_endpoint_downgrade_probe_ready_unlocked(ep, for_model, now_m)
                    and not self._is_endpoint_missing_reasoning_probe_ready_unlocked(ep, for_model, now_m)
                ):
                    continue
                return True
            return False

    def _has_candidate_for_models(
        self,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        *,
        pin_url: str | None = None,
        pin_model: str | None = None,
        for_step: str | None = None,
    ) -> bool:
        models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
        if not models_to_check:
            return False
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            unlocked_count = sum(1 for ep in self._endpoints if not ep.manual_locked)
            if unlocked_count == 0:
                return False
            now_m = time.monotonic()
            for m in models_to_check:
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.manual_locked:
                        continue
                    if ep.base_url in ex:
                        continue
                    if pin_url is not None and ep.base_url != pin_url:
                        continue
                    if not self._is_endpoint_eligible_for_step_policy_unlocked(ep, m, for_step):
                        continue
                    if (
                        unlocked_count > 1
                        and self._is_endpoint_runtime_disabled_for_model_unlocked(ep, m)
                        and not (
                            pin_model is None
                            and (
                                self._is_endpoint_downgrade_probe_ready_unlocked(ep, m, now_m)
                                or self._is_endpoint_missing_reasoning_probe_ready_unlocked(ep, m, now_m)
                            )
                        )
                    ):
                        continue
                    return True
            return False

    def _has_ready_alternate_endpoint(
        self,
        *,
        exclude_urls: set[str],
        other_than: str,
        for_model: str | None = None,
        for_step: str | None = None,
    ) -> bool:
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            unlocked_count = sum(1 for ep in self._endpoints if not ep.manual_locked)
            if unlocked_count <= 1:
                return False
            now = time.monotonic()
            for ep in self._endpoints:
                if ep.manual_locked:
                    continue
                if ep.base_url == other_than or ep.base_url in exclude_urls:
                    continue
                if self._is_endpoint_disabled_for_model_unlocked(ep, for_model, for_step):
                    continue
                if for_model and self._is_endpoint_refusal_skipped_unlocked(ep, for_model, now)[0]:
                    continue
                if ep.in_flight == 0 and ep.next_dispatch_ts <= now + 3.0:
                    return True
            return False

    def _has_ready_alternate_for_models(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        other_than: str,
        for_step: str | None = None,
    ) -> bool:
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            unlocked_count = sum(1 for ep in self._endpoints if not ep.manual_locked)
            if unlocked_count <= 1:
                return False
            now = time.monotonic()
            models_list = [m for m in candidate_models if m]
            for m_idx, m in enumerate(models_list):
                has_later = m_idx + 1 < len(models_list)
                if has_later:
                    skip_outage, _ = self._is_model_congestion_skipped_unlocked(m, now)
                    if skip_outage:
                        continue
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.manual_locked:
                        continue
                    if ep.base_url == other_than or ep.base_url in ex:
                        continue
                    if self._is_endpoint_disabled_for_model_unlocked(ep, m, for_step):
                        continue
                    if self._is_endpoint_refusal_skipped_unlocked(ep, m, now)[0]:
                        continue
                    if ep.in_flight == 0 and ep.next_dispatch_ts <= now + 3.0:
                        return True
            return False

    def _apply_endpoint_cooldown(
        self,
        ep: _ProxyEndpointState | None,
        cooldown_s: float,
        *,
        rate_limited: bool = False,
    ) -> None:
        if ep is None or cooldown_s <= 0.0:
            return
        with self._pool_lock:
            until = time.monotonic() + float(cooldown_s)
            if until > ep.next_dispatch_ts:
                ep.next_dispatch_ts = until
            if rate_limited and until > ep.rate_limited_until:
                ep.rate_limited_until = until
            self._pool_cond.notify_all()

    def _acquire_endpoint(
        self,
        *,
        exclude_urls: set[str],
        pin_url: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
        for_model: str | None = None,
    ) -> tuple[_ProxyEndpointState | None, float]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh cho 1 model cụ thể (giữ tương thích ngược)."""
        m = str(for_model or self.model or "")
        ep, _, wait_s = self._acquire_endpoint_for_models(
            candidate_models=[m],
            excluded_by_model={m: set(exclude_urls)},
            pin_url=pin_url,
            pin_model=m if pin_url is not None else None,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, wait_s

    def _acquire_endpoint_for_models(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh kèm model tốt nhất khả dụng (giữ tương thích ngược 3-tuple)."""
        ep, chosen_model, wait_s, _ = self._acquire_endpoint_for_models_ex(
            candidate_models=candidate_models,
            excluded_by_model=excluded_by_model,
            pin_url=pin_url,
            pin_model=pin_model,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, chosen_model, wait_s

    def _acquire_endpoint_for_models_ex(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float, bool]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh kèm model tốt nhất khả dụng (giữ tương thích ngược 4-tuple)."""
        ep, chosen_model, wait_s, acquired_is_probe, _ = self._acquire_endpoint_with_probes(
            candidate_models=candidate_models,
            excluded_by_model=excluded_by_model,
            pin_url=pin_url,
            pin_model=pin_model,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, chosen_model, wait_s, acquired_is_probe

    def _acquire_endpoint_with_probes(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float, bool, bool]:
        """Giữ tương thích ngược 5-tuple cho caller cũ."""
        ep, chosen_model, wait_s, is_probe, is_ep_probe, _ = self._acquire_endpoint_full(
            candidate_models=candidate_models,
            excluded_by_model=excluded_by_model,
            pin_url=pin_url,
            pin_model=pin_model,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, chosen_model, wait_s, is_probe, is_ep_probe

    def _acquire_endpoint_full(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float, bool, bool, bool]:
        """Giữ tương thích ngược 6-tuple cho caller cũ."""
        ep, chosen_model, wait_s, is_probe, is_ep_probe, is_dg_probe, _ = self._acquire_endpoint_all_probes(
            candidate_models=candidate_models,
            excluded_by_model=excluded_by_model,
            pin_url=pin_url,
            pin_model=pin_model,
            prefer_other_than=prefer_other_than,
            cancel_ev=cancel_ev,
            active_stem=active_stem,
            active_step=active_step,
        )
        return ep, chosen_model, wait_s, is_probe, is_ep_probe, is_dg_probe

    def _acquire_endpoint_all_probes(
        self,
        *,
        candidate_models: list[str],
        excluded_by_model: dict[str, set[str]],
        pin_url: str | None = None,
        pin_model: str | None = None,
        prefer_other_than: str | None = None,
        cancel_ev: threading.Event | None = None,
        active_stem: str = "",
        active_step: str = "",
    ) -> tuple[_ProxyEndpointState | None, str, float, bool, bool, bool, bool]:
        """Giành độc quyền 1 endpoint Proxy đang rảnh kèm model tốt nhất khả dụng và 4 cờ thăm dò phục hồi
        `(ep, chosen_model, wait_s, acquired_is_model_probe, acquired_is_ep_refusal_probe, acquired_is_dg_probe, acquired_is_mr_probe)`.

        - Luôn ưu tiên tài khoản khỏe đang rảnh cho model chính (`candidate_models[0]`) trước.
        - Khi model chính đang mở mạch ngắt nghẽn toàn pool (`BUG-117`) và còn model dự phòng khả dụng,
          toàn bộ các tài khoản tự động trượt thẳng sang model dự phòng (0 giây chờ oan); khi hết hạ nhiệt,
          chỉ thả đúng 1 lượt thăm dò (`acquired_is_probe=True`) ưu tiên tài khoản không dính hạ nhiệt từ chối.
        - Khi 1 tài khoản cá biệt đang tạm nghỉ do từ chối 0-Thinking (`BUG-119`) trong khi vẫn còn tài khoản
          khỏe khác cho model đó, các worker bỏ qua tài khoản đang tạm nghỉ và chờ tài khoản khỏe thay vì đẩy
          tiếp vào tài khoản hỏng; khi hết hạn tạm nghỉ, chỉ thả đúng 1 lượt thăm dò (`acquired_is_ep_probe=True`).
        - Khi 1 tài khoản đang tạm nghỉ do hạ cấp `downgrade` (`BUG-124`) đã hết hạ nhiệt (`15p/30p/60p`),
          chỉ thả đúng 1 lượt thăm dò hồi phục (`acquired_is_dg_probe=True`) về model chính.
        - Khi 1 tài khoản đang tạm nghỉ do mất Thinking `missing_reasoning` (`BUG-128`) đã hết 10 phút (`600s`),
          chỉ thả đúng 1 lượt thăm dò hồi phục (`acquired_is_mr_probe=True`).
        - Khi mọi tài khoản model chính đều đang bận (`in_flight > 0`) hoặc đang hạ nhiệt 429,
          ngay lập tức phân phối luồng sang tài khoản dự phòng đang rảnh (`BUG-104`).
        - Tuyệt đối không hạ cấp oan một tài khoản còn khỏe ở model ưu tiên cao hơn khi model đó không nghẽn.
        """
        chosen: _ProxyEndpointState | None = None
        chosen_model = ""
        wait_s = 0.0
        acquired_is_probe = False
        acquired_is_ep_probe = False
        acquired_is_dg_probe = False
        acquired_is_mr_probe = False
        is_judge_call = str(active_step or "").strip().lower() == "judge"
        is_low_prio_judge = is_judge_call and is_judge_backfill_context()
        is_high_prio_judge = is_judge_call and not is_low_prio_judge
        while True:
            chosen = None
            chosen_model = ""
            wait_s = 0.0
            acquired_is_probe = False
            acquired_is_ep_probe = False
            acquired_is_dg_probe = False
            acquired_is_mr_probe = False
            with self._pool_lock:
                if is_high_prio_judge:
                    self._high_priority_judge_waiters = int(getattr(self, "_high_priority_judge_waiters", 0) or 0) + 1
                try:
                    while True:
                        check_not_cancelled(cancel_ev)
                        if is_low_prio_judge and int(getattr(self, "_high_priority_judge_waiters", 0) or 0) > 0:
                            self._pool_cond.wait(timeout=0.15)
                            continue
                        self._sync_manual_locks_unlocked()
                        n = len(self._endpoints)
                        unlocked_count = sum(1 for ep in self._endpoints if not ep.manual_locked)
                        models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
                        if n == 0 or unlocked_count == 0 or not models_to_check:
                            return None, "", 0.0, False, False, False, False
                        start = self._rr_cursor % n
                        ordered = [self._endpoints[(start + i) % n] for i in range(n)]
                        now = time.monotonic()

                        eligible_by_model: list[
                            tuple[
                                str,
                                list[_ProxyEndpointState],
                                list[_ProxyEndpointState],
                                set[str],
                                list[_ProxyEndpointState],
                                set[str],
                                set[str],
                            ]
                        ] = []
                        for m in models_to_check:
                            ex = excluded_by_model.get(m) or set()
                            eligible: list[_ProxyEndpointState] = []
                            dg_probe_urls: set[str] = set()
                            mr_probe_urls: set[str] = set()
                            for ep in ordered:
                                if ep.manual_locked or ep.base_url in ex or (pin_url is not None and ep.base_url != pin_url):
                                    continue
                                if not self._is_endpoint_eligible_for_step_policy_unlocked(ep, m, active_step):
                                    continue
                                if unlocked_count > 1 and self._is_endpoint_runtime_disabled_for_model_unlocked(ep, m):
                                    if pin_model is None and self._is_endpoint_downgrade_probe_ready_unlocked(ep, m, now):
                                        dg_probe_urls.add(ep.base_url)
                                    elif pin_model is None and self._is_endpoint_missing_reasoning_probe_ready_unlocked(ep, m, now):
                                        mr_probe_urls.add(ep.base_url)
                                    else:
                                        continue
                                eligible.append(ep)
                            active_eps: list[_ProxyEndpointState] = []
                            ep_probe_urls: set[str] = set()
                            cooling_eps: list[_ProxyEndpointState] = []
                            for ep in eligible:
                                skip_ref, is_ep_probe_cand = self._is_endpoint_refusal_skipped_unlocked(ep, m, now)
                                if skip_ref:
                                    cooling_eps.append(ep)
                                else:
                                    active_eps.append(ep)
                                    if is_ep_probe_cand:
                                        ep_probe_urls.add(ep.base_url)
                            eligible_by_model.append(
                                (m, eligible, active_eps, ep_probe_urls, cooling_eps, dg_probe_urls, mr_probe_urls)
                            )

                        any_eligible = False
                        seen_higher_model_urls: set[str] = set()
                        probe_candidate_models: set[str] = set()
                        ep_probe_urls_by_model: dict[str, set[str]] = {}
                        dg_probe_urls_by_model: dict[str, set[str]] = {}
                        mr_probe_urls_by_model: dict[str, set[str]] = {}
                        ready_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []
                        cooldown_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []
                        refusal_fallback_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []

                        for m_idx, (m, eligible, active_eps, ep_probe_urls, cooling_eps, dg_probe_urls, mr_probe_urls) in enumerate(eligible_by_model):
                            if eligible:
                                any_eligible = True
                            if ep_probe_urls:
                                ep_probe_urls_by_model[m] = ep_probe_urls
                            if dg_probe_urls:
                                dg_probe_urls_by_model[m] = dg_probe_urls
                            if mr_probe_urls:
                                mr_probe_urls_by_model[m] = mr_probe_urls
                            has_later_eligible = any(
                                bool(eligible_by_model[j][1])
                                for j in range(m_idx + 1, len(eligible_by_model))
                            )
                            if pin_model is None and has_later_eligible:
                                skip_outage, is_probe_cand = self._is_model_congestion_skipped_unlocked(m, now)
                                if skip_outage:
                                    # Model đang trong thời gian hạ nhiệt nghẽn (hoặc đã có 1 luồng đang thăm dò):
                                    # bỏ qua và KHÔNG khóa seen_higher_model_urls để toàn bộ tài khoản chạy thẳng model phụ.
                                    continue
                                if is_probe_cand:
                                    probe_candidate_models.add(m)

                            if active_eps:
                                model_eps = active_eps
                                is_refusal_fallback = False
                            elif cooling_eps:
                                has_later_active = (
                                    pin_model is None
                                    and self.fallback_on_transient_errors
                                    and any(
                                        bool(eligible_by_model[j][2])
                                        for j in range(m_idx + 1, len(eligible_by_model))
                                    )
                                )
                                if has_later_active:
                                    continue
                                model_eps = cooling_eps
                                is_refusal_fallback = True
                            else:
                                continue

                            # Chỉ lấy các tài khoản KHÔNG thuộc tầng model ưu tiên cao hơn đang hoạt động
                            tier_eps = (
                                model_eps
                                if not seen_higher_model_urls
                                else [ep for ep in model_eps if ep.base_url not in seen_higher_model_urls]
                            )
                            if not is_refusal_fallback:
                                # Giữ bảo toàn BUG-104 & BUG-106: khi tầng model này vẫn còn tài khoản khỏe,
                                # không hạ cấp oan các tài khoản chưa bị cách ly vĩnh viễn của model này sang model thấp hơn.
                                for ep_all in ordered:
                                    if (
                                        not ep_all.manual_locked
                                        and self._is_endpoint_eligible_for_step_policy_unlocked(ep_all, m, active_step)
                                        and (
                                            unlocked_count == 1
                                            or not self._is_endpoint_runtime_disabled_for_model_unlocked(ep_all, m)
                                            or (pin_model is None and (ep_all.base_url in dg_probe_urls or ep_all.base_url in mr_probe_urls))
                                        )
                                    ):
                                        seen_higher_model_urls.add(ep_all.base_url)
                            else:
                                for ep in eligible:
                                    seen_higher_model_urls.add(ep.base_url)
                            idle_tier = [ep for ep in tier_eps if ep.in_flight == 0]
                            if not idle_tier:
                                continue
                            if is_refusal_fallback:
                                refusal_fallback_tiers.append((m, idle_tier))
                            else:
                                ready_idle = [ep for ep in idle_tier if ep.rate_limited_until <= now]
                                if ready_idle:
                                    ready_tiers.append((m, ready_idle))
                                else:
                                    cooldown_tiers.append((m, idle_tier))

                        if not any_eligible:
                            return None, "", 0.0, False, False, False, False

                        picked_pair: tuple[str, list[_ProxyEndpointState]] | None = None
                        if ready_tiers:
                            picked_pair = ready_tiers[0]
                            norm_step = str(active_step or "").strip().lower()
                            # BUG-123: Khi có tài khoản phân vai (vd TK Edu `judge_only` hoặc `custom`) đang rảnh & sẵn sàng
                            # với `prefer_for_allowed_steps=true` cho đúng bước hiện tại, ưu tiên giao bước đó
                            # cho tài khoản phân vai trước để giữ TK Pro rảnh cho bài chính và tiết kiệm quota model chính.
                            # Khi tài khoản phụ đang bận (`in_flight > 0`), TK Pro lập tức nhận việc (0s chờ).
                            if (
                                norm_step
                                and pin_url is None
                                and pin_model is None
                                and ready_tiers[0][0] not in probe_candidate_models
                            ):
                                for tm, teps in ready_tiers:
                                    pref_eps = [
                                        e
                                        for e in teps
                                        if e.policy_prefer_for_allowed_steps
                                        and norm_step in e.policy_allowed_steps_set
                                        and (not prefer_other_than or e.base_url != prefer_other_than)
                                        and e.next_dispatch_ts <= now + 3.0
                                    ]
                                    if pref_eps:
                                        picked_pair = (tm, pref_eps)
                                        break
                            if prefer_other_than and len(ready_tiers) > 1 and picked_pair is ready_tiers[0]:
                                t0_eps = ready_tiers[0][1]
                                if all(
                                    e.base_url == prefer_other_than and e.next_dispatch_ts > now + 3.0
                                    for e in t0_eps
                                ):
                                    for tm, teps in ready_tiers[1:]:
                                        alt_now = [
                                            e
                                            for e in teps
                                            if e.base_url != prefer_other_than and e.next_dispatch_ts <= now + 3.0
                                        ]
                                        if alt_now:
                                            picked_pair = (tm, alt_now)
                                            break
                        elif cooldown_tiers:
                            best_ep_global: _ProxyEndpointState | None = None
                            best_m_global = ""
                            best_key: tuple[float, int] | None = None
                            for t_idx, (tm, teps) in enumerate(cooldown_tiers):
                                for ep in teps:
                                    k = (max(now, ep.next_dispatch_ts), t_idx)
                                    if best_key is None or k < best_key:
                                        best_key = k
                                        best_ep_global = ep
                                        best_m_global = tm
                            if best_ep_global is not None:
                                picked_pair = (best_m_global, [best_ep_global])
                        elif refusal_fallback_tiers:
                            best_ref_ep: _ProxyEndpointState | None = None
                            best_ref_m = ""
                            best_ref_key: tuple[float, int] | None = None
                            for t_idx, (tm, teps) in enumerate(refusal_fallback_tiers):
                                for ep in teps:
                                    k = (float(ep.refusal_cooldown_until_by_model.get(tm, 0.0)), t_idx)
                                    if best_ref_key is None or k < best_ref_key:
                                        best_ref_key = k
                                        best_ref_ep = ep
                                        best_ref_m = tm
                            if best_ref_ep is not None:
                                picked_pair = (best_ref_m, [best_ref_ep])

                        if picked_pair is not None:
                            chosen_model, pool_pick = picked_pair
                            ep_probe_set = ep_probe_urls_by_model.get(chosen_model) or set()
                            dg_probe_set = dg_probe_urls_by_model.get(chosen_model) or set()
                            mr_probe_set = mr_probe_urls_by_model.get(chosen_model) or set()
                            if prefer_other_than and len(pool_pick) > 1:
                                alt_idle = [ep for ep in pool_pick if ep.base_url != prefer_other_than]
                                if alt_idle:
                                    pool_pick = alt_idle
                            if prefer_other_than and (ep_probe_set or dg_probe_set or mr_probe_set) and len(pool_pick) > 1:
                                non_probe = [
                                    ep
                                    for ep in pool_pick
                                    if ep.base_url not in ep_probe_set
                                    and ep.base_url not in dg_probe_set
                                    and ep.base_url not in mr_probe_set
                                ]
                                if non_probe:
                                    pool_pick = non_probe
                            if chosen_model in probe_candidate_models and len(pool_pick) > 1:
                                clean_for_probe = [
                                    ep
                                    for ep in pool_pick
                                    if not ep.tool40_rejected
                                    and ep.base_url not in dg_probe_set
                                    and ep.base_url not in mr_probe_set
                                    and not any(float(u) > now for u in ep.refusal_cooldown_until_by_model.values())
                                ]
                                if not clean_for_probe:
                                    clean_for_probe = [
                                        ep
                                        for ep in pool_pick
                                        if not any(float(u) > now for u in ep.refusal_cooldown_until_by_model.values())
                                    ]
                                if clean_for_probe:
                                    pool_pick = clean_for_probe
                            chosen = min(pool_pick, key=lambda ep: max(now, ep.next_dispatch_ts))
                            idx_chosen = self._endpoints.index(chosen)
                            self._rr_cursor = (idx_chosen + 1) % n
                            chosen.in_flight += 1
                            chosen.active_stem = active_stem
                            chosen.active_step = active_step
                            chosen.active_model = str(chosen_model or "")
                            if chosen_model in probe_candidate_models:
                                self._model_outage_probe_in_flight[chosen_model] = True
                                acquired_is_probe = True
                            if chosen.base_url in ep_probe_set:
                                chosen.refusal_probe_in_flight_by_model[chosen_model] = True
                                acquired_is_ep_probe = True
                            if chosen.base_url in dg_probe_set:
                                chosen.downgrade_probe_in_flight_by_model[chosen_model] = True
                                acquired_is_dg_probe = True
                            if chosen.base_url in mr_probe_set:
                                chosen.missing_reasoning_probe_in_flight_by_model[chosen_model] = True
                                acquired_is_mr_probe = True
                            if self.min_interval_s <= 0.0 and (not self.jitter_s or self.jitter_s[1] <= 0.0):
                                wait_s = 0.0
                            else:
                                jitter = random.uniform(self.jitter_s[0], self.jitter_s[1]) if self.jitter_s else 0.0
                                global_floor = (
                                    self._next_global_dispatch_ts
                                    if (unlocked_count > 1 and self.min_interval_s > 0.0)
                                    else 0.0
                                )
                                scheduled = max(now, chosen.next_dispatch_ts, global_floor)
                                wait_s = max(0.0, scheduled - now)
                                chosen.next_dispatch_ts = scheduled + self.min_interval_s + jitter
                                if unlocked_count > 1 and self.min_interval_s > 0.0:
                                    stagger_s = min(4.0, self.min_interval_s / 3.0)
                                    self._next_global_dispatch_ts = scheduled + stagger_s
                            break
                        self._pool_cond.wait(timeout=0.15)
                finally:
                    if is_high_prio_judge:
                        self._high_priority_judge_waiters = max(
                            0, int(getattr(self, "_high_priority_judge_waiters", 0) or 0) - 1
                        )
                        if self._high_priority_judge_waiters == 0:
                            self._pool_cond.notify_all()

            if wait_s > 0.0 and chosen is not None:
                try:
                    sleep_with_cancel(wait_s, cancel_ev)
                except BaseException:
                    self._release_endpoint(chosen, completed_request=False)
                    if acquired_is_probe:
                        self._release_model_probe(chosen_model)
                    if acquired_is_ep_probe:
                        self._release_endpoint_refusal_probe(chosen, chosen_model)
                    if acquired_is_dg_probe:
                        self._release_endpoint_downgrade_probe(chosen, chosen_model)
                    if acquired_is_mr_probe:
                        self._release_endpoint_missing_reasoning_probe(chosen, chosen_model)
                    raise
                # Kiểm tra lại sau khi chờ giãn nhịp: nếu tài khoản vừa bị khóa thủ công trong lúc ngủ thì nhường ngay
                with self._pool_lock:
                    self._sync_manual_locks_unlocked()
                    if chosen.manual_locked:
                        chosen.in_flight = max(0, chosen.in_flight - 1)
                        if chosen.in_flight == 0:
                            chosen.active_stem = ""
                            chosen.active_step = ""
                            chosen.active_model = ""
                        if acquired_is_probe:
                            self._model_outage_probe_in_flight[chosen_model] = False
                        if acquired_is_ep_probe:
                            chosen.refusal_probe_in_flight_by_model[chosen_model] = False
                        if acquired_is_dg_probe:
                            chosen.downgrade_probe_in_flight_by_model[chosen_model] = False
                        if acquired_is_mr_probe:
                            chosen.missing_reasoning_probe_in_flight_by_model[chosen_model] = False
                        self._pool_cond.notify_all()
                        continue
            return (
                chosen,
                chosen_model,
                wait_s,
                acquired_is_probe,
                acquired_is_ep_probe,
                acquired_is_dg_probe,
                acquired_is_mr_probe,
            )

    def _release_endpoint(self, ep: _ProxyEndpointState, *, completed_request: bool = True) -> None:
        with self._pool_lock:
            ep.in_flight = max(0, ep.in_flight - 1)
            if ep.in_flight == 0:
                ep.active_stem = ""
                ep.active_step = ""
                ep.active_model = ""
            # BUG-124: Giữ khoảng thở ngắn (tối đa 3s) sau khi vừa xong 1 lượt gọi thật
            # để tránh 2 lượt liên tiếp (vd label_extract -> abstract) bắn sát nhau <1s trên cùng 1 TK.
            if completed_request and self.min_interval_s > 0.0:
                breather = min(_EP_POST_FINISH_BREATHER_S, self.min_interval_s / 3.0)
                floor_ts = time.monotonic() + breather
                if floor_ts > ep.next_dispatch_ts:
                    ep.next_dispatch_ts = floor_ts
            self._pool_cond.notify_all()

    def _quarantine_endpoint(
        self,
        ep: _ProxyEndpointState,
        kind: str,
        reason: str,
        *,
        model: str | None = None,
    ) -> bool:
        """Cách ly endpoint lỗi khi có >= 2 tài khoản Proxy đang mở; trả True nếu vẫn còn ít nhất 1 tài khoản khỏe.

        Với lỗi phạm vi theo model (`downgrade`, `missing_reasoning`), ghi nhớ `model` vào `disabled_models`
        để vẫn có thể chuyển sang `fallback_models` trên chính tài khoản đó nếu cấu hình có fallback model.
        """
        with self._pool_lock:
            unlocked_eps = [e for e in self._endpoints if not e.manual_locked]
            if len(unlocked_eps) <= 1:
                return False
            ep.disabled_kind = kind
            ep.disabled_reason = reason
            ep.disabled_at = time.time()
            if kind in ("downgrade", "missing_reasoning") and model:
                ep.disabled_models.add(model)
            else:
                ep.disabled_models.clear()
            self._pool_cond.notify_all()
            return any(
                not self._is_endpoint_disabled_for_model_unlocked(e, model)
                for e in unlocked_eps
            )

    def _summarize_disabled_endpoints_error(
        self,
        model: str,
        step: str | None = None,
        *,
        allow_all_accounts: bool | None = None,
    ) -> str:
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            if self._endpoints and all(ep.manual_locked for ep in self._endpoints):
                msg, _ = self._build_all_locked_error_message_unlocked()
                return msg
            unlocked = [ep for ep in self._endpoints if not ep.manual_locked]
            disabled = [ep for ep in unlocked if ep.disabled_reason]
            locked_cnt = sum(1 for ep in self._endpoints if ep.manual_locked)
            norm_step = str(step or "").strip().lower()
            eff_all = self._is_judge_all_accounts_effective(norm_step, allow_all_accounts)
            exclusive_owner_urls = (
                set() if eff_all else self._step_exclusive_owner_urls_unlocked(norm_step)
            )
            exclusive_owners = (
                [ep for ep in self._endpoints if ep.base_url in exclusive_owner_urls]
                if exclusive_owner_urls
                else []
            )
            step_blocked = [
                ep
                for ep in unlocked
                if not ep.disabled_reason
                and norm_step
                and not self._is_endpoint_allowed_for_step_unlocked(ep, norm_step)
            ]
            model_blocked = [
                ep
                for ep in unlocked
                if not ep.disabled_reason
                and (not norm_step or self._is_endpoint_allowed_for_step_unlocked(ep, norm_step))
                and self._is_endpoint_policy_disabled_for_model_unlocked(ep, model)
            ]
        lock_note = f" ({locked_cnt} tài khoản khác đang khóa tạm)" if locked_cnt > 0 else ""
        if exclusive_owners:
            owner_labels = ", ".join(
                (f"{ep.label} ({ep.policy_label})" if ep.policy_label else ep.label)
                for ep in exclusive_owners
            )
            locked_owners = [ep for ep in exclusive_owners if ep.manual_locked]
            if len(locked_owners) == len(exclusive_owners):
                return (
                    f"Bước '{norm_step}' được phân công độc quyền cho {owner_labels}, "
                    "nhưng tài khoản này đang bị khóa tạm (không tự tràn sang các tài khoản Pro khác). "
                    "Hãy mở khóa tài khoản chuyên trách hoặc đổi vai trò để tiếp tục."
                )
            dis_owners = [ep for ep in exclusive_owners if not ep.manual_locked and ep.disabled_reason]
            if dis_owners:
                latest_owner = max(dis_owners, key=lambda ep: ep.disabled_at)
                return (
                    f"Bước '{norm_step}' được phân công độc quyền cho {owner_labels}, "
                    f"nhưng tài khoản này đang tạm cách ly ({latest_owner.disabled_reason}) — "
                    "giữ nguyên không tràn sang các tài khoản Pro khác."
                )
            mod_blocked_owners = [
                ep
                for ep in exclusive_owners
                if not ep.manual_locked
                and self._is_endpoint_policy_disabled_for_model_unlocked(ep, model)
            ]
            if mod_blocked_owners:
                return (
                    f"Model '{model}' đang bị tắt theo cấu hình vai trò trên tài khoản chuyên trách "
                    f"bước '{norm_step}' ({owner_labels}). Hãy kiểm tra model_by_step.{norm_step} "
                    "hoặc fallback_models."
                )
        if not disabled and step_blocked:
            allowed_union: list[str] = []
            for ep in step_blocked:
                for st_name in ep.policy_allowed_steps:
                    if st_name not in allowed_union:
                        allowed_union.append(st_name)
            allow_txt = ", ".join(allowed_union) if allowed_union else "hạn chế"
            return (
                f"Không có tài khoản Proxy đang mở nào được phân công chạy bước '{norm_step}' "
                f"({len(step_blocked)} tài khoản đang mở chỉ cho phép: {allow_txt}){lock_note}. "
                "Hãy mở khóa ít nhất 1 tài khoản Pro (vai trò Đầy đủ) hoặc đổi vai trò tài khoản trong ⚙️ Cấu hình Proxy."
            )
        if not disabled and model_blocked:
            return (
                f"Model '{model}' đang bị tắt theo cấu hình vai trò (endpoint_policies) trên tất cả "
                f"{len(model_blocked)} tài khoản Proxy đang mở{lock_note}. "
                "Hãy bổ sung fallback_models, mở khóa tài khoản Pro, hoặc đổi vai trò tài khoản."
            )
        if not disabled:
            if locked_cnt > 0:
                return f"Không còn tài khoản Proxy mở khả dụng cho model '{model}' ({locked_cnt} tài khoản đang khóa tạm)."
            return f"Không còn endpoint Proxy khả dụng cho model '{model}'."
        latest = max(disabled, key=lambda ep: ep.disabled_at)
        if len(disabled) == 1:
            return f"{latest.disabled_reason}{lock_note}"
        labels = ", ".join(ep.label for ep in disabled)
        return f"Tất cả {len(disabled)} tài khoản Proxy đang mở ({labels}) đều không khả dụng{lock_note}. Lỗi gần nhất: {latest.disabled_reason}"

    def _reserve_pace_slot(self, cancel_ev: threading.Event | None) -> float:
        """Giữ lại helper tương thích ngược cho endpoint đầu tiên nếu được gọi trực tiếp."""
        if self.min_interval_s <= 0.0 and (not self.jitter_s or self.jitter_s[1] <= 0.0):
            return 0.0
        with self._pool_lock:
            if not self._endpoints:
                return 0.0
            ep = self._endpoints[0]
            now = time.monotonic()
            jitter = random.uniform(self.jitter_s[0], self.jitter_s[1]) if self.jitter_s else 0.0
            scheduled = max(now, ep.next_dispatch_ts)
            wait_s = max(0.0, scheduled - now)
            ep.next_dispatch_ts = scheduled + self.min_interval_s + jitter
        if wait_s > 0.0:
            sleep_with_cancel(wait_s, cancel_ev)
        return wait_s
