"""Đồng bộ cấu hình, danh sách key, quota trên đĩa, khóa thủ công, anti-sweep và probe key cho GeminiClient."""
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
    _effective_semaphore_limit,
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
    _parse_timeout_value,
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

from .stream import _UNSET, _extract_continuation_ids, _is_lite_model, _supports_automatic_continuation


class _GeminiQuotaSyncMixin:

    @staticmethod
    def _file_sig(path: Path) -> tuple[bool, int, int]:
        try:
            st = path.stat()
            return (True, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size))
        except OSError:
            return (False, 0, 0)

    @staticmethod
    def _snapshot_gemini_cfg(g: dict) -> dict:
        raw_mbs = g.get("model_by_step")
        raw_fbs = g.get("fallback_models_by_step")
        raw_tl = g.get("thinking_level")
        raw_tl_m = g.get("thinking_level_by_model")
        return {
            "model": g.get("model"),
            "fallback_models": list(g.get("fallback_models") or []),
            "model_by_step": dict(raw_mbs) if isinstance(raw_mbs, dict) else {},
            "fallback_models_by_step": (
                {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in raw_fbs.items()}
                if isinstance(raw_fbs, dict) else {}
            ),
            "timeout_s": g.get("timeout_s"),
            "timeout_s_by_model": dict(g.get("timeout_s_by_model") or {}) if isinstance(g.get("timeout_s_by_model"), dict) else g.get("timeout_s_by_model"),
            "timeout_s_by_step": (
                dict(g.get("timeout_s_by_step") or {})
                if isinstance(g.get("timeout_s_by_step"), dict)
                else g.get("timeout_s_by_step")
            ),
            "max_retries": g.get("max_retries"),
            "backoff_base_s": g.get("backoff_base_s"),
            "backoff_max_s": g.get("backoff_max_s"),
            "max_rounds_per_model": g.get("max_rounds_per_model"),
            "max_timeouts_per_model": g.get("max_timeouts_per_model"),
            "prioritize_primary_model_rpd": bool(g.get("prioritize_primary_model_rpd", False)),
            "reserve_lite_until_non_lite_exhausted": bool(g.get("reserve_lite_until_non_lite_exhausted", False)),
            "payload_differentiation": bool(g.get("payload_differentiation", False)),
            "inline_system_instruction": bool(g.get("inline_system_instruction", True)),
            "stop_at_local_ok_rpd": bool(g.get("stop_at_local_ok_rpd", False)),
            "max_errors_per_call": g.get("max_errors_per_call"),
            "background_execution": g.get("background_execution"),
            "use_streaming": bool(g.get("use_streaming", False)),
            "stream_idle_timeout_s": g.get("stream_idle_timeout_s"),
            "background_min_timeout_s": g.get("background_min_timeout_s"),
            "background_poll_interval_s": g.get("background_poll_interval_s"),
            "background_models": list(g.get("background_models") or []),
            "background_min_wait_s": g.get("background_min_wait_s"),
            "background_queue_timeout_s": g.get("background_queue_timeout_s"),
            "adaptive_thinking_on_timeout": bool(g.get("adaptive_thinking_on_timeout", False)),
            "model_timeout_outage_threshold": g.get("model_timeout_outage_threshold"),
            "model_timeout_outage_cooldown_s": g.get("model_timeout_outage_cooldown_s"),
            "max_transient_per_model": g.get("max_transient_per_model"),
            "max_503_retries_per_model": g.get("max_503_retries_per_model"),
            "model_outage_threshold": g.get("model_outage_threshold"),
            "model_outage_cooldown_s": g.get("model_outage_cooldown_s"),
            "model_outage_max_cooldown_s": g.get("model_outage_max_cooldown_s"),
            "all_outage_inline_wait_s": g.get("all_outage_inline_wait_s"),
            "allow_lite_on_all_non_lite_outage": bool(g.get("allow_lite_on_all_non_lite_outage", False)),
            "slow_step_threshold_s": (
                dict(g.get("slow_step_threshold_s") or {})
                if isinstance(g.get("slow_step_threshold_s"), dict)
                else g.get("slow_step_threshold_s")
            ),
            "slow_step_cooldown_s": g.get("slow_step_cooldown_s"),
            "global_min_dispatch_interval_s": g.get("global_min_dispatch_interval_s"),
            "dispatch_jitter_s": list(g.get("dispatch_jitter_s") or []) if isinstance(g.get("dispatch_jitter_s"), (list, tuple)) else g.get("dispatch_jitter_s"),
            "key_selection_strategy": g.get("key_selection_strategy"),
            "hop_key_on_transient": g.get("hop_key_on_transient"),
            "rpd_soft_cap_margin": dict(g.get("rpd_soft_cap_margin") or {}) if isinstance(g.get("rpd_soft_cap_margin"), dict) else g.get("rpd_soft_cap_margin"),
            "anti_sweep_zero_quota_threshold": g.get("anti_sweep_zero_quota_threshold"),
            "anti_sweep_window_s": g.get("anti_sweep_window_s"),
            "persistent_zero_quota_cycles": g.get("persistent_zero_quota_cycles"),
            "qps_global_cooldown_s": g.get("qps_global_cooldown_s"),
            "max_qps_recovery_rounds": g.get("max_qps_recovery_rounds"),
            "thinking_level": dict(raw_tl) if isinstance(raw_tl, dict) else raw_tl,
            "thinking_level_by_model": (
                {k: dict(v) if isinstance(v, dict) else v for k, v in raw_tl_m.items()}
                if isinstance(raw_tl_m, dict) else raw_tl_m
            ),
        }

    @staticmethod
    def _normalize_step_model_maps(g: dict, base_chain: list[str]) -> tuple[dict[str, str], dict[str, list[str]]]:
        raw_m = g.get("model_by_step")
        model_by_step: dict[str, str] = {}
        if isinstance(raw_m, dict):
            for s_name, m_name in raw_m.items():
                if s_name and isinstance(m_name, str) and m_name.strip():
                    model_by_step[str(s_name).strip()] = m_name.strip()

        raw_fb = g.get("fallback_models_by_step")
        fb_by_step: dict[str, list[str]] = {}
        if isinstance(raw_fb, dict):
            for s_name, fb_list in raw_fb.items():
                if not s_name or not isinstance(fb_list, (list, tuple)):
                    continue
                fb_by_step[str(s_name).strip()] = [
                    str(x).strip() for x in fb_list if isinstance(x, str) and x.strip()
                ]

        chains_by_step: dict[str, list[str]] = {}
        for step_name in set(model_by_step) | set(fb_by_step):
            step_primary = model_by_step.get(step_name) or (base_chain[0] if base_chain else "")
            if step_name in fb_by_step:
                step_fbs = fb_by_step[step_name]
            elif step_primary in base_chain:
                idx = base_chain.index(step_primary)
                step_fbs = base_chain[idx + 1:]
            else:
                step_fbs = base_chain
            chain: list[str] = []
            if step_primary:
                chain.append(step_primary)
            for m in step_fbs:
                if m and m not in chain:
                    chain.append(m)
            if chain:
                chains_by_step[step_name] = chain
        return model_by_step, chains_by_step

    def models_chain_for_step(self, step: str | None = None) -> list[str]:
        """Trả về chuỗi model ưu tiên áp dụng cho một bước cụ thể (hoặc chuỗi mặc định)."""
        if step and step in self.models_chain_by_step:
            return list(self.models_chain_by_step[step])
        return list(self.models_chain)

    def _all_configured_models(self) -> list[str]:
        out = list(self.models_chain)
        for chain in self.models_chain_by_step.values():
            for m in chain:
                if m not in out:
                    out.append(m)
        return out

    def _apply_gemini_config(self, g: dict) -> None:
        self.model = g["model"]
        fallbacks = g.get("fallback_models") or []
        self.models_chain = [self.model] + [m for m in fallbacks if m and m != self.model]
        self.model_by_step, self.models_chain_by_step = self._normalize_step_model_maps(g, self.models_chain)
        if "timeout_s" in g:
            raw_t = g.get("timeout_s")
            if isinstance(raw_t, dict):
                self.timeout: float | None = None
            else:
                _, parsed_t = _parse_timeout_value(raw_t)
                self.timeout = max(1.0, parsed_t) if parsed_t is not None else None
        else:
            self.timeout = None
        raw_t_step = g.get("timeout_s_by_step")
        parsed_t_step: dict[str, float] = {}
        if isinstance(raw_t_step, dict):
            for s_k, s_v in raw_t_step.items():
                try:
                    fv = float(s_v)
                    if s_k and fv > 0.0:
                        parsed_t_step[str(s_k).strip()] = fv
                except (TypeError, ValueError):
                    continue
        self.timeout_s_by_step = parsed_t_step
        self.max_retries = int(g.get("max_retries", 2))
        self.backoff_base = float(g.get("backoff_base_s", 2))
        self.backoff_max = float(g.get("backoff_max_s", 15))
        try:
            self.max_rounds_per_model = max(0, int(g.get("max_rounds_per_model", 3)))
        except (TypeError, ValueError):
            self.max_rounds_per_model = 3
        try:
            self.max_timeouts_per_model = max(0, int(g.get("max_timeouts_per_model", 2)))
        except (TypeError, ValueError):
            self.max_timeouts_per_model = 2
        self.prioritize_primary_model_rpd = bool(g.get("prioritize_primary_model_rpd", False))
        self.reserve_lite_until_non_lite_exhausted = bool(g.get("reserve_lite_until_non_lite_exhausted", False))
        self.payload_differentiation = bool(g.get("payload_differentiation", False))
        self.inline_system_instruction = bool(g.get("inline_system_instruction", True))
        self.stop_at_local_ok_rpd = bool(g.get("stop_at_local_ok_rpd", False))
        raw_max_err = g.get("max_errors_per_call", 0)
        if isinstance(raw_max_err, str) and raw_max_err.strip().lower() == "auto":
            self._max_errors_per_call_auto = True
            self.max_errors_per_call = self._compute_auto_max_errors_per_call()
        else:
            self._max_errors_per_call_auto = False
            try:
                self.max_errors_per_call = max(0, int(raw_max_err or 0))
            except (TypeError, ValueError):
                self.max_errors_per_call = 0
        raw_bg = g.get("background_execution", "auto")
        if raw_bg is True:
            self.background_execution = "always"
        elif raw_bg is False:
            self.background_execution = "never"
        else:
            bg_str = str(raw_bg or "auto").strip().lower()
            self.background_execution = bg_str if bg_str in ("auto", "always", "never") else "auto"
        self.use_streaming = bool(g.get("use_streaming", False))
        if "stream_idle_timeout_s" in g:
            ok_st, parsed_st = _parse_timeout_value(g.get("stream_idle_timeout_s"))
            self.stream_idle_timeout_s = parsed_st if ok_st else 300.0
        else:
            self.stream_idle_timeout_s = 300.0
        try:
            self.background_min_timeout_s = max(60.0, float(g.get("background_min_timeout_s", 540.0)))
        except (TypeError, ValueError):
            self.background_min_timeout_s = 540.0
        try:
            self.background_poll_interval_s = max(0.01, float(g.get("background_poll_interval_s", 3.0)))
        except (TypeError, ValueError):
            self.background_poll_interval_s = 3.0
        raw_bg_models = g.get("background_models") or []
        self.background_models = (
            {str(m).strip() for m in raw_bg_models if isinstance(m, str) and m.strip()}
            if isinstance(raw_bg_models, (list, tuple, set))
            else set()
        )
        try:
            self.background_min_wait_s = max(0.0, float(g.get("background_min_wait_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.background_min_wait_s = 0.0
        try:
            self.background_queue_timeout_s = max(0.0, float(g.get("background_queue_timeout_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.background_queue_timeout_s = 0.0
        self.adaptive_thinking_on_timeout = bool(g.get("adaptive_thinking_on_timeout", False))
        try:
            self.model_timeout_outage_threshold = max(0, int(g.get("model_timeout_outage_threshold", 2)))
        except (TypeError, ValueError):
            self.model_timeout_outage_threshold = 2
        try:
            self.model_timeout_outage_cooldown_s = max(0.0, float(g.get("model_timeout_outage_cooldown_s", 180.0)))
        except (TypeError, ValueError):
            self.model_timeout_outage_cooldown_s = 180.0
        try:
            self.max_transient_per_model = max(0, int(g.get("max_transient_per_model", 8)))
        except (TypeError, ValueError):
            self.max_transient_per_model = 8
        try:
            self.max_503_retries_per_model = max(1, int(g.get("max_503_retries_per_model", 1)))
        except (TypeError, ValueError):
            self.max_503_retries_per_model = 1
        try:
            self.model_outage_threshold = max(0, int(g.get("model_outage_threshold", 1)))
        except (TypeError, ValueError):
            self.model_outage_threshold = 1
        try:
            self.model_outage_cooldown_s = max(0.0, float(g.get("model_outage_cooldown_s", 180.0)))
        except (TypeError, ValueError):
            self.model_outage_cooldown_s = 180.0
        try:
            self.model_outage_max_cooldown_s = max(0.0, float(g.get("model_outage_max_cooldown_s", 900.0)))
        except (TypeError, ValueError):
            self.model_outage_max_cooldown_s = 900.0
        try:
            self.all_outage_inline_wait_s = max(0.0, float(g.get("all_outage_inline_wait_s", 45.0)))
        except (TypeError, ValueError):
            self.all_outage_inline_wait_s = 45.0
        self.allow_lite_on_all_non_lite_outage = bool(g.get("allow_lite_on_all_non_lite_outage", False))
        raw_slow_thr = g.get("slow_step_threshold_s")
        parsed_slow_thr: dict[str, float] = {}
        if isinstance(raw_slow_thr, dict):
            for s_k, s_v in raw_slow_thr.items():
                try:
                    fv = float(s_v)
                    if s_k and fv > 0.0:
                        parsed_slow_thr[str(s_k).strip()] = fv
                except (TypeError, ValueError):
                    continue
        self.slow_step_threshold_s = parsed_slow_thr
        try:
            self.slow_step_cooldown_s = max(0.0, float(g.get("slow_step_cooldown_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.slow_step_cooldown_s = 0.0
        try:
            self.global_min_dispatch_interval_s = max(0.0, float(g.get("global_min_dispatch_interval_s", 2.5)))
        except (TypeError, ValueError):
            self.global_min_dispatch_interval_s = 2.5
        raw_jitter = g.get("dispatch_jitter_s")
        if isinstance(raw_jitter, (list, tuple)) and len(raw_jitter) >= 2:
            try:
                j_lo = max(0.0, float(raw_jitter[0]))
                j_hi = max(j_lo, float(raw_jitter[1]))
                self.dispatch_jitter_s = (j_lo, j_hi)
            except (TypeError, ValueError):
                self.dispatch_jitter_s = (0.0, 0.0)
        else:
            self.dispatch_jitter_s = (0.0, 0.0)
        raw_strat = str(g.get("key_selection_strategy") or "round_robin").strip().lower()
        self.key_selection_strategy = raw_strat if raw_strat in ("sticky", "round_robin") else "round_robin"
        if "hop_key_on_transient" in g and g.get("hop_key_on_transient") is not None:
            self.hop_key_on_transient = bool(g.get("hop_key_on_transient"))
        else:
            self.hop_key_on_transient = self.key_selection_strategy != "sticky"
        raw_margin = g.get("rpd_soft_cap_margin")
        parsed_margin: dict[str, int] = {}
        if isinstance(raw_margin, dict):
            for mk, mv in raw_margin.items():
                try:
                    parsed_margin[str(mk).strip()] = max(0, int(mv))
                except (TypeError, ValueError):
                    continue
        self.rpd_soft_cap_margin = parsed_margin
        try:
            self.anti_sweep_zero_quota_threshold = max(0, int(g.get("anti_sweep_zero_quota_threshold", 0) or 0))
        except (TypeError, ValueError):
            self.anti_sweep_zero_quota_threshold = 0
        try:
            self.anti_sweep_window_s = max(60.0, float(g.get("anti_sweep_window_s", 900.0) or 900.0))
        except (TypeError, ValueError):
            self.anti_sweep_window_s = 900.0
        try:
            self.persistent_zero_quota_cycles = max(0, int(g.get("persistent_zero_quota_cycles", 0) or 0))
        except (TypeError, ValueError):
            self.persistent_zero_quota_cycles = 0
        try:
            self.qps_global_cooldown_s = max(0.0, float(g.get("qps_global_cooldown_s", 20.0)))
        except (TypeError, ValueError):
            self.qps_global_cooldown_s = 20.0
        try:
            self.max_qps_recovery_rounds = max(0, int(g.get("max_qps_recovery_rounds", 3)))
        except (TypeError, ValueError):
            self.max_qps_recovery_rounds = 3
        self._cfg_gemini_snapshot = self._snapshot_gemini_cfg(g)

    def _compute_auto_max_errors_per_call(self) -> int:
        if getattr(self, "prioritize_primary_model_rpd", False):
            return max(20, len(self._api_keys) + 15)
        return 20

    def _effective_max_errors_per_call(self) -> int:
        if getattr(self, "_max_errors_per_call_auto", False):
            val = self._compute_auto_max_errors_per_call()
            self.max_errors_per_call = val
            return val
        return self.max_errors_per_call

    def sync_config(self, new_cfg: dict | None = None) -> None:
        """Đồng bộ nóng cấu hình gemini (timeout, fallback_models, max_timeouts_per_model...) nếu config.yaml được nạp lại."""
        with self._key_lock:
            if new_cfg is not None:
                self.cfg = new_cfg
            g = self.cfg.get("gemini") or {}
            if not g.get("model"):
                return
            snap = self._snapshot_gemini_cfg(g)
            if snap != self._cfg_gemini_snapshot:
                self._apply_gemini_config(g)
                if self.prioritize_primary_model_rpd and self.model and not _is_lite_model(self.model):
                    # Xóa trạng thái outage/slow cũ của model chính khi bật ưu tiên chất lượng qua hot-reload
                    self._model_outage_until.pop(self.model, None)
                    self._model_outage_set_at.pop(self.model, None)
                    self._model_outage_strikes.pop(self.model, None)
                    self._model_timeout_outage_strikes.pop(self.model, None)
                    self._model_recovering.discard(self.model)
                    for s_k in list(self.slow_step_threshold_s):
                        self._step_slow_model_until.pop((self.model, s_k), None)
                        self._step_slow_model_set_at.pop((self.model, s_k), None)
                    self._step_slow_strikes.pop(self.model, None)
                    self._step_slow_recovering.discard(self.model)

    def sync_keys(self, new_keys: list[str] | None = None) -> int:
        """Đồng bộ nóng danh sách API keys từ api_keys.txt / biến môi trường mà không làm mất lịch sử RPM/RPD đang chạy."""
        from ... import config as _cfg_mod
        from ...config import get_pool_scaling

        if new_keys is None:
            new_keys = _cfg_mod.get_api_keys()
        cleaned = [k.strip() for k in (new_keys or []) if k and k.strip()]
        if not cleaned:
            return len(self._api_keys)

        with self._key_lock:
            self._sync_external_locks_unlocked()
            if cleaned != self._api_keys:
                self._api_keys = cleaned
                self._api_key = cleaned[0]
                self._apply_disabled_keys_unlocked()
                self._apply_manual_locks_unlocked()
                self._effective_max_errors_per_call()
                scaling = get_pool_scaling(self.cfg, api_keys=cleaned)
                BaseClient.ensure_concurrency_limit(_effective_semaphore_limit(self.cfg, scaling))
        return len(self._api_keys)

    def _save_quota_state_unlocked(self) -> None:
        """Lưu trạng thái cạn quota và số lượt RPD trong ngày xuống đĩa (gọi bên trong _key_lock)."""
        with _QUOTA_FILE_LOCK:
            try:
                now = _g().time.time()
                today = self._current_cycle_date
                items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                exhausted_meta = [
                    {
                        "key": k,
                        "model": m,
                        "reason": str(meta.get("reason") or ""),
                        **({"disabled_kind": str(meta["disabled_kind"])} if meta.get("disabled_kind") else {}),
                        "error": str(meta.get("error") or ""),
                        "at": str(meta.get("at") or ""),
                    }
                    for (k, m), meta in self._exhausted_meta.items()
                    if (k, m) in self._exhausted
                ]
                key_rpd_counts = []
                all_rpd_pairs = (
                    set(self._key_rpd_counts)
                    | set(self._key_ok_counts)
                    | set(self._key_transient_counts)
                    | set(self._key_qps_counts)
                    | set(self._key_regional_rpm_counts)
                    | set(self._key_bg_429_counts)
                )
                for (k, m) in all_rpd_pairs:
                    tot = int(self._key_rpd_counts.get((k, m), 0))
                    ok_c = int(self._key_ok_counts.get((k, m), 0))
                    tr_c = int(self._key_transient_counts.get((k, m), 0))
                    qps_c = int(self._key_qps_counts.get((k, m), 0))
                    reg_c = int(self._key_regional_rpm_counts.get((k, m), 0))
                    bg_c = int(self._key_bg_429_counts.get((k, m), 0))
                    tot = max(tot, ok_c + tr_c)
                    if tot > 0 or qps_c > 0 or reg_c > 0 or bg_c > 0:
                        row_cnt = {
                            "key": k,
                            "model": m,
                            "total": tot,
                            "ok": ok_c,
                            "transient": tr_c,
                        }
                        if qps_c > 0:
                            row_cnt["qps"] = qps_c
                        if reg_c > 0:
                            row_cnt["regional_rpm"] = reg_c
                        if bg_c > 0:
                            row_cnt["bg_429"] = bg_c
                        key_rpd_counts.append(row_cnt)
                rpm_cutoff = now - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5)
                recent_rpm_ts = []
                for (k, m), ts_list in list(self._model_rpm_tracker.items()):
                    # Giữ nguyên độ chính xác float trong RAM để _update_call_timestamp / _release_reserved_slot khớp đúng slot
                    kept = sorted(float(t) for t in ts_list if float(t) > rpm_cutoff)
                    if kept:
                        self._model_rpm_tracker[(k, m)] = kept
                        recent_rpm_ts.append({"key": k, "model": m, "ts": [round(t, 3) for t in kept]})
                    else:
                        self._model_rpm_tracker.pop((k, m), None)
                for k_rpm in list(self._rpm_tracker):
                    kept_k = sorted(float(t) for t in self._rpm_tracker[k_rpm] if float(t) > rpm_cutoff)
                    if kept_k:
                        self._rpm_tracker[k_rpm] = kept_k
                    else:
                        self._rpm_tracker.pop(k_rpm, None)
                next_allowed = [
                    {"key": k, "model": m, "ts": round(ts, 3)}
                    for (k, m), ts in self._next_allowed_ts.items()
                    if ts > now
                ]
                pair_cooldowns = [
                    {"key": k, "model": m, "ts": round(ts, 3)}
                    for (k, m), ts in self._pair_cooldown.items()
                    if ts > now
                ]
                pair_cooldown_reasons = [
                    {"key": k, "model": m, "reason": self._pair_cooldown_reason[(k, m)]}
                    for (k, m), ts in self._pair_cooldown.items()
                    if ts > now and self._pair_cooldown_reason.get((k, m))
                ]
                cooldowns = {
                    k: round(ts, 3)
                    for k, ts in self._key_cooldown.items()
                    if ts > now and k in self._legacy_key_cooldown_keys
                }
                cooldown_reasons = {
                    k: self._key_cooldown_reason[k]
                    for k in cooldowns
                    if self._key_cooldown_reason.get(k)
                }
                strikes_429 = [
                    {"key": k, "model": m, "count": cnt}
                    for (k, m), cnt in self._idle_429_strikes.items()
                    if cnt > 0 and (k, m) not in self._exhausted
                ]
                zero_regional_streaks = [
                    {"key": k, "model": m, "count": cnt}
                    for (k, m), cnt in self._key_zero_regional_streak.items()
                    if cnt > 0 and k in self._api_keys
                ]
                model_outages = []
                if self.backoff_max > 0.5:
                    for m_o, ts_o in list(self._model_outage_until.items()):
                        if isinstance(ts_o, (int, float)) and float(ts_o) > now + 2.0:
                            model_outages.append({
                                "model": m_o,
                                "until": round(float(ts_o), 3),
                                "strikes": max(
                                    1,
                                    int(
                                        self._model_outage_strikes.get(m_o)
                                        or self._model_timeout_outage_strikes.get(m_o)
                                        or 1
                                    ),
                                ),
                                "set_at": round(float(self._model_outage_set_at.get(m_o, now)), 3),
                            })
                payload = {
                    "date": today,
                    "schema_version": 2,
                    "exhausted": items,
                    "rpd_counts": dict(self._rpd_counts),
                    "cursors": dict(self._model_cursor),
                    **({"exhausted_meta": exhausted_meta} if exhausted_meta else {}),
                    **({"key_rpd_counts": key_rpd_counts} if key_rpd_counts else {}),
                    **({"recent_rpm_ts": recent_rpm_ts} if recent_rpm_ts else {}),
                    **({"next_allowed_ts": next_allowed} if next_allowed else {}),
                    **({"pair_cooldown": pair_cooldowns} if pair_cooldowns else {}),
                    **({"pair_cooldown_reasons": pair_cooldown_reasons} if pair_cooldown_reasons else {}),
                    **({"key_cooldown": cooldowns} if cooldowns else {}),
                    **({"key_cooldown_reasons": cooldown_reasons} if cooldown_reasons else {}),
                    **({"strikes_429": strikes_429} if strikes_429 else {}),
                    **({"zero_regional_streaks": zero_regional_streaks} if zero_regional_streaks else {}),
                    **({"model_outages": model_outages} if model_outages else {}),
                }
                self._exhausted_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._exhausted_file.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                for attempt in range(4):
                    try:
                        os.replace(tmp, self._exhausted_file)
                        break
                    except PermissionError:
                        if attempt == 3:
                            tmp.unlink(missing_ok=True)
                            raise
                        _g().time.sleep(0.01 * (attempt + 1))
            except Exception:
                pass

    def _check_and_reset_cycle(self) -> None:
        """Tự động xóa danh sách cạn hạn mức và bộ đếm RPD khi bước sang chu kỳ ngày mới (15:00 VN)."""
        today = _g()._get_quota_cycle_date()
        if today != self._current_cycle_date:
            self._current_cycle_date = today
            self._exhausted.clear()
            self._exhausted_meta.clear()
            self._rpd_counts.clear()
            self._key_rpd_counts.clear()
            self._key_ok_counts.clear()
            self._key_transient_counts.clear()
            self._key_qps_counts.clear()
            self._key_regional_rpm_counts.clear()
            self._key_bg_429_counts.clear()
            self._pair_cooldown.clear()
            self._pair_cooldown_reason.clear()
            self._legacy_key_cooldown_keys.clear()
            self._key_cooldown_reason.clear()
            self._key_cooldown.clear()
            self._rpm_tracker.clear()
            self._model_rpm_tracker.clear()
            self._next_allowed_ts.clear()
            self._idle_429_strikes.clear()
            self._key_zero_regional_streak.clear()
            self._model_cursor.clear()
            self._payload_next_ts.clear()
            self._payload_penalty_ts.clear()
            self._payload_model_next_ts.clear()
            self._payload_model_penalty_ts.clear()
            self._model_qps_next_ts.clear()
            self._global_qps_next_ts = 0.0
            self._dispatch_slots.clear()
            self._model_503_streak.clear()
            self._model_timeout_streak.clear()
            self._model_outage_until.clear()
            self._model_outage_set_at.clear()
            self._model_outage_strikes.clear()
            self._model_timeout_outage_strikes.clear()
            self._model_recovering.clear()
            self._model_outage_probe_owner.clear()
            for ev_o in self._model_outage_events.values():
                ev_o.set()
            self._model_outage_events.clear()
            self._step_slow_model_until.clear()
            self._step_slow_model_set_at.clear()
            self._step_slow_strikes.clear()
            self._step_slow_recovering.clear()
            self._step_slow_probe_owner.clear()
            with _QUOTA_FILE_LOCK:
                try:
                    if self._exhausted_file.exists():
                        self._exhausted_file.unlink(missing_ok=True)
                except Exception:
                    pass
            # Key đã bị Google khóa/suspended (disabled_keys.json) PHẢI tiếp tục bị cách ly qua các chu kỳ 15:00 VN
            loaded_dis = _load_disabled_keys(self._exhausted_file.parent)
            if loaded_dis:
                self._disabled_keys.update(loaded_dis)
            self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)
            self._apply_disabled_keys_unlocked()
            # Key/cặp người dùng tự khóa thủ công (manual_locked_keys.json): loại cặp hết chu kỳ, giữ bản vĩnh viễn qua 15:00 VN
            ml_keys, ml_pairs = _load_manual_locked_keys(self._exhausted_file.parent, cycle_date=today)
            self._manual_locked_keys = ml_keys
            self._manual_locked_pairs = ml_pairs
            self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
            self._apply_manual_locks_unlocked()
            if self._exhausted:
                self._save_quota_state_unlocked()
        else:
            self._sync_external_locks_unlocked()

    def _load_exhausted(self) -> None:
        today = _g()._get_quota_cycle_date()
        now = _g().time.time()
        loaded_schema_v = 2
        self._disabled_keys = _load_disabled_keys(self._exhausted_file.parent)
        self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)
        self._manual_locked_keys, self._manual_locked_pairs = _load_manual_locked_keys(
            self._exhausted_file.parent, cycle_date=today
        )
        self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
        with _QUOTA_FILE_LOCK:
            if self._exhausted_file.exists():
                try:
                    data = json.loads(self._exhausted_file.read_text(encoding="utf-8"))
                    if data.get("date") == today:
                        loaded_schema_v = int(data.get("schema_version") or 1)
                        for item in data.get("exhausted", []):
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                self._exhausted.add((k, m))
                        for item in data.get("exhausted_meta") or []:
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                self._exhausted_meta[(k, m)] = {
                                    "reason": str(item.get("reason") or ""),
                                    **({"disabled_kind": str(item["disabled_kind"])} if item.get("disabled_kind") else {}),
                                    "error": str(item.get("error") or ""),
                                    "at": str(item.get("at") or ""),
                                }
                        for m_name, cnt in (data.get("rpd_counts") or {}).items():
                            if m_name and isinstance(cnt, (int, float)):
                                self._rpd_counts[str(m_name)] = max(0, int(cnt))
                        for item in data.get("key_rpd_counts") or []:
                            k = item.get("key")
                            m = item.get("model")
                            if k in self._api_keys and m:
                                tot = max(0, int(item.get("total") or 0))
                                ok_c = max(0, int(item.get("ok") or 0))
                                tr_c = max(0, int(item.get("transient") or 0))
                                qps_c = max(0, int(item.get("qps") or 0))
                                reg_c = max(0, int(item.get("regional_rpm") or 0))
                                bg_c = max(0, int(item.get("bg_429") or 0))
                                self._key_rpd_counts[(k, m)] = max(tot, ok_c + tr_c)
                                if ok_c:
                                    self._key_ok_counts[(k, m)] = ok_c
                                if tr_c:
                                    self._key_transient_counts[(k, m)] = tr_c
                                if qps_c:
                                    self._key_qps_counts[(k, m)] = qps_c
                                if reg_c:
                                    self._key_regional_rpm_counts[(k, m)] = reg_c
                                if bg_c:
                                    self._key_bg_429_counts[(k, m)] = bg_c
                        rpm_cutoff = now - (_RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5)
                        for item in data.get("recent_rpm_ts") or []:
                            k = item.get("key")
                            m = item.get("model")
                            ts_vals = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts_vals, list):
                                kept = sorted(
                                    float(t)
                                    for t in ts_vals
                                    if isinstance(t, (int, float)) and float(t) > rpm_cutoff
                                )
                                if kept:
                                    self._model_rpm_tracker.setdefault((k, m), []).extend(kept)
                                    self._model_rpm_tracker[(k, m)].sort()
                                    self._rpm_tracker.setdefault(k, []).extend(kept)
                                    self._rpm_tracker[k].sort()
                                    min_iv = _g().get_model_min_interval_s(m, self.cfg)
                                    if min_iv > 0 and kept[-1] + min_iv > now:
                                        self._next_allowed_ts[(k, m)] = max(
                                            self._next_allowed_ts.get((k, m), 0.0),
                                            kept[-1] + min_iv,
                                        )
                        for m_name, cur in (data.get("cursors") or {}).items():
                            if m_name and isinstance(cur, int) and cur >= 0:
                                self._model_cursor[str(m_name)] = cur
                        for item in data.get("next_allowed_ts", []):
                            k = item.get("key")
                            m = item.get("model")
                            ts = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts, (int, float)) and ts > now:
                                self._next_allowed_ts[(k, m)] = float(ts)
                        for item in data.get("pair_cooldown") or []:
                            k = item.get("key")
                            m = item.get("model")
                            ts = item.get("ts")
                            if k in self._api_keys and m and isinstance(ts, (int, float)) and ts > now:
                                self._pair_cooldown[(k, m)] = float(ts)
                                dict.__setitem__(
                                    self._key_cooldown,
                                    k,
                                    max(dict.get(self._key_cooldown, k, 0.0), float(ts)),
                                )
                        for item in data.get("pair_cooldown_reasons") or []:
                            k = item.get("key")
                            m = item.get("model")
                            rsn = item.get("reason")
                            if k in self._api_keys and m and (k, m) in self._pair_cooldown and rsn:
                                self._pair_cooldown_reason[(k, m)] = str(rsn)
                        for k, ts in (data.get("key_cooldown") or {}).items():
                            if k in self._api_keys and isinstance(ts, (int, float)) and ts > now:
                                self._legacy_key_cooldown_keys.add(k)
                                dict.__setitem__(
                                    self._key_cooldown,
                                    k,
                                    max(dict.get(self._key_cooldown, k, 0.0), float(ts)),
                                )
                        for k, rsn in (data.get("key_cooldown_reasons") or {}).items():
                            if k in self._legacy_key_cooldown_keys and rsn:
                                self._key_cooldown_reason[k] = str(rsn)
                        for item in data.get("strikes_429", []):
                            k = item.get("key")
                            m = item.get("model")
                            cnt = item.get("count")
                            if k in self._api_keys and m and isinstance(cnt, int) and cnt > 0:
                                self._idle_429_strikes[(k, m)] = cnt
                        for item in data.get("zero_regional_streaks") or []:
                            k = item.get("key")
                            m = item.get("model")
                            cnt = item.get("count")
                            if k in self._api_keys and m and isinstance(cnt, int) and cnt > 0:
                                self._key_zero_regional_streak[(k, m)] = cnt
                        if self.backoff_max > 0.5:
                            for item in data.get("model_outages") or []:
                                if not isinstance(item, dict):
                                    continue
                                m_o = str(item.get("model") or "").strip()
                                ts_o = item.get("until")
                                if m_o and isinstance(ts_o, (int, float)) and float(ts_o) > now:
                                    if not self._is_prioritized_primary_model(m_o, None):
                                        self._model_outage_until[m_o] = float(ts_o)
                                        self._model_outage_strikes[m_o] = max(1, int(item.get("strikes") or 1))
                                        self._model_outage_set_at[m_o] = float(item.get("set_at") or now)
                                        self._model_recovering.add(m_o)
                    else:
                        self._exhausted_file.unlink(missing_ok=True)
                except Exception:
                    pass
        changed = False
        # Đồng bộ mọi key bị khóa vĩnh viễn (401/403/ACCOUNT_STATE_INVALID) từ quota_exhausted.json sang disabled_keys.json
        for (ek, _em), emeta in list(self._exhausted_meta.items()):
            if emeta.get("reason") == "invalid_key" and ek and ek not in self._disabled_keys:
                err_txt = str(emeta.get("error") or "")
                d_kind = str(emeta.get("disabled_kind") or _classify_permanent_key_error(err_txt.lower()) or "invalid_key")
                entry = _record_disabled_key(
                    self._exhausted_file.parent,
                    ek,
                    kind=d_kind,
                    status_code=401 if "401" in err_txt else (403 if "403" in err_txt else None),
                    error=err_txt,
                    detected_at=str(emeta.get("at") or ""),
                )
                if entry:
                    self._disabled_keys[ek] = entry
        if self._disabled_keys:
            before_n = len(self._exhausted)
            self._apply_disabled_keys_unlocked()
            if len(self._exhausted) != before_n and self._exhausted_file.exists():
                changed = True
        # Tự phục hồi các cặp (key, model) bị khóa oan do lỗi 429 QPS payload trùng lặp ở phiên bản cũ
        if loaded_schema_v < 2 and self._exhausted:
            try:
                cur_items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                healed_items, healed = _heal_qps_exhausted_items(
                    self._exhausted_file.parent, today, cur_items
                )
                if healed:
                    self._exhausted = {(x["key"], x["model"]) for x in healed_items}
                    changed = True
            except Exception:
                pass
        if loaded_schema_v < 2 and self._exhausted_file.exists():
            changed = True
        # Tự phục hồi mọi mục bị khóa oan do lỗi 429 RPM theo vùng ('Request limit per minute for a region'),
        # bất kể schema_version 1 hay 2 (vẫn giữ nguyên 401/403, 429_bg_3x và hết RPD/RPM thật).
        if self._exhausted or self._idle_429_strikes:
            try:
                cur_items = [{"key": k, "model": m} for (k, m) in self._exhausted]
                healed_items, healed_meta, healed_strikes, healed_reg = _heal_regional_rpm_exhausted_items(
                    self._exhausted_file.parent,
                    today,
                    cur_items,
                    dict(self._exhausted_meta),
                    dict(self._idle_429_strikes),
                    api_keys=self._api_keys,
                )
                if healed_reg:
                    self._exhausted = {(x["key"], x["model"]) for x in healed_items}
                    self._exhausted_meta = healed_meta
                    self._idle_429_strikes = healed_strikes
                    changed = True
            except Exception:
                pass
        # Đối soát với log thực tế trong ngày (theo cả model lẫn từng cặp key/model)
        try:
            log_details = _reconcile_rpd_details_from_logs(
                self._exhausted_file.parent, today
            )
            for m_name, l_cnt in (log_details.get("by_model_total") or {}).items():
                if l_cnt > self._rpd_counts.get(m_name, 0):
                    self._rpd_counts[m_name] = l_cnt
                    changed = True
            for (kl, m_name), lstat in (log_details.get("by_label_model") or {}).items():
                matched_k = _match_log_key_label(kl, self._api_keys)
                if not matched_k:
                    continue
                pair = (matched_k, m_name)
                l_tot = int(lstat.get("total") or 0)
                l_ok = int(lstat.get("ok") or 0)
                l_tr = int(lstat.get("err_503") or 0) + int(lstat.get("err_timeout") or 0) + int(lstat.get("cancelled") or 0)
                if l_tot > self._key_rpd_counts.get(pair, 0):
                    self._key_rpd_counts[pair] = l_tot
                    changed = True
                if l_ok > self._key_ok_counts.get(pair, 0):
                    self._key_ok_counts[pair] = l_ok
                if l_tr > self._key_transient_counts.get(pair, 0):
                    self._key_transient_counts[pair] = l_tr
                l_qps = int(lstat.get("qps_429") or 0)
                if l_qps > self._key_qps_counts.get(pair, 0):
                    self._key_qps_counts[pair] = l_qps
                l_reg = int(lstat.get("regional_rpm_429") or 0)
                if l_reg > self._key_regional_rpm_counts.get(pair, 0):
                    self._key_regional_rpm_counts[pair] = l_reg
                l_zero_reg = int(lstat.get("zero_regional_429") or 0)
                if l_zero_reg > 0 and l_ok == 0 and pair not in self._exhausted:
                    prev_zs = self._key_zero_regional_streak.get(pair, 0)
                    if l_zero_reg > prev_zs:
                        self._key_zero_regional_streak[pair] = l_zero_reg
                        changed = True
                    cur_zs = self._key_zero_regional_streak.get(pair, 0)
                    if self.backoff_max > 0.5 and cur_zs >= 4:
                        esc_cd = 7200.0 if cur_zs >= 6 else (3600.0 if cur_zs == 5 else 900.0)
                        last_iso = str(lstat.get("last_call_at") or "")
                        last_ep = 0.0
                        if last_iso:
                            try:
                                last_ep = datetime.fromisoformat(last_iso).timestamp()
                            except Exception:
                                last_ep = 0.0
                        target_cd = (last_ep + esc_cd) if last_ep > 0 else (now + min(esc_cd, 900.0))
                        if target_cd > now and target_cd > self._pair_cooldown.get(pair, 0.0):
                            self._pair_cooldown[pair] = target_cd
                            self._pair_cooldown_reason[pair] = "regional_rpm"
                            dict.__setitem__(
                                self._key_cooldown,
                                matched_k,
                                max(dict.get(self._key_cooldown, matched_k, 0.0), target_cd),
                            )
                l_bg = int(lstat.get("bg_429") or 0)
                if l_bg > self._key_bg_429_counts.get(pair, 0):
                    self._key_bg_429_counts[pair] = l_bg
            rpm_window_scan = _RPM_WINDOW_S + _RPM_WINDOW_SAFETY_S + 2.5
            recent_from_logs = _reconcile_recent_rpm_from_logs(
                self._exhausted_file.parent,
                self._api_keys,
                today,
                window_s=rpm_window_scan,
            )
            for (k_log, m_log), ts_list in recent_from_logs.items():
                pair_rpm = (k_log, m_log)
                cur_m_hist = self._model_rpm_tracker.setdefault(pair_rpm, [])
                cur_k_hist = self._rpm_tracker.setdefault(k_log, [])
                added_ts = False
                for ts_val in ts_list:
                    if not any(abs(existing - ts_val) < 0.2 for existing in cur_m_hist):
                        cur_m_hist.append(ts_val)
                        cur_k_hist.append(ts_val)
                        added_ts = True
                if added_ts:
                    cur_m_hist.sort()
                    cur_k_hist.sort()
                    min_iv = _g().get_model_min_interval_s(m_log, self.cfg)
                    if min_iv > 0 and cur_m_hist[-1] + min_iv > now:
                        self._next_allowed_ts[pair_rpm] = max(
                            self._next_allowed_ts.get(pair_rpm, 0.0),
                            cur_m_hist[-1] + min_iv,
                        )
        except Exception:
            pass
        # Loại bỏ đánh dấu manual_key / manual_pair cũ nếu manual_locked_keys.json đã mở khóa khi offline,
        # đồng thời áp dụng lại toàn bộ khóa thủ công đang hiệu lực từ manual_locked_keys.json.
        for pair in list(self._exhausted):
            rsn = (self._exhausted_meta.get(pair) or {}).get("reason")
            if (
                rsn == "manual_key"
                and pair[0] not in self._manual_locked_keys
                and pair not in self._manual_locked_pairs
            ) or (
                rsn == "manual_pair"
                and pair not in self._manual_locked_pairs
                and pair[0] not in self._manual_locked_keys
            ):
                self._exhausted.discard(pair)
                self._exhausted_meta.pop(pair, None)
                changed = True
        if self._manual_locked_keys or self._manual_locked_pairs:
            before_ml = len(self._exhausted)
            self._apply_manual_locks_unlocked()
            if len(self._exhausted) != before_ml and self._exhausted_file.exists():
                changed = True
        if changed:
            self._save_quota_state_unlocked()

    def _apply_disabled_keys_unlocked(self) -> None:
        """Đảm bảo mọi API key đang cách ly vĩnh viễn đều bị khóa trên toàn bộ model (kể cả sau reset 15:00 VN)."""
        if not self._disabled_keys or not self._api_keys:
            return
        models = self._all_configured_models()
        key_set = set(self._api_keys)
        for dk, info in self._disabled_keys.items():
            if dk not in key_set:
                continue
            d_kind = str((info or {}).get("kind") or "invalid_key")
            d_err = str((info or {}).get("error") or "")[:500]
            d_at = str((info or {}).get("detected_at") or datetime.now().isoformat(timespec="seconds"))
            for m in models:
                self._exhausted.add((dk, m))
                self._exhausted_meta[(dk, m)] = {
                    "reason": "invalid_key",
                    "disabled_kind": d_kind,
                    "error": d_err,
                    "at": d_at,
                }
                self._idle_429_strikes.pop((dk, m), None)
                self._key_zero_regional_streak.pop((dk, m), None)

    def _apply_manual_locks_unlocked(self) -> None:
        """Đảm bảo mọi API key hoặc cặp `(key, model)` người dùng tự khóa đều được đưa vào `_exhausted`."""
        if not self._api_keys or (not self._manual_locked_keys and not self._manual_locked_pairs):
            return
        models = self._all_configured_models()
        key_set = set(self._api_keys)
        now_iso = datetime.now().isoformat(timespec="seconds")
        for mk, info in self._manual_locked_keys.items():
            if mk not in key_set:
                continue
            note_txt = str((info or {}).get("note") or "")[:500]
            at_txt = str((info or {}).get("locked_at") or now_iso)
            is_perm = not bool((info or {}).get("cycle_date"))
            targets = list(dict.fromkeys([*models, *[m for (k2, m) in self._manual_locked_pairs if k2 == mk]]))
            for m in targets:
                pair = (mk, m)
                cur_reason = (self._exhausted_meta.get(pair) or {}).get("reason")
                self._exhausted.add(pair)
                if cur_reason != "invalid_key":
                    self._exhausted_meta[pair] = {
                        "reason": "manual_key",
                        "error": note_txt,
                        "at": at_txt,
                        "manual_permanent": is_perm,
                    }
                self._idle_429_strikes.pop(pair, None)
                self._key_zero_regional_streak.pop(pair, None)
        for (mk, mm), info in self._manual_locked_pairs.items():
            if mk not in key_set or not mm or mk in self._manual_locked_keys:
                continue
            pair = (mk, mm)
            cur_reason = (self._exhausted_meta.get(pair) or {}).get("reason")
            self._exhausted.add(pair)
            if cur_reason != "invalid_key":
                note_txt = str((info or {}).get("note") or "")[:500]
                at_txt = str((info or {}).get("locked_at") or now_iso)
                is_perm = not bool((info or {}).get("cycle_date"))
                self._exhausted_meta[pair] = {
                    "reason": "manual_pair",
                    "error": note_txt,
                    "at": at_txt,
                    "manual_permanent": is_perm,
                }
            self._idle_429_strikes.pop(pair, None)
            self._key_zero_regional_streak.pop(pair, None)

    def _sync_external_locks_unlocked(self) -> None:
        """Đồng bộ nhanh khóa thủ công / khóa vĩnh viễn nếu file trên đĩa thay đổi bởi tiến trình ngoài (vd CLI)."""
        work_p = self._exhausted_file.parent
        cur_ml_sig = self._file_sig(self._manual_locked_keys_file)
        if cur_ml_sig != self._manual_locks_file_sig:
            with _QUOTA_FILE_LOCK:
                m_keys, m_pairs, pruned_ml = _load_manual_locked_keys_unlocked(
                    work_p, cycle_date=self._current_cycle_date
                )
                if pruned_ml:
                    _save_manual_locked_keys_unlocked(work_p, m_keys, m_pairs)
                cur_ml_sig = self._file_sig(self._manual_locked_keys_file)
            self._manual_locks_file_sig = cur_ml_sig
            self._manual_locked_keys = m_keys
            self._manual_locked_pairs = m_pairs
            for pair in list(self._exhausted):
                rsn = (self._exhausted_meta.get(pair) or {}).get("reason")
                if rsn == "manual_key" and pair[0] not in m_keys and pair not in m_pairs:
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
                elif rsn == "manual_pair" and pair not in m_pairs and pair[0] not in m_keys:
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
            self._apply_manual_locks_unlocked()

        cur_dis_sig = self._file_sig(self._disabled_keys_file)
        if cur_dis_sig != self._disabled_keys_file_sig:
            prev_exists = self._disabled_keys_file_sig[0]
            self._disabled_keys_file_sig = cur_dis_sig
            if cur_dis_sig[0]:
                loaded_dis = _load_disabled_keys(work_p)
                self._disabled_keys.update(loaded_dis)
                self._apply_disabled_keys_unlocked()
            elif prev_exists:
                # disabled_keys.json vừa bị xóa ngoài bộ nhớ
                self._disabled_keys.clear()

    def get_anti_sweep_status(self) -> dict:
        """Trả về trạng thái cầu dao chống quét cụm (Anti-Sweep Circuit Breaker)."""
        with self._key_lock:
            now = _g().time.time()
            cutoff = now - self.anti_sweep_window_s
            recent = [e for e in self._anti_sweep_events if e[0] >= cutoff]
            self._anti_sweep_events = recent
            affected_keys = {e[1] for e in recent}
            return {
                "tripped": bool(self._anti_sweep_tripped),
                "reason": self._anti_sweep_reason,
                "tripped_at": self._anti_sweep_tripped_at,
                "affected_keys_count": len(affected_keys),
                "threshold": int(self.anti_sweep_zero_quota_threshold or 0),
                "window_s": float(self.anti_sweep_window_s),
            }

    def reset_anti_sweep(self) -> None:
        """Mở lại cầu dao Anti-Sweep sau khi người dùng đã kiểm tra và dọn dẹp danh sách API key."""
        with self._key_lock:
            self._anti_sweep_events.clear()
            self._anti_sweep_tripped = False
            self._anti_sweep_reason = ""
            self._anti_sweep_tripped_at = ""

    def _record_anti_sweep_event_unlocked(self, key: str, reason: str) -> bool:
        """Ghi nhận 1 key mới bị 429_zero_quota hoặc 401/403 suspended; bật cầu dao nếu vượt ngưỡng."""
        threshold = int(getattr(self, "anti_sweep_zero_quota_threshold", 0) or 0)
        if threshold <= 0 or not key:
            return False
        now = _g().time.time()
        cutoff = now - float(getattr(self, "anti_sweep_window_s", 900.0) or 900.0)
        self._anti_sweep_events = [e for e in self._anti_sweep_events if e[0] >= cutoff]
        self._anti_sweep_events.append((now, key, reason))
        distinct_keys = {e[1] for e in self._anti_sweep_events}
        if len(distinct_keys) >= threshold and not self._anti_sweep_tripped:
            self._anti_sweep_tripped = True
            self._anti_sweep_tripped_at = datetime.now().isoformat(timespec="seconds")
            self._anti_sweep_reason = (
                f"Cầu dao Anti-Sweep đã NGẮT KHẨN CẤP: phát hiện {len(distinct_keys)} API key liên tiếp "
                f"bị Google khóa/hạ quota về 0 ({reason}) trong {int(self.anti_sweep_window_s // 60)} phút. "
                f"Đã dừng toàn bộ hàng đợi để bảo vệ các key còn lại — hãy kiểm tra Google AI Studio và dọn lại api_keys.txt."
            )
            return True
        return bool(self._anti_sweep_tripped)

    def _quarantine_zero_quota_key_unlocked(self, key: str, model: str, error: str) -> None:
        """Khóa ngay API key bị Google đặt quota vùng = 0 trên mọi model trong chu kỳ hiện tại."""
        self._check_and_reset_cycle()
        now_iso = datetime.now().isoformat(timespec="seconds")
        err_trunc = (error or "")[:500]
        models = list(dict.fromkeys([*self._all_configured_models(), model]))
        for m_all in models:
            pair = (key, m_all)
            self._exhausted.add(pair)
            self._exhausted_meta[pair] = {
                "reason": "429_zero_quota",
                "error": err_trunc,
                "at": now_iso,
            }
            self._idle_429_strikes.pop(pair, None)
            self._key_zero_regional_streak.pop(pair, None)
            self._clear_cooldown_unlocked(key, model=m_all)
            self._advance_sticky_cursor_past_unlocked(key, m_all)
        persist_cycles = int(getattr(self, "persistent_zero_quota_cycles", 0) or 0)
        if persist_cycles > 0:
            promoted = _record_zero_quota_cycle(
                self._exhausted_file.parent,
                key,
                self._current_cycle_date,
                threshold=persist_cycles,
                error=err_trunc,
            )
            if promoted:
                self._disabled_keys[key] = {
                    "key": key,
                    "key_tail": key[-4:] if len(key) > 6 else "***",
                    "kind": "persistent_zero_quota",
                    "status_code": 429,
                    "error": err_trunc,
                    "detected_at": now_iso,
                }
                self._apply_disabled_keys_unlocked()
        self._record_anti_sweep_event_unlocked(key, "429_zero_quota")

    def _quarantine_disabled_key(
        self,
        key: str,
        kind: str,
        status_code: int | None,
        error: str,
    ) -> None:
        """Khóa toàn bộ model và lưu API key bị vô hiệu hóa / suspended vào `disabled_keys.json` để tồn tại qua các chu kỳ sau."""
        entry = _record_disabled_key(
            self._exhausted_file.parent,
            key,
            kind=kind or "invalid_key",
            status_code=status_code,
            error=error,
        )
        with self._key_lock:
            self._check_and_reset_cycle()
            if entry:
                self._disabled_keys[key] = entry
            elif key not in self._disabled_keys:
                self._disabled_keys[key] = {
                    "key": key,
                    "key_tail": key[-4:] if len(key) > 6 else "***",
                    "kind": kind or "invalid_key",
                    "status_code": status_code,
                    "error": (error or "")[:500],
                    "detected_at": datetime.now().isoformat(timespec="seconds"),
                }
            self._apply_disabled_keys_unlocked()
            for m_all in self._all_configured_models():
                self._advance_sticky_cursor_past_unlocked(key, m_all)
            self._record_anti_sweep_event_unlocked(key, kind or "invalid_key")
            self._save_quota_state_unlocked()

    def _record_zero_regional_and_cooldown_unlocked(
        self,
        key: str,
        model: str,
        err_lower: str,
    ) -> float:
        """Đặt thời gian hạ nhiệt cho lỗi RPM theo vùng; leo thang lũy thừa nếu dự án bị quota_limit_value=0 kéo dài."""
        cd_s = max(_g()._COOLDOWN_S, 65.0) if _g()._COOLDOWN_S > 0 else _g()._COOLDOWN_S
        if not (_g()._COOLDOWN_S > 0 and self.backoff_max > 0.5 and _is_zero_quota_limit_token(err_lower)):
            self._set_cooldown(key, cd_s, model=model, reason="regional_rpm")
            return cd_s

        streak = self._key_zero_regional_streak.get((key, model), 0) + 1
        self._key_zero_regional_streak[(key, model)] = streak
        # Bảo toàn invariant BUG-040 trong 3 lần đầu (65s); chỉ leo thang mạnh từ lần thứ 4 liên tiếp vẫn limit=0
        if streak >= 6:
            cd_s = max(cd_s, 7200.0)
        elif streak == 5:
            cd_s = max(cd_s, 3600.0)
        elif streak == 4:
            cd_s = max(cd_s, 900.0)
        self._set_cooldown(key, cd_s, model=model, reason="regional_rpm")

        if streak >= 4:
            affected_models = sum(
                1 for (zk, _zm), cnt in self._key_zero_regional_streak.items()
                if zk == key and cnt >= 4
            )
            if affected_models >= 3:
                spread_cd = max(cd_s, 3600.0)
                for m_other in self._all_configured_models():
                    if m_other != model and (key, m_other) not in self._exhausted:
                        self._set_cooldown(key, spread_cd, model=m_other, reason="regional_rpm")
        return cd_s

    def _mark_exhausted(
        self,
        key: str,
        model: str,
        *,
        reason: str = "manual",
        error: str = "",
        disabled_kind: str = "",
    ) -> None:
        with self._key_lock:
            self._check_and_reset_cycle()
            self._exhausted.add((key, model))
            cur_rsn = (self._exhausted_meta.get((key, model)) or {}).get("reason")
            # Không ghi đè nhãn khóa thủ công nếu người dùng đã tự khóa key/cặp trong lúc request đang bay
            if cur_rsn in ("manual_key", "manual_pair") and reason != "invalid_key":
                self._save_quota_state_unlocked()
                return
            meta = {
                "reason": reason,
                "error": error[:500] if error else "",
                "at": datetime.now().isoformat(timespec="seconds"),
            }
            if disabled_kind:
                meta["disabled_kind"] = disabled_kind
            self._exhausted_meta[(key, model)] = meta
            self._advance_sticky_cursor_past_unlocked(key, model)
            self._save_quota_state_unlocked()

    def lock_quota(
        self,
        key: str,
        model: str | None = None,
        *,
        permanent: bool | None = None,
        note: str = "",
    ) -> int:
        """Khóa thủ công toàn bộ API key (`model is None`) hoặc 1 cặp `(key, model)` để hệ thống không gọi nữa.

        - Toàn bộ key (`model is None`): mặc định `permanent=True` (bền vững qua reset 15:00 VN cho tới khi người dùng tự mở).
        - Theo model (`model is not None`): mặc định `permanent=False` (khóa hết chu kỳ hiện tại tới 15:00 VN, trừ khi `permanent=True`).
        """
        if not key or not key.strip():
            raise ValueError("API key cần khóa không hợp lệ.")
        key = key.strip()
        model_clean = model.strip() if isinstance(model, str) and model.strip() else None
        eff_permanent = (True if model_clean is None else False) if permanent is None else bool(permanent)
        tail = key[-4:] if len(key) > 6 else "***"
        note_clean = (note or "").strip()[:500]

        with self._key_lock:
            self._check_and_reset_cycle()
            today = self._current_cycle_date
            cdate = "" if eff_permanent else today
            now_iso = datetime.now().isoformat(timespec="seconds")

            with _QUOTA_FILE_LOCK:
                lk, lp, _ = _load_manual_locked_keys_unlocked(
                    self._exhausted_file.parent, cycle_date=today
                )
                if model_clean is None:
                    default_note = (
                        "Người dùng tự khóa thủ công cả key (giữ qua reset 15:00 VN tới khi tự mở)"
                        if eff_permanent
                        else "Người dùng tự khóa thủ công cả key trong chu kỳ hôm nay (tới 15:00 VN)"
                    )
                    lk[key] = {
                        "key": key,
                        "key_tail": tail,
                        "note": note_clean or default_note,
                        "locked_at": now_iso,
                        "cycle_date": cdate,
                    }
                    for p in [pair for pair in lp if pair[0] == key]:
                        lp.pop(p, None)
                    targets = list(
                        dict.fromkeys([*self._all_configured_models(), *[m for (k2, m) in lp if k2 == key]])
                    )
                else:
                    default_note = (
                        f"Người dùng tự khóa thủ công cho {model_clean} (tới khi tự mở)"
                        if eff_permanent
                        else f"Người dùng tự khóa thủ công cho {model_clean} trong chu kỳ hôm nay (tới 15:00 VN)"
                    )
                    lp[(key, model_clean)] = {
                        "key": key,
                        "model": model_clean,
                        "key_tail": tail,
                        "note": note_clean or default_note,
                        "locked_at": now_iso,
                        "cycle_date": cdate,
                    }
                    targets = [model_clean]
                _save_manual_locked_keys_unlocked(self._exhausted_file.parent, lk, lp)
                self._manual_locked_keys = lk
                self._manual_locked_pairs = lp
                self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)

            self._apply_manual_locks_unlocked()
            self._clear_cooldown_unlocked(key, model=model_clean)
            for m_t in targets:
                self._advance_sticky_cursor_past_unlocked(key, m_t)
            self._save_quota_state_unlocked()
            return max(1, len(targets))

    def unlock_quota(
        self,
        key: str | None = None,
        model: str | None = None,
        *,
        include_disabled: bool = False,
        include_manual: bool = False,
    ) -> int:
        """Mở khóa trạng thái hết RPD / strikes_429 / cooldown / khóa thủ công cho (key, model) chỉ định.

        Khi mở khóa hàng loạt (`key is None`), mặc định vẫn GIỮ NGUYÊN:
        - Các key bị Google khóa/suspended (`disabled_keys.json` / `invalid_key`), trừ khi `include_disabled=True`.
        - Các key / model do người dùng tự khóa thủ công (`manual_locked_keys.json` / `manual_key` / `manual_pair`),
          trừ khi `include_manual=True`.
        """
        allow_unlock_disabled = bool(include_disabled or key is not None)
        allow_unlock_manual = bool(include_manual or key is not None)
        with self._key_lock:
            self._check_and_reset_cycle()
            unlocked = 0

            def _matches(k_val: str, m_val: str) -> bool:
                return (key is None or k_val == key) and (model is None or m_val == model)

            if allow_unlock_manual and (self._manual_locked_keys or self._manual_locked_pairs):
                with _QUOTA_FILE_LOCK:
                    lk, lp, pruned_ml = _load_manual_locked_keys_unlocked(
                        self._exhausted_file.parent, cycle_date=self._current_cycle_date
                    )
                    ml_removed = _remove_manual_locks_unlocked(lk, lp, key=key, model=model)
                    if ml_removed > 0 or pruned_ml:
                        _save_manual_locked_keys_unlocked(self._exhausted_file.parent, lk, lp)
                    self._manual_locked_keys = lk
                    self._manual_locked_pairs = lp
                    self._manual_locks_file_sig = self._file_sig(self._manual_locked_keys_file)
                unlocked += ml_removed
            elif allow_unlock_manual:
                # Dù _manual_locked_* rỗng trong RAM, vẫn kiểm tra nếu trên đĩa vừa bị ghi
                self._sync_external_locks_unlocked()

            def _is_preserved_disabled(k_val: str, m_val: str) -> bool:
                rsn = (self._exhausted_meta.get((k_val, m_val)) or {}).get("reason")
                if k_val in self._manual_locked_keys or (k_val, m_val) in self._manual_locked_pairs:
                    return True
                if not allow_unlock_manual and rsn in ("manual_key", "manual_pair"):
                    return True
                if allow_unlock_disabled:
                    return False
                if k_val in self._disabled_keys:
                    return True
                return rsn == "invalid_key"

            if allow_unlock_disabled and self._disabled_keys:
                if key is not None:
                    if self._disabled_keys.pop(key, None) is not None:
                        unlocked += 1
                    _remove_disabled_keys(self._exhausted_file.parent, {key})
                else:
                    unlocked += len(self._disabled_keys)
                    self._disabled_keys.clear()
                    _remove_disabled_keys(self._exhausted_file.parent, None)
                self._disabled_keys_file_sig = self._file_sig(self._disabled_keys_file)

            for pair in list(self._exhausted):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._exhausted.discard(pair)
                    self._exhausted_meta.pop(pair, None)
                    unlocked += 1
            for pair in list(self._exhausted_meta):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._exhausted_meta.pop(pair, None)
            for pair in list(self._idle_429_strikes):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._idle_429_strikes.pop(pair, None)
                    unlocked = max(unlocked, 1)
            for pair in list(self._key_zero_regional_streak):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._key_zero_regional_streak.pop(pair, None)
                    unlocked = max(unlocked, 1)
            for pair in list(self._next_allowed_ts):
                if _matches(pair[0], pair[1]) and not _is_preserved_disabled(pair[0], pair[1]):
                    self._next_allowed_ts.pop(pair, None)
            if key is None and model is None:
                if self._key_cooldown or self._pair_cooldown or self._model_outage_until:
                    unlocked = max(
                        unlocked,
                        len(self._key_cooldown),
                        len(self._pair_cooldown),
                        len(self._model_outage_until),
                    )
                self._pair_cooldown.clear()
                self._pair_cooldown_reason.clear()
                self._legacy_key_cooldown_keys.clear()
                self._key_cooldown_reason.clear()
                self._key_cooldown.clear()
                self._model_503_streak.clear()
                self._model_timeout_streak.clear()
                self._model_outage_until.clear()
                self._model_outage_set_at.clear()
                self._model_outage_strikes.clear()
                self._model_timeout_outage_strikes.clear()
                self._model_recovering.clear()
                self._model_outage_probe_owner.clear()
                self._outage_unlock_seq += 1
                for ev_o in self._model_outage_events.values():
                    ev_o.set()
                self._model_outage_events.clear()
                self._step_slow_model_until.clear()
                self._step_slow_model_set_at.clear()
                self._step_slow_strikes.clear()
                self._step_slow_recovering.clear()
                self._step_slow_probe_owner.clear()
            elif key is not None and model is None:
                if self._clear_cooldown_unlocked(key, model=None) > 0:
                    unlocked = max(unlocked, 1)
            elif key is not None and model is not None:
                if self._clear_cooldown_unlocked(key, model=model) > 0:
                    unlocked = max(unlocked, 1)
            else:
                for pair in [p for p in self._pair_cooldown if p[1] == model]:
                    if self._clear_cooldown_unlocked(pair[0], model=pair[1]) > 0:
                        unlocked = max(unlocked, 1)
                cleared_outage = False
                if model in self._model_outage_until:
                    cleared_outage = True
                self._model_503_streak.pop(model, None)
                self._model_timeout_streak.pop(model, None)
                self._model_outage_until.pop(model, None)
                self._model_outage_set_at.pop(model, None)
                self._model_outage_strikes.pop(model, None)
                self._model_timeout_outage_strikes.pop(model, None)
                self._model_recovering.discard(model)
                self._model_outage_probe_owner.pop(model, None)
                self._outage_unlock_seq += 1
                self._notify_model_outage_unlocked(model)
                if cleared_outage:
                    unlocked = max(unlocked, 1)
            self._apply_manual_locks_unlocked()
            self._save_quota_state_unlocked()
            return unlocked

    def probe_key_model(self, key: str, model: str) -> dict:
        """Gửi 1 request kiểm tra thực tế tới Google API cho cặp (key, model) để đối chiếu còn/hết RPD.

        - Tuyệt đối không gửi request nếu key/cặp đã bị người dùng khóa thủ công.
        - Không dùng cơ chế xoay key hay bỏ qua key đã đánh dấu _exhausted.
        - Nếu API phản hồi thành công -> mở khóa (key, model) và ghi nhận 1 RPD.
        - Nếu Google trả 429 -> phân biệt rõ QPS / RPM-TPM / Daily RPD và trả nguyên văn lỗi để đối chiếu.
        """
        with self._key_lock:
            self._check_and_reset_cycle()
            try:
                idx = self._api_keys.index(key) + 1
            except ValueError:
                idx = 1
            key_lbl = _format_key_label(idx, key)
            cell_rsn = (self._exhausted_meta.get((key, model)) or {}).get("reason")
            if (
                key in self._manual_locked_keys
                or (key, model) in self._manual_locked_pairs
                or cell_rsn in ("manual_key", "manual_pair")
            ):
                is_whole_key = key in self._manual_locked_keys or cell_rsn == "manual_key"
                return {
                    "ok": True,
                    "outcome": "manual_locked",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Đang khóa thủ công (không gửi request)",
                    "message": (
                        f"{key_lbl} đang được bạn TỰ KHÓA THỦ CÔNG"
                        + (" (cả key)" if is_whole_key else f" trên {model}")
                        + ". Hệ thống từ chối gửi request test tới Google để bảo vệ API key. Hãy bấm Mở khóa nếu bạn muốn dùng lại."
                    ),
                    "error": "",
                }
            sdk_client = self._get_or_create_client(key)

        wait_s, reserved_ts = self._reserve_specific_key_wait(key, model)
        if wait_s > 0:
            _g().time.sleep(wait_s + 0.05)
        self._update_call_timestamp(key, model, reserved_ts, _g().time.time())

        probe_kwargs: dict = {
            "model": model,
            "input": "Reply with OK.",
            "generation_config": {"max_output_tokens": 256},
            "store": False,
            "timeout": 25.0,
        }
        if _supports_automatic_continuation(getattr(sdk_client.interactions, "create", None)):
            probe_kwargs["automatic_continuation"] = False

        try:
            probe_resp = sdk_client.interactions.create(**probe_kwargs)
            hops = max(1, len(_extract_continuation_ids(probe_resp)))
            if hops > 1:
                self._record_extra_hops(key, model, hops - 1)
            self._increment_rpd(model, key, category="ok", count=hops)
            with self._key_lock:
                self._exhausted.discard((key, model))
                self._exhausted_meta.pop((key, model), None)
                self._idle_429_strikes.pop((key, model), None)
                self._key_zero_regional_streak.pop((key, model), None)
                if key in self._disabled_keys:
                    self._disabled_keys.pop(key, None)
                    _remove_disabled_keys(self._exhausted_file.parent, {key})
                    for m_all in self._all_configured_models():
                        if (self._exhausted_meta.get((key, m_all)) or {}).get("reason") == "invalid_key":
                            self._exhausted.discard((key, m_all))
                            self._exhausted_meta.pop((key, m_all), None)
                self._clear_cooldown_unlocked(key, model=model)
                self._save_quota_state_unlocked()
            return {
                "ok": True,
                "outcome": "available",
                "unlocked": True,
                "key_label": key_lbl,
                "model": model,
                "status_vi": "Còn RPD (API OK)",
                "message": f"{key_lbl} trên {model} vẫn CÒN RPD! Đã mở khóa và sẵn sàng sử dụng.",
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            err_str = _redact(f"{type(exc).__name__}: {exc}", self._api_keys)
            st_code = _status_of(exc)
            err_lower = err_str.lower()
            is_429 = (
                st_code == 429
                or "resource_exhausted" in err_lower
                or "resource has been exhausted" in err_lower
                or "exceeded a quota" in err_lower
                or "quota exceeded" in err_lower
                or "too_many_requests" in err_lower
            )
            if is_429:
                if _is_payload_qps_429(err_lower):
                    with self._key_lock:
                        self._key_qps_counts[(key, model)] = self._key_qps_counts.get((key, model), 0) + 1
                        self._save_quota_state_unlocked()
                    return {
                        "ok": True,
                        "outcome": "rate_limited_qps",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Bị giới hạn QPS tạm thời",
                        "message": f"{key_lbl} trên {model} gặp 429 QPS payload trùng lặp (chưa kết luận hết RPD).",
                        "error": err_str,
                    }
                if _is_regional_rpm_429(err_lower):
                    with self._key_lock:
                        self._key_regional_rpm_counts[(key, model)] = (
                            self._key_regional_rpm_counts.get((key, model), 0) + 1
                        )
                        if _is_zero_quota_limit_token(err_lower):
                            self._quarantine_zero_quota_key_unlocked(key, model, err_str)
                            self._save_quota_state_unlocked()
                            zero_quarantined = True
                        else:
                            self._record_zero_regional_and_cooldown_unlocked(key, model, err_lower)
                            self._save_quota_state_unlocked()
                            zero_quarantined = False
                    if zero_quarantined:
                        return {
                            "ok": True,
                            "outcome": "exhausted_rpd",
                            "unlocked": False,
                            "key_label": key_lbl,
                            "model": model,
                            "status_vi": "Project bị đặt quota vùng = 0 (nghi Warned)",
                            "message": (
                                f"{key_lbl} bị Google đặt hạn mức vùng = 0 ('quota_limit_value': '0') "
                                "— project có thể đang bị Warned/Restricted. Đã tự khóa trên mọi model "
                                "trong chu kỳ này để tránh gửi lặp."
                            ),
                            "error": err_str,
                        }
                    return {
                        "ok": True,
                        "outcome": "rate_limited_regional_rpm",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Giới hạn RPM theo vùng (chưa hết RPD)",
                        "message": (
                            f"{key_lbl} trên {model} gặp giới hạn RPM theo vùng "
                            f"('Request limit per minute for a region'), KHÔNG phải hết RPD ngày."
                        ),
                        "error": err_str,
                    }
                is_zero_quota_limit = _is_zero_quota_limit_token(err_lower)
                is_daily = is_zero_quota_limit or any(t in err_lower for t in (
                    "per day", "per_day", "perday", "requests per day", "requestsperday",
                    "tokensperday", "daily", "rpd", "limit: 0",
                ))
                is_rpm = (not is_zero_quota_limit) and any(t in err_lower for t in (
                    "per minute", "per_minute", "perminute", "requests per minute", "requestsperminute",
                    "tokensperminute", "rpm", "tpm",
                ))
                if is_rpm and not is_daily:
                    with self._key_lock:
                        cd_s = max(_g()._COOLDOWN_S, 65.0) if _g()._COOLDOWN_S > 0 else 0.0
                        self._set_cooldown(key, cd_s, model=model, reason="rpm")
                        self._save_quota_state_unlocked()
                    return {
                        "ok": True,
                        "outcome": "rate_limited_rpm",
                        "unlocked": False,
                        "key_label": key_lbl,
                        "model": model,
                        "status_vi": "Chạm giới hạn RPM/TPM tạm thời",
                        "message": f"{key_lbl} trên {model} đang chạm giới hạn theo phút (RPM/TPM), có thể vẫn còn RPD ngày.",
                        "error": err_str,
                    }
                if is_daily:
                    self._mark_exhausted(key, model, reason="429_daily", error=err_str)
                else:
                    self._mark_exhausted(key, model, reason="429_probe", error=err_str)
                return {
                    "ok": True,
                    "outcome": "exhausted_rpd",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Hết RPD (Google trả 429)",
                    "message": f"{key_lbl} trên {model} bị Google trả về 429: chưa dùng lại được lúc này.",
                    "error": err_str,
                }
            perm_kind = _classify_permanent_key_error(err_lower, st_code)
            if perm_kind is not None:
                self._quarantine_disabled_key(key, perm_kind, st_code, err_str)
                is_suspended = perm_kind in ("suspended_sa", "suspended_project")
                return {
                    "ok": True,
                    "outcome": "invalid_key",
                    "disabled_kind": perm_kind,
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Key bị Google khóa / suspended" if is_suspended else "Key lỗi (401/403)",
                    "message": (
                        f"{key_lbl} bị Google vô hiệu hóa/tạm ngưng ({perm_kind}). Đã cách ly vĩnh viễn trên mọi model (giữ qua reset 15:00 VN)."
                        if is_suspended
                        else f"{key_lbl} bị từ chối xác thực/quyền (401/403). Đã khóa trên mọi model."
                    ),
                    "error": err_str,
                }
            if st_code == 404:
                return {
                    "ok": True,
                    "outcome": "model_not_found",
                    "unlocked": False,
                    "key_label": key_lbl,
                    "model": model,
                    "status_vi": "Không tìm thấy model (404)",
                    "message": f"Model {model} không khả dụng cho {key_lbl} (404).",
                    "error": err_str,
                }
            if _error_consumes_rpd(err_str, st_code):
                self._increment_rpd(model, key, category="transient")
            return {
                "ok": True,
                "outcome": "transient",
                "unlocked": False,
                "key_label": key_lbl,
                "model": model,
                "status_vi": "Quá tải 503 / Lỗi mạng",
                "message": f"{key_lbl} trên {model} gặp lỗi tạm thời (503/Timeout/Mạng), chưa xác nhận được RPD.",
                "error": err_str,
            }
