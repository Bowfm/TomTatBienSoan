"""Quản lý pool nhiều tài khoản Proxy (endpoint state, cooldown, cách ly và giãn nhịp)."""
from __future__ import annotations

from dataclasses import dataclass, field
import random
import time

from ...config import get_openai_compat_config
from ..base import (
    check_not_cancelled,
    get_active_cancel_event,
    sleep_with_cancel,
)
from .json_repair import _normalize_reasoning_effort, _strip_model_prefix
from .probe import _proxy_label, _proxy_short_tag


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
        self.use_response_format: bool = bool(oc["use_response_format"])
        self.strict_model: bool = bool(oc["strict_model"])
        self.require_reasoning: bool = bool(oc.get("require_reasoning", False))
        self.fallback_on_transient_errors: bool = bool(oc.get("fallback_on_transient_errors", True))
        self.send_system_as_user: bool = bool(oc["send_system_as_user"])
        self.temperature = oc.get("temperature")
        self.max_tokens = oc.get("max_tokens")
        self.key_label: str = _proxy_label(self.base_url)

        with self._pool_lock:
            existing_map = {ep.base_url: ep for ep in self._endpoints}
            new_eps: list[_ProxyEndpointState] = []
            for u in urls:
                if u in existing_map:
                    ep = existing_map[u]
                    if self._prev_strict_model and not self.strict_model and ep.disabled_kind == "downgrade":
                        ep.disabled_kind = ""
                        ep.disabled_reason = ""
                        ep.disabled_at = 0.0
                        ep.disabled_models.clear()
                    if self._prev_require_reasoning and not self.require_reasoning and ep.disabled_kind == "missing_reasoning":
                        ep.disabled_kind = ""
                        ep.disabled_reason = ""
                        ep.disabled_at = 0.0
                        ep.disabled_models.clear()
                    new_eps.append(ep)
                else:
                    new_eps.append(_ProxyEndpointState(base_url=u, label=_proxy_label(u)))
            self._endpoints = new_eps
            if self._endpoints:
                self._rr_cursor %= len(self._endpoints)
            else:
                self._rr_cursor = 0
            self._prev_strict_model = self.strict_model
            self._prev_require_reasoning = self.require_reasoning
            self._pool_cond.notify_all()

    def reset_endpoint_health(
        self,
        urls: list[str] | None = None,
        *,
        only_kinds: set[str] | frozenset[str] | None = None,
    ) -> None:
        """Gỡ trạng thái cách ly của các endpoint Proxy (toàn bộ, theo `urls`, hoặc lọc theo `only_kinds`)."""
        target_set = {str(u).strip().rstrip("/") for u in urls} if urls is not None else None
        with self._pool_lock:
            for ep in self._endpoints:
                if target_set is not None and ep.base_url not in target_set:
                    continue
                if only_kinds is not None and ep.disabled_kind not in only_kinds:
                    continue
                ep.disabled_kind = ""
                ep.disabled_reason = ""
                ep.disabled_at = 0.0
                ep.disabled_models.clear()
                ep.rate_limited_until = 0.0
            self._pool_cond.notify_all()

    @staticmethod
    def _is_endpoint_disabled_for_model_unlocked(ep: _ProxyEndpointState, model: str | None = None) -> bool:
        if not ep.disabled_reason:
            return False
        if ep.disabled_kind in ("downgrade", "missing_reasoning") and model and ep.disabled_models:
            return model in ep.disabled_models
        return True

    def has_any_healthy_endpoint(self, model: str | None = None) -> bool:
        with self._pool_lock:
            if not self._endpoints:
                return False
            if len(self._endpoints) == 1:
                return True
            if model is not None:
                return any(
                    not self._is_endpoint_disabled_for_model_unlocked(ep, model)
                    for ep in self._endpoints
                )
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            if not primary_chain:
                return any(not ep.disabled_reason for ep in self._endpoints)
            return any(
                not self._is_endpoint_disabled_for_model_unlocked(ep, m)
                for m in primary_chain
                for ep in self._endpoints
            )

    def get_endpoints_status(self) -> list[dict]:
        with self._pool_lock:
            now = time.monotonic()
            primary_chain = [m for m in [self.model, *self.fallback_models] if m]
            out: list[dict] = []
            for idx, ep in enumerate(self._endpoints, start=1):
                if not ep.disabled_reason:
                    fully_disabled = False
                elif ep.disabled_kind in ("downgrade", "missing_reasoning") and ep.disabled_models and primary_chain:
                    fully_disabled = all(
                        self._is_endpoint_disabled_for_model_unlocked(ep, m)
                        for m in primary_chain
                    )
                else:
                    fully_disabled = True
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

    def models_chain_for_step(self, step: str) -> list[str]:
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
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n == 0:
                return False
            for ep in self._endpoints:
                if ep.base_url in exclude_urls:
                    continue
                if pin_url is not None and ep.base_url != pin_url:
                    continue
                if n > 1 and self._is_endpoint_disabled_for_model_unlocked(ep, for_model):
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
    ) -> bool:
        models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
        if not models_to_check:
            return False
        with self._pool_lock:
            n = len(self._endpoints)
            if n == 0:
                return False
            for m in models_to_check:
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.base_url in ex:
                        continue
                    if pin_url is not None and ep.base_url != pin_url:
                        continue
                    if n > 1 and self._is_endpoint_disabled_for_model_unlocked(ep, m):
                        continue
                    return True
            return False

    def _has_ready_alternate_endpoint(
        self,
        *,
        exclude_urls: set[str],
        other_than: str,
        for_model: str | None = None,
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n <= 1:
                return False
            now = time.monotonic()
            for ep in self._endpoints:
                if ep.base_url == other_than or ep.base_url in exclude_urls:
                    continue
                if self._is_endpoint_disabled_for_model_unlocked(ep, for_model):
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
    ) -> bool:
        with self._pool_lock:
            n = len(self._endpoints)
            if n <= 1:
                return False
            now = time.monotonic()
            for m in candidate_models:
                if not m:
                    continue
                ex = excluded_by_model.get(m) or set()
                for ep in self._endpoints:
                    if ep.base_url == other_than or ep.base_url in ex:
                        continue
                    if self._is_endpoint_disabled_for_model_unlocked(ep, m):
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
        """Giành độc quyền 1 endpoint Proxy đang rảnh kèm model tốt nhất khả dụng trên endpoint đó.

        - Luôn ưu tiên tài khoản khỏe đang rảnh cho model chính (`candidate_models[0]`) trước.
        - Khi mọi tài khoản model chính đều đang bận (`in_flight > 0`) hoặc đang hạ nhiệt 429,
          ngay lập tức phân phối luồng sang tài khoản dự phòng đang rảnh (các cổng đã bị cách ly
          model chính nhưng vẫn khỏe ở model dự phòng `candidate_models[1:]`) để giữ đủ 100% số
          luồng song song (`BUG-104`).
        - Tuyệt đối không hạ cấp oan một tài khoản còn khỏe ở model ưu tiên cao hơn xuống model dự phòng.
        """
        chosen: _ProxyEndpointState | None = None
        chosen_model = ""
        wait_s = 0.0
        with self._pool_lock:
            while True:
                check_not_cancelled(cancel_ev)
                n = len(self._endpoints)
                models_to_check = [pin_model] if pin_model is not None else [m for m in candidate_models if m]
                if n == 0 or not models_to_check:
                    return None, "", 0.0
                start = self._rr_cursor % n
                ordered = [self._endpoints[(start + i) % n] for i in range(n)]
                now = time.monotonic()

                any_eligible = False
                seen_higher_model_urls: set[str] = set()
                ready_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []
                cooldown_tiers: list[tuple[str, list[_ProxyEndpointState]]] = []

                for m_idx, m in enumerate(models_to_check):
                    ex = excluded_by_model.get(m) or set()
                    eligible = [
                        ep
                        for ep in ordered
                        if ep.base_url not in ex
                        and (pin_url is None or ep.base_url == pin_url)
                        and (n == 1 or not self._is_endpoint_disabled_for_model_unlocked(ep, m))
                    ]
                    if eligible:
                        any_eligible = True
                    # Chỉ lấy các tài khoản KHÔNG thuộc tầng model ưu tiên cao hơn ở các tầng dự phòng (m_idx > 0)
                    tier_eps = (
                        eligible
                        if m_idx == 0
                        else [ep for ep in eligible if ep.base_url not in seen_higher_model_urls]
                    )
                    for ep in eligible:
                        seen_higher_model_urls.add(ep.base_url)
                    idle_tier = [ep for ep in tier_eps if ep.in_flight == 0]
                    if not idle_tier:
                        continue
                    ready_idle = [ep for ep in idle_tier if ep.rate_limited_until <= now]
                    if ready_idle:
                        ready_tiers.append((m, ready_idle))
                    else:
                        cooldown_tiers.append((m, idle_tier))

                if not any_eligible:
                    return None, "", 0.0

                picked_pair: tuple[str, list[_ProxyEndpointState]] | None = None
                if ready_tiers:
                    # Ưu tiên tầng model cao nhất có tài khoản rảnh không dính rate-limit;
                    # nếu tầng đó chỉ còn đúng cổng vừa lỗi đang hạ nhiệt >3s (prefer_other_than)
                    # trong khi tầng dự phòng có cổng khác sẵn sàng ngay -> chuyển nhanh sang cổng rảnh.
                    picked_pair = ready_tiers[0]
                    if prefer_other_than and len(ready_tiers) > 1:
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
                    # Mọi tài khoản rảnh đều đang hạ nhiệt 429 -> chọn tài khoản hết cooldown sớm nhất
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

                if picked_pair is not None:
                    chosen_model, pool_pick = picked_pair
                    if prefer_other_than and len(pool_pick) > 1:
                        alt_idle = [ep for ep in pool_pick if ep.base_url != prefer_other_than]
                        if alt_idle:
                            pool_pick = alt_idle
                    # Ưu tiên endpoint sẵn sàng ngay (hoặc sắp hết cooldown sớm nhất), hòa thì giữ thứ tự round-robin
                    chosen = min(pool_pick, key=lambda ep: max(now, ep.next_dispatch_ts))
                    idx_chosen = self._endpoints.index(chosen)
                    self._rr_cursor = (idx_chosen + 1) % n
                    chosen.in_flight += 1
                    chosen.active_stem = active_stem
                    chosen.active_step = active_step
                    chosen.active_model = str(chosen_model or "")
                    if self.min_interval_s <= 0.0 and (not self.jitter_s or self.jitter_s[1] <= 0.0):
                        wait_s = 0.0
                    else:
                        jitter = random.uniform(self.jitter_s[0], self.jitter_s[1]) if self.jitter_s else 0.0
                        global_floor = self._next_global_dispatch_ts if (n > 1 and self.min_interval_s > 0.0) else 0.0
                        scheduled = max(now, chosen.next_dispatch_ts, global_floor)
                        wait_s = max(0.0, scheduled - now)
                        chosen.next_dispatch_ts = scheduled + self.min_interval_s + jitter
                        if n > 1 and self.min_interval_s > 0.0:
                            # Lệch pha nhẹ (~4s với min_interval_s=15s) để 2 tài khoản cùng 1 IP không bắn đúng 1 mili-giây
                            stagger_s = min(4.0, self.min_interval_s / 3.0)
                            self._next_global_dispatch_ts = scheduled + stagger_s
                    break
                self._pool_cond.wait(timeout=0.15)

        if wait_s > 0.0 and chosen is not None:
            try:
                sleep_with_cancel(wait_s, cancel_ev)
            except BaseException:
                self._release_endpoint(chosen)
                raise
        return chosen, chosen_model, wait_s

    def _release_endpoint(self, ep: _ProxyEndpointState) -> None:
        with self._pool_lock:
            ep.in_flight = max(0, ep.in_flight - 1)
            if ep.in_flight == 0:
                ep.active_stem = ""
                ep.active_step = ""
                ep.active_model = ""
            self._pool_cond.notify_all()

    def _quarantine_endpoint(
        self,
        ep: _ProxyEndpointState,
        kind: str,
        reason: str,
        *,
        model: str | None = None,
    ) -> bool:
        """Cách ly endpoint lỗi khi có >= 2 tài khoản Proxy; trả True nếu vẫn còn ít nhất 1 tài khoản khỏe.

        Với lỗi phạm vi theo model (`downgrade`, `missing_reasoning`), ghi nhớ `model` vào `disabled_models`
        để vẫn có thể chuyển sang `fallback_models` trên chính tài khoản đó nếu cấu hình có fallback model.
        """
        with self._pool_lock:
            if len(self._endpoints) <= 1:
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
                for e in self._endpoints
            )

    def _summarize_disabled_endpoints_error(self, model: str) -> str:
        with self._pool_lock:
            disabled = [ep for ep in self._endpoints if ep.disabled_reason]
        if not disabled:
            return f"Không còn endpoint Proxy khả dụng cho model '{model}'."
        latest = max(disabled, key=lambda ep: ep.disabled_at)
        if len(disabled) == 1:
            return latest.disabled_reason
        labels = ", ".join(ep.label for ep in disabled)
        return f"Tất cả {len(disabled)} tài khoản Proxy ({labels}) đều không khả dụng. Lỗi gần nhất: {latest.disabled_reason}"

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
