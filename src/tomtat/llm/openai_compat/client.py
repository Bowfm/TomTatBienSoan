"""OpenAICompatClient — gọi endpoint chuẩn OpenAI (/chat/completions) như gemini-web-to-api."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import threading
import time

import requests

from ...textutil import nfc
from ..base import (
    BaseClient,
    LLMAllProxyLockedError,
    LLMCancelledError,
    LLMError,
    LLMResult,
    _is_connection_error,
    _is_timeout_error,
    _status_of,
    check_not_cancelled,
    get_active_cancel_event,
    get_active_model_override,
    normalize_model_override,
    sleep_with_cancel,
    write_log,
)
from .json_repair import (
    _detect_missing_reasoning,
    _detect_model_downgrade,
    _extract_choice_content,
    _extract_error_message,
    _format_inline_schema_instruction,
    _is_canned_refusal,
    _is_proxy_backend_generate_error,
    _is_proxy_deadline_error,
    _is_proxy_empty_response_error,
    _is_proxy_rate_limit_error,
    _is_session_expired_error,
    _is_transient_connection_drop,
    _is_unsupported_model_error,
    _normalize_reasoning_effort,
    _normalize_usage,
    _snippet,
    _try_parse_json_dict,
    _validate_and_normalize_schema,
)
from .policies import model_requires_anti_hang_tool40
from .pool import _OpenAIProxyPoolMixin, _ProxyEndpointState
from .probe import _is_local_url, _proxy_label, _proxy_short_tag


class OpenAICompatClient(_OpenAIProxyPoolMixin, BaseClient):
    """LLM Client chuẩn OpenAI (`/chat/completions`) dành cho `gemini-web-to-api` (hỗ trợ 1 hoặc nhiều tài khoản Proxy song song)."""

    provider = "openai_compat"


    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self._pool_lock = threading.Lock()
        self._pool_cond = threading.Condition(self._pool_lock)
        self._pace_lock = self._pool_lock
        self._endpoints: list[_ProxyEndpointState] = []
        self._rr_cursor: int = 0
        self._next_global_dispatch_ts: float = 0.0
        self._prev_strict_model: bool | None = None
        self._prev_require_reasoning: bool | None = None
        self.sync_config(cfg)

    def _raise_if_all_proxy_locked(self) -> None:
        """Ném LLMAllProxyLockedError nếu toàn bộ tài khoản Proxy đều đang bị khóa tạm thủ công."""
        with self._pool_lock:
            self._sync_manual_locks_unlocked()
            if not self._endpoints or any(not ep.manual_locked for ep in self._endpoints):
                return
            msg, earliest = self._build_all_locked_error_message_unlocked()
        if earliest is not None:
            raise LLMAllProxyLockedError(
                msg,
                unlock_in_s=float(earliest["remaining_s"]),
                unlock_at=str(earliest["unlock_at"]),
                unlock_at_epoch=float(earliest["unlock_at_epoch"]),
                earliest_label=str(earliest["short_label"]),
                has_schedule=True,
            )
        raise LLMAllProxyLockedError(msg, has_schedule=False)

    def _build_payload(
        self,
        *,
        model: str,
        step: str,
        system: str,
        prompt: str,
        schema: dict | None,
        repair_hint: str = "",
        reasoning_effort: str | None = None,
        use_response_format: bool | None = None,
    ) -> dict:
        sys_txt = (system or "").strip()
        user_txt = (prompt or "").strip()
        eff_use_rf = self.use_response_format if use_response_format is None else bool(use_response_format)
        schema_block = (
            _format_inline_schema_instruction(schema)
            if (not eff_use_rf and isinstance(schema, dict) and schema)
            else ""
        )

        if self.send_system_as_user or not sys_txt:
            # Giữ đúng bố cục doc-first: văn bản gốc + nhiệm vụ ở đầu -> nguyên tắc hệ thống -> định dạng JSON -> gợi ý sửa
            parts = [user_txt]
            if sys_txt:
                parts.append(f"---\nNGUYÊN TẮC HỆ THỐNG:\n{sys_txt}")
            if schema_block:
                parts.append(schema_block)
            if repair_hint:
                parts.append(repair_hint)
            messages = [{"role": "user", "content": "\n\n".join(p for p in parts if p)}]
        else:
            parts = [user_txt]
            if schema_block:
                parts.append(schema_block)
            if repair_hint:
                parts.append(repair_hint)
            messages = [
                {"role": "system", "content": sys_txt},
                {"role": "user", "content": "\n\n".join(p for p in parts if p)},
            ]

        payload: dict = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        effort = (
            _normalize_reasoning_effort(reasoning_effort)
            if reasoning_effort is not None
            else self._reasoning_effort_for_step(step, model)
        )
        if effort:
            payload["reasoning_effort"] = effort
        if eff_use_rf and isinstance(schema, dict) and schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": f"tomtat_{step}",
                    "schema": schema,
                },
            }
        if self.temperature is not None:
            payload["temperature"] = float(self.temperature)
        if self.max_tokens is not None:
            payload["max_tokens"] = int(self.max_tokens)
        return payload

    def _http_post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict,
        timeout_s: float,
        cancel_ev: threading.Event | None,
    ) -> requests.Response:
        """Gửi HTTP POST có hỗ trợ hủy tức thì qua `cancel_ev`. `timeout_s <= 0` = không giới hạn thời gian đọc."""
        check_not_cancelled(cancel_ev)
        sess = requests.Session()
        if _is_local_url(url):
            sess.trust_env = False
        read_timeout = None if (timeout_s is None or float(timeout_s) <= 0.0) else float(timeout_s)

        if cancel_ev is None:
            try:
                return sess.post(url, headers=headers, json=payload, timeout=(15.0, read_timeout))
            finally:
                try:
                    sess.close()
                except Exception:
                    pass

        result_box: dict[str, object] = {}
        done_ev = threading.Event()

        def _worker() -> None:
            try:
                result_box["resp"] = sess.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(15.0, read_timeout),
                )
            except BaseException as exc:  # noqa: BLE001
                result_box["exc"] = exc
            finally:
                done_ev.set()

        t = threading.Thread(target=_worker, daemon=True, name="tomtat_openai_compat_http")
        t.start()
        try:
            while not done_ev.wait(timeout=0.15):
                if cancel_ev.is_set():
                    try:
                        sess.close()
                    except Exception:
                        pass
                    raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
            if cancel_ev.is_set():
                raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")
            if "exc" in result_box:
                raise result_box["exc"]  # type: ignore[misc]
            return result_box["resp"]  # type: ignore[return-value]
        finally:
            try:
                sess.close()
            except Exception:
                pass

    def generate_json(
        self,
        step: str,
        system: str,
        prompt: str,
        schema: dict,
        *,
        log_dir: Path | None = None,
        attempt: int = 0,
        context: dict | None = None,  # noqa: ARG002
        model_override: str | None = None,
    ) -> LLMResult:
        self.sync_config()
        cancel_ev = get_active_cancel_event()
        check_not_cancelled(cancel_ev)

        strict_override = normalize_model_override(model_override) or get_active_model_override()
        models_chain = [strict_override] if strict_override else self.models_chain_for_step(step)
        if not models_chain:
            raise LLMError("Chưa cấu hình model nào trong mục openai_compat.")
        if not self.base_urls:
            raise LLMError("Chưa cấu hình openai_compat.base_url.")
        self._raise_if_all_proxy_locked()

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        secrets = [self.api_key] if self.api_key else None
        last_err: str = ""
        net_try = 0

        excluded_by_model: dict[str, set[str]] = {m: set() for m in models_chain}
        downgraded_urls_by_model: dict[str, set[str]] = {}
        exhausted_models: set[str] = set()
        max_failovers = max(1, len(self.base_urls) * len(models_chain) + len(models_chain))
        failover_count = 0

        while failover_count < max_failovers:
            failover_count += 1
            active_models = [m for m in models_chain if m not in exhausted_models]
            if not active_models or not self._has_candidate_for_models(
                active_models, excluded_by_model, for_step=step
            ):
                if not last_err:
                    last_err = self._summarize_disabled_endpoints_error(
                        active_models[0] if active_models else models_chain[0],
                        step=step,
                    )
                break

            repair_hint = ""
            cur_model = active_models[0]
            cur_effort = self._reasoning_effort_for_step(step, cur_model)
            cur_use_rf = self.use_response_format
            deadline_without_rf_hits = 0
            saw_deadline_this_model = False
            max_attempts = 1 + self.max_retries
            pin_url: str | None = None
            pin_model: str | None = None
            prefer_other_than: str | None = None
            should_failover_endpoint = False
            should_failover_model_outage = False
            fatal_raise_err: str | None = None
            fatal_cause: BaseException | None = None

            def _has_fallback_model_for(m_name: str) -> bool:
                if strict_override:
                    return False
                other_models = [m for m in active_models if m != m_name]
                return bool(other_models) and self._has_candidate_for_models(
                    other_models, excluded_by_model, for_step=step
                )

            def _format_outage_note(rem_s: float, streak: int, was_probe: bool) -> str:
                mins = max(1, int(round(rem_s / 60.0))) if rem_s >= 60.0 else 0
                dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(rem_s))}s"
                if was_probe:
                    return f" (thăm dò lại vẫn nghẽn -> tiếp tục hạ nhiệt {dur_txt} & chuyển sang model dự phòng)"
                return f" (mở mạch ngắt nghẽn {dur_txt} sau {streak} lỗi liên tiếp -> chuyển sang model dự phòng)"

            for m_try in range(1, max_attempts + 1):
                check_not_cancelled(cancel_ev)
                if not self._has_candidate_for_models(
                    active_models,
                    excluded_by_model,
                    pin_url=pin_url,
                    pin_model=pin_model,
                    for_step=step,
                ):
                    if not last_err:
                        last_err = self._summarize_disabled_endpoints_error(cur_model, step=step)
                    break

                net_try += 1
                t_start = time.time()
                stem_name = (
                    log_dir.parent.name
                    if (log_dir is not None and log_dir.name == "logs")
                    else ""
                )
                initial_key_label = (
                    "Chờ tài khoản Proxy rảnh"
                    if len(self._endpoints) > 1
                    else self.key_label
                )
                wait_model = pin_model or active_models[0]
                wait_effort = self._reasoning_effort_for_step(step, wait_model)
                record: dict = {
                    "step": step,
                    "attempt": attempt,
                    "net_try": net_try,
                    "provider": "openai_compat",
                    "model": wait_model,
                    "requested_model": wait_model,
                    **({"model_override": strict_override} if strict_override else {}),
                    "key_label": initial_key_label,
                    "timeout_s": self.timeout_s,
                    **({"reasoning_effort": wait_effort} if wait_effort else {}),
                    "use_response_format": bool(cur_use_rf),
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "started_epoch": round(t_start, 3),
                    "in_progress": True,
                    "phase": "waiting_pace",
                    "status": "running",
                    "system": system,
                    "prompt": prompt,
                    "schema": schema,
                }
                log_path = write_log(log_dir, record, secrets)
                ep: _ProxyEndpointState | None = None
                probe_held_model: str | None = None
                ep_probe_held: tuple[_ProxyEndpointState, str] | None = None
                dg_probe_held: tuple[_ProxyEndpointState, str] | None = None
                mr_probe_held: tuple[_ProxyEndpointState, str] | None = None

                try:
                    (
                        ep,
                        acquired_model,
                        waited_s,
                        acquired_is_probe,
                        acquired_is_ep_probe,
                        acquired_is_dg_probe,
                        acquired_is_mr_probe,
                    ) = self._acquire_endpoint_all_probes(
                        candidate_models=active_models,
                        excluded_by_model=excluded_by_model,
                        pin_url=pin_url,
                        pin_model=pin_model,
                        prefer_other_than=prefer_other_than,
                        cancel_ev=cancel_ev,
                        active_stem=stem_name,
                        active_step=step,
                    )
                    if ep is None:
                        all_locked_info = self.get_all_locked_wait_info()
                        if all_locked_info is not None:
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="skipped",
                                action="all_proxy_locked",
                                duration_s=round(time.time() - t_start, 3),
                                error=self._summarize_disabled_endpoints_error(wait_model, step=step),
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            self._raise_if_all_proxy_locked()
                        if not last_err:
                            last_err = self._summarize_disabled_endpoints_error(wait_model, step=step)
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            duration_s=round(time.time() - t_start, 3),
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        break

                    cur_model = acquired_model or wait_model
                    if acquired_is_probe:
                        probe_held_model = cur_model
                        record["outage_probe"] = True
                    if acquired_is_ep_probe:
                        ep_probe_held = (ep, cur_model)
                        record["endpoint_refusal_probe"] = True
                    if acquired_is_dg_probe:
                        dg_probe_held = (ep, cur_model)
                        record["endpoint_downgrade_probe"] = True
                    if acquired_is_mr_probe:
                        mr_probe_held = (ep, cur_model)
                        record["endpoint_missing_reasoning_probe"] = True
                    cur_effort = self._reasoning_effort_for_step(step, cur_model)
                    endpoint = f"{ep.base_url}/chat/completions"
                    record.update(
                        model=cur_model,
                        requested_model=cur_model,
                        key_label=ep.label,
                        endpoint_url=ep.base_url,
                        phase="calling_api",
                        pace_wait_s=round(waited_s, 3),
                        wait_s=round(waited_s, 3),
                    )
                    if cur_effort:
                        record["reasoning_effort"] = cur_effort
                    else:
                        record.pop("reasoning_effort", None)
                    write_log(log_dir, record, secrets, log_path=log_path)

                    payload = self._build_payload(
                        model=cur_model,
                        step=step,
                        system=system,
                        prompt=prompt,
                        schema=schema,
                        repair_hint=repair_hint,
                        reasoning_effort=cur_effort,
                        use_response_format=cur_use_rf,
                    )
                    t_call = time.time()
                    try:
                        sem = BaseClient._semaphore
                        if sem is not None:
                            with sem:
                                resp = self._http_post(
                                    endpoint,
                                    headers=headers,
                                    payload=payload,
                                    timeout_s=self.timeout_s,
                                    cancel_ev=cancel_ev,
                                )
                        else:
                            resp = self._http_post(
                                endpoint,
                                headers=headers,
                                payload=payload,
                                timeout_s=self.timeout_s,
                                cancel_ev=cancel_ev,
                            )
                    finally:
                        self._release_endpoint(ep)
                        ep = None
                    # Ghi nhớ endpoint vừa gọi cho xử lý lỗi / failover phía dưới
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_call, 3)

                    resp_headers = getattr(resp, "headers", None) or {}
                    hdr_tool40_rejected = str(resp_headers.get("X-Gemini-Tool40-Rejected") or "").strip() == "1"
                    if hdr_tool40_rejected and cur_ep_obj is not None:
                        self._mark_endpoint_tool40_rejected(cur_ep_obj, True)
                        record["tool40_rejected"] = True
                    # BUG-123: Nếu tài khoản bị Google từ chối cờ inner[49]=40 (vd TK .edu dính BardErrorInfo 1061)
                    # khi pool vẫn còn tài khoản Pro khỏe, KHÔNG để lỗi 504/502/0-Thinking của riêng TK đó
                    # mở mạch ngắt nghẽn toàn pool (`model_outage`) làm ảnh hưởng các TK Pro.
                    is_isolated_tool40_ep = bool(
                        model_requires_anti_hang_tool40(cur_model)
                        and cur_ep_obj is not None
                        and (hdr_tool40_rejected or cur_ep_obj.tool40_rejected)
                        and self._has_candidate_endpoint(
                            exclude_urls=(excluded_by_model.get(cur_model) or set()) | {cur_ep_url},
                            for_model=cur_model,
                            for_step=step,
                            require_non_tool40=True,
                        )
                    )

                    if resp.status_code != 200:
                        err_text = _extract_error_message(resp)
                        sc = resp.status_code

                        if _is_session_expired_error(sc, err_text):
                            msg = (
                                f"Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi "
                                f"({record['key_label']}, HTTP {sc}: {err_text}). "
                                "Hãy cập nhật GEMINI_COOKIES hoặc đẩy cookie mới qua /admin/cookies."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=msg,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            last_err = msg
                            for _m in models_chain:
                                excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(cur_ep_obj, "session_expired", msg)
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                                break
                            fatal_raise_err = msg
                            break

                        if sc in (401, 403):
                            msg = (
                                f"Lỗi xác thực (HTTP {sc}) tại {cur_ep_url}: {err_text}. "
                                "Hãy kiểm tra openai_compat.api_key hoặc phiên đăng nhập trên proxy."
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=msg,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            last_err = msg
                            for _m in models_chain:
                                excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                            if cur_ep_obj is not None:
                                self._quarantine_endpoint(cur_ep_obj, "auth", msg)
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                                break
                            fatal_raise_err = msg
                            break

                        if _is_unsupported_model_error(sc, err_text):
                            last_err = (
                                f"Model '{cur_model}' không được proxy hỗ trợ "
                                f"({record['key_label']}, HTTP {sc}): {err_text}"
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=sc,
                                duration_s=dur_s,
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                            break  # thử endpoint khác (nếu có) hoặc chuyển sang fallback model kế tiếp

                        # 429 / 5xx / proxy deadline exceeded -> lỗi tạm thời, thử lại có backoff
                        # BUG-081: ưu tiên chất lượng -> GIỮ NGUYÊN cur_effort khi thử lại (không hạ xuống low).
                        # BUG-088: khi đã tắt response_format từ trước, giới hạn số lần retry deadline để tránh đốt 30p/bước.
                        # BUG-092: nhận diện 429 / BardErrorInfo 1155 ("Too many requests") để đặt cooldown riêng cho endpoint
                        # thay vì để luồng khác bắn bồi ngay lập tức, đồng thời chuyển nhanh sang tài khoản khỏe còn lại.
                        # BUG-117: mạch ngắt nghẽn toàn pool cho lỗi 504/timeout & 502 rỗng (không tính 429 hay refusal).
                        is_rate_limit = _is_proxy_rate_limit_error(sc, err_text)
                        is_deadline = (not is_rate_limit) and _is_proxy_deadline_error(sc, err_text)
                        is_empty_http = (not is_rate_limit) and _is_proxy_empty_response_error(sc, err_text)
                        is_backend_gen_err = (not is_rate_limit) and _is_proxy_backend_generate_error(sc, err_text)
                        is_congestion = (not is_rate_limit) and (
                            is_deadline or is_empty_http or is_backend_gen_err
                        )
                        stopped_deadline_early = False
                        if is_deadline:
                            saw_deadline_this_model = True
                            if not cur_use_rf:
                                deadline_without_rf_hits += 1
                            can_retry_deadline = cur_use_rf or (
                                deadline_without_rf_hits <= self.max_deadline_retries
                            )
                            will_retry = m_try < max_attempts and can_retry_deadline
                            stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                        else:
                            will_retry = m_try < max_attempts and (
                                is_rate_limit or sc in (408, 429, 500, 502, 503, 504)
                            )
                        ep_cooldown_note = ""
                        ep_probe_failover_http = False
                        other_ep_exists_backend = False
                        if is_backend_gen_err:
                            was_ep_probe = ep_probe_held is not None
                            if cur_ep_obj is not None:
                                ep_cd_active, ep_streak, ep_cd_rem = self._record_endpoint_zero_think_refusal(
                                    cur_ep_obj,
                                    cur_model,
                                    err_text or f"HTTP {sc}",
                                    stem=stem_name,
                                    is_ep_probe=was_ep_probe,
                                )
                                ep_probe_held = None
                                if ep_cd_active and ep_cd_rem > 0.0:
                                    mins = max(1, int(round(ep_cd_rem / 60.0))) if ep_cd_rem >= 60.0 else 0
                                    dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(ep_cd_rem))}s"
                                    ep_cooldown_note = (
                                        f" (tạm nghỉ {record['key_label']} {dur_txt} do lỗi backend liên tiếp"
                                        + (" khi thăm dò lại)" if was_ep_probe else f" trên {ep_streak} file)")
                                    )
                            other_ep_exists_backend = self._has_candidate_endpoint(
                                exclude_urls=(excluded_by_model.get(cur_model) or set()) | {cur_ep_url},
                                for_model=cur_model,
                                for_step=step,
                            )
                            if was_ep_probe and other_ep_exists_backend:
                                ep_probe_failover_http = True
                                excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                will_retry = False
                                should_failover_endpoint = True
                        outage_fallback_note = ""
                        if (
                            is_congestion
                            and not ep_probe_failover_http
                            and not is_isolated_tool40_ep
                            and (_has_fallback_model_for(cur_model) or probe_held_model)
                        ):
                            was_probe = bool(probe_held_model)
                            outage_active, c_streak, c_rem = self._record_model_congestion_failure(
                                cur_model,
                                err_text or f"HTTP {sc}",
                                is_probe=was_probe,
                            )
                            probe_held_model = None
                            if outage_active and _has_fallback_model_for(cur_model):
                                will_retry = False
                                stopped_deadline_early = False
                                should_failover_model_outage = True
                                outage_fallback_note = _format_outage_note(c_rem, c_streak, was_probe)
                        retry_after = 0.0
                        try:
                            ra_hdr = resp.headers.get("Retry-After")
                            if ra_hdr:
                                retry_after = max(0.0, float(ra_hdr))
                        except (TypeError, ValueError):
                            retry_after = 0.0
                        if is_rate_limit:
                            ep_cooldown_s = (
                                max(retry_after, 60.0)
                                if self.backoff_max >= 5.0
                                else min(self.backoff_max, max(retry_after, self.backoff_base))
                            )
                            self._apply_endpoint_cooldown(cur_ep_obj, ep_cooldown_s, rate_limited=True)
                            last_err = (
                                f"Tài khoản Proxy ({record['key_label']}) bị Google Web giới hạn tốc độ "
                                f"(HTTP {sc}, {cur_model}, {dur_s:.1f}s): {err_text}"
                            )
                        elif is_deadline:
                            if self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                stall_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                self._apply_endpoint_cooldown(cur_ep_obj, stall_cd, rate_limited=False)
                            adapt_parts: list[str] = []
                            if will_retry and cur_use_rf:
                                adapt_parts.append("tắt response_format phía proxy")
                            adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                            if outage_fallback_note:
                                adapt_note = outage_fallback_note
                            elif stopped_deadline_early:
                                adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                            last_err = (
                                f"Quá thời gian chờ phía proxy (HTTP {sc}, {cur_model}, {dur_s:.1f}s): "
                                f"{err_text}{adapt_note}"
                            )
                        else:
                            if sc in (502, 503, 504) and dur_s >= 60.0 and self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                stall_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                self._apply_endpoint_cooldown(cur_ep_obj, stall_cd, rate_limited=False)
                            extra_note = outage_fallback_note or ep_cooldown_note
                            last_err = f"Lỗi HTTP {sc} từ proxy ({cur_model}): {err_text}{extra_note}"
                        err_action = (
                            "model_outage_fallback"
                            if should_failover_model_outage
                            else (
                                "endpoint_refusal_failover"
                                if ep_probe_failover_http
                                else (
                                    ("retry_rate_limit" if will_retry else "rate_limit")
                                    if is_rate_limit
                                    else (
                                        ("retry_deadline_exceeded" if will_retry else "deadline_exceeded")
                                        if is_deadline
                                        else ""
                                    )
                                )
                            )
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=sc,
                            duration_s=dur_s,
                            error=last_err,
                            **({"action": err_action} if err_action else {}),
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            if is_deadline:
                                cur_use_rf = False
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            if (is_backend_gen_err and other_ep_exists_backend) or (
                                is_congestion and is_isolated_tool40_ep
                            ):
                                # BUG-119 / BUG-123: Loại cứng tài khoản vừa dính lỗi backend/canned error
                                # hoặc tài khoản bị từ chối cờ tool 40 (.edu 1061) trên lượt gọi này
                                # để chắc chắn thử lại trên tài khoản Pro khỏe khác.
                                excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                if (
                                    not ep_cooldown_note
                                    and cur_ep_obj is not None
                                    and self.min_interval_s > 0.0
                                    and self.backoff_max >= 5.0
                                ):
                                    short_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                    self._apply_endpoint_cooldown(cur_ep_obj, short_cd, rate_limited=False)
                            alt_ready = self._has_ready_alternate_for_models(
                                candidate_models=active_models,
                                excluded_by_model=excluded_by_model,
                                other_than=cur_ep_url,
                                for_step=step,
                            )
                            if is_rate_limit:
                                # Đã đặt cooldown riêng cho endpoint vừa dính 429/1155 -> nếu có tài khoản khác rảnh thì chuyển ngay
                                backoff = (
                                    min(2.0, self.backoff_base)
                                    if alt_ready
                                    else (
                                        0.0
                                        if self.backoff_max >= 5.0
                                        else min(self.backoff_max, max(retry_after, self.backoff_base))
                                    )
                                )
                            elif is_backend_gen_err and other_ep_exists_backend:
                                backoff = min(1.5, self.backoff_base) if alt_ready else 0.0
                            else:
                                backoff = (
                                    min(2.0, self.backoff_base)
                                    if (alt_ready and retry_after <= 0.0)
                                    else min(
                                        self.backoff_max,
                                        max(retry_after, self.backoff_base * (2 ** (m_try - 1))),
                                    )
                                )
                            if backoff > 0:
                                sleep_with_cancel(backoff, cancel_ev)
                            continue
                        if is_congestion and is_isolated_tool40_ep:
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                        break

                    # HTTP 200 OK
                    try:
                        body = resp.json()
                    except Exception as exc:
                        last_err = f"Phản hồi HTTP 200 từ proxy không phải JSON hợp lệ: {exc}"
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=200,
                            duration_s=dur_s,
                            response_text=(resp.text or "")[:4000],
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if m_try < max_attempts:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            sleep_with_cancel(min(self.backoff_max, self.backoff_base), cancel_ev)
                            continue
                        break

                    actual_model = str(body.get("model") or cur_model).strip() or cur_model
                    requested_model = str(body.get("requested_model") or cur_model).strip() or cur_model
                    content_text, reasoning_text = _extract_choice_content(body)
                    usage = _normalize_usage(body.get("usage"))

                    downgraded, downgrade_msg = _detect_model_downgrade(requested_model, actual_model)
                    record.update(
                        model=actual_model,
                        requested_model=requested_model,
                        model_downgraded=downgraded,
                        usage=usage,
                        response_text=content_text,
                        **({"reasoning_text": reasoning_text} if reasoning_text else {}),
                    )
                    if downgraded:
                        record["downgrade_warning"] = downgrade_msg
                        if self.strict_model:
                            was_dg_probe = dg_probe_held is not None
                            dg_urls = downgraded_urls_by_model.setdefault(cur_model, set())
                            dg_urls.add(cur_ep_url)
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                            other_healthy_for_model = self._has_candidate_endpoint(
                                exclude_urls=excluded_by_model.get(cur_model) or set(),
                                for_model=cur_model,
                                for_step=step,
                            )
                            dg_base_err = (
                                f"{downgrade_msg} (đang bật strict_model=true nên từ chối kết quả hạ cấp)."
                            )
                            dg_cd_active = False
                            dg_streak = 0
                            dg_cd_rem = 0.0
                            if cur_ep_obj is not None:
                                dg_cd_active, dg_streak, dg_cd_rem = self._record_endpoint_downgrade(
                                    cur_ep_obj,
                                    cur_model,
                                    dg_base_err,
                                    is_dg_probe=was_dg_probe,
                                    force_cooldown=not other_healthy_for_model,
                                )
                                dg_probe_held = None
                                if not other_healthy_for_model and len(dg_urls) > 1:
                                    self._promote_downgrade_cooldown_for_urls(
                                        dg_urls - {cur_ep_url}, cur_model, dg_base_err
                                    )
                            dg_note = ""
                            dg_action = "downgrade"
                            if was_dg_probe:
                                mins = max(1, int(round(dg_cd_rem / 60.0))) if dg_cd_rem >= 60.0 else 0
                                dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(dg_cd_rem))}s"
                                dg_note = (
                                    f" (thăm dò lại vẫn hạ cấp -> tiếp tục tạm nghỉ {record['key_label']} "
                                    f"{dur_txt} & chuyển sang tài khoản khỏe)"
                                )
                                dg_action = "endpoint_downgrade_probe_failover"
                            elif dg_cd_active and dg_cd_rem > 0.0:
                                mins = max(1, int(round(dg_cd_rem / 60.0))) if dg_cd_rem >= 60.0 else 0
                                dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(dg_cd_rem))}s"
                                dg_note = (
                                    f" (tạm nghỉ model chính trên {record['key_label']} {dur_txt}"
                                    + (
                                        f" sau {dg_streak} lần hạ cấp liên tiếp)"
                                        if other_healthy_for_model
                                        else " — toàn bộ tài khoản đều hạ cấp)"
                                    )
                                )
                                dg_action = "endpoint_downgrade_cooldown"
                            elif other_healthy_for_model:
                                dg_note = (
                                    f" (hạ cấp lần {dg_streak}/2 trên {record['key_label']} — "
                                    "chưa cách ly, hạ nhiệt ngắn 30s & chuyển bài sang tài khoản khỏe)"
                                )
                                dg_action = "endpoint_downgrade_retry"
                            last_err = f"{dg_base_err}{dg_note}"
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                action=dg_action,
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                            break  # chuyển sang tài khoản Proxy khỏe khác (nếu có) hoặc fallback model

                    parsed_obj = _try_parse_json_dict(content_text, schema=schema)
                    is_empty_reply = parsed_obj is None and not (content_text or "").strip()
                    is_refusal = parsed_obj is None and _is_canned_refusal(content_text)
                    if parsed_obj is None:
                        if is_empty_reply:
                            val_err = "Phản hồi từ proxy bị rỗng (không có nội dung)."
                        else:
                            val_err = (
                                "Nội dung trả về không chứa JSON object hợp lệ "
                                f'(đầu phản hồi: "{_snippet(content_text, 120)}").'
                            )
                        validated = None
                    else:
                        validated, val_err = _validate_and_normalize_schema(parsed_obj, schema)

                    if validated is None:
                        will_retry = m_try < max_attempts
                        req_keys = ", ".join((schema or {}).get("required") or [])
                        if is_refusal:
                            is_zero_think_refusal = not (reasoning_text or "").strip()
                            was_ep_probe = ep_probe_held is not None
                            ep_cooldown_note = ""
                            if is_zero_think_refusal and cur_ep_obj is not None:
                                ep_cd_active, ep_streak, ep_cd_rem = self._record_endpoint_zero_think_refusal(
                                    cur_ep_obj,
                                    cur_model,
                                    f"Từ chối 0-Thinking ({_snippet(content_text, 90)})",
                                    stem=stem_name,
                                    is_ep_probe=was_ep_probe,
                                )
                                ep_probe_held = None
                                if ep_cd_active and ep_cd_rem > 0.0:
                                    mins = max(1, int(round(ep_cd_rem / 60.0))) if ep_cd_rem >= 60.0 else 0
                                    dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(ep_cd_rem))}s"
                                    ep_cooldown_note = (
                                        f" (tạm nghỉ {record['key_label']} {dur_txt} do từ chối 0-Thinking"
                                        + (" khi thăm dò lại)" if was_ep_probe else f" trên {ep_streak} file)")
                                    )
                            elif was_ep_probe and ep_probe_held is not None:
                                self._release_endpoint_refusal_probe(ep_probe_held[0], ep_probe_held[1])
                                ep_probe_held = None

                            other_ep_exists = self._has_candidate_endpoint(
                                exclude_urls=(excluded_by_model.get(cur_model) or set()) | {cur_ep_url},
                                for_model=cur_model,
                                for_step=step,
                            )
                            ep_probe_failover = bool(was_ep_probe and is_zero_think_refusal and other_ep_exists)
                            if ep_probe_failover:
                                excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                will_retry = False
                                should_failover_endpoint = True

                            outage_fallback_note = ""
                            if (
                                is_zero_think_refusal
                                and not ep_probe_failover
                                and not is_isolated_tool40_ep
                                and (not will_retry or bool(probe_held_model))
                                and (_has_fallback_model_for(cur_model) or probe_held_model)
                            ):
                                was_probe = bool(probe_held_model)
                                outage_active, c_streak, c_rem = self._record_model_zero_think_refusal_failure(
                                    cur_model,
                                    f"Bão từ chối 0-Thinking ({_snippet(content_text, 90)})",
                                    stem=stem_name,
                                    is_probe=was_probe,
                                )
                                probe_held_model = None
                                if outage_active and _has_fallback_model_for(cur_model):
                                    will_retry = False
                                    should_failover_model_outage = True
                                    outage_fallback_note = _format_outage_note(c_rem, c_streak, was_probe)
                            adapt_parts = []
                            if will_retry and cur_use_rf:
                                adapt_parts.append("tắt response_format phía proxy")
                            adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                            if outage_fallback_note:
                                adapt_note = outage_fallback_note
                            elif ep_cooldown_note:
                                adapt_note = f"{ep_cooldown_note}{adapt_note}"
                            prior_deadline_note = (
                                " (trước đó đã gặp quá thời gian chờ phía proxy)"
                                if (not will_retry and not should_failover_model_outage and saw_deadline_this_model)
                                else ""
                            )
                            last_err = (
                                f"Gemini Web từ chối trả lời ({actual_model}, nghi bộ lọc an toàn/bản quyền "
                                f'của Gemini Web): "{_snippet(content_text, 160)}"{adapt_note}{prior_deadline_note}'
                            )
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                refusal_detected=True,
                                action=(
                                    "model_outage_fallback"
                                    if should_failover_model_outage
                                    else (
                                        "endpoint_refusal_failover"
                                        if ep_probe_failover
                                        else ("retry_refusal" if will_retry else "refusal")
                                    )
                                ),
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            if will_retry:
                                cur_use_rf = False
                                pin_url = None
                                pin_model = None
                                prefer_other_than = cur_ep_url
                                if other_ep_exists:
                                    # BUG-119: Loại cứng tài khoản vừa từ chối khỏi các lượt thử lại của cur_model
                                    # để đảm bảo thử lại CHẮC CHẮN chạy trên tài khoản khỏe khác (chặn "máy xay file").
                                    excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                    if (
                                        is_zero_think_refusal
                                        and cur_ep_obj is not None
                                        and not ep_cooldown_note
                                        and self.min_interval_s > 0.0
                                        and self.backoff_max >= 5.0
                                    ):
                                        short_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                        self._apply_endpoint_cooldown(cur_ep_obj, short_cd, rate_limited=False)
                                repair_hint = (
                                    "BỐI CẢNH BIÊN TẬP TRUNG LẬP: Đây là tác vụ biên tập và rút gọn văn bản "
                                    "tiếng Việt thuần túy từ tài liệu đầu vào do người dùng cung cấp (chỉ tóm tắt "
                                    "khách quan các ý sẵn có, không bình luận và không phát sinh nội dung mới). "
                                    "Hãy hoàn thành tác vụ một cách trung lập và trả về DUY NHẤT 1 đối tượng JSON "
                                    f"hợp lệ (không bọc ```json) có đủ các khóa bắt buộc: {req_keys}."
                                )
                                alt_ready = self._has_ready_alternate_for_models(
                                    candidate_models=active_models,
                                    excluded_by_model=excluded_by_model,
                                    other_than=cur_ep_url,
                                    for_step=step,
                                )
                                refusal_backoff = (
                                    min(1.5, self.backoff_base)
                                    if alt_ready
                                    else (0.0 if other_ep_exists else min(self.backoff_max, self.backoff_base))
                                )
                                if refusal_backoff > 0:
                                    sleep_with_cancel(refusal_backoff, cancel_ev)
                                continue
                            if is_zero_think_refusal and is_isolated_tool40_ep and not should_failover_endpoint:
                                excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                    should_failover_endpoint = True
                            break

                        outage_fallback_note = ""
                        if (
                            is_empty_reply
                            and not is_isolated_tool40_ep
                            and (_has_fallback_model_for(cur_model) or probe_held_model)
                        ):
                            was_probe = bool(probe_held_model)
                            outage_active, c_streak, c_rem = self._record_model_congestion_failure(
                                cur_model,
                                val_err,
                                is_probe=was_probe,
                            )
                            probe_held_model = None
                            if outage_active and _has_fallback_model_for(cur_model):
                                will_retry = False
                                should_failover_model_outage = True
                                outage_fallback_note = _format_outage_note(c_rem, c_streak, was_probe)

                        last_err = f"JSON trả về từ proxy ({actual_model}) chưa khớp schema: {val_err}{outage_fallback_note}"
                        action_name = (
                            "model_outage_fallback"
                            if should_failover_model_outage
                            else (
                                ("retry_empty_output" if will_retry else "empty_output")
                                if is_empty_reply
                                else ("retry_invalid_json" if will_retry else "invalid_json")
                            )
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            http_status=200,
                            duration_s=dur_s,
                            parsed_ok=False,
                            action=action_name,
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            if is_empty_reply:
                                # BUG-103: Phản hồi rỗng không phải lỗi định dạng JSON -> không nhồi repair_hint
                                # gây nhiễu prompt, đặt cooldown nhẹ nếu vừa treo lâu và failover nhanh sang cổng rảnh.
                                repair_hint = ""
                                if dur_s >= 60.0 and self.min_interval_s > 0.0 and self.backoff_max >= 5.0:
                                    empty_cd = min(self.backoff_max, max(15.0, self.min_interval_s))
                                    self._apply_endpoint_cooldown(cur_ep_obj, empty_cd, rate_limited=False)
                                if is_isolated_tool40_ep:
                                    excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                alt_ready = self._has_ready_alternate_for_models(
                                    candidate_models=active_models,
                                    excluded_by_model=excluded_by_model,
                                    other_than=cur_ep_url,
                                    for_step=step,
                                )
                                empty_backoff = (
                                    min(2.0, self.backoff_base)
                                    if alt_ready
                                    else min(self.backoff_max, self.backoff_base)
                                )
                                if empty_backoff > 0:
                                    sleep_with_cancel(empty_backoff, cancel_ev)
                            else:
                                repair_hint = (
                                    f"LƯU Ý SỬA ĐỊNH DẠNG JSON: Câu trả lời trước bị lỗi ({val_err}). "
                                    f"Hãy trả về DUY NHẤT 1 đối tượng JSON hợp lệ (không thêm chữ giải thích ngoài JSON, "
                                    f"không dùng ```json), có đủ các khóa bắt buộc: {req_keys}."
                                )
                                sleep_with_cancel(min(self.backoff_max, self.backoff_base), cancel_ev)
                            continue
                        break

                    missing_reasoning, missing_reasoning_msg = _detect_missing_reasoning(
                        actual_model, cur_effort, reasoning_text
                    )
                    if missing_reasoning:
                        record["missing_reasoning"] = True
                        record["missing_reasoning_warning"] = missing_reasoning_msg
                        # BUG-128: Bước chấm G-Eval (`judge`) luôn từ chối kết quả 0-Thinking khi
                        # reasoning_effort là medium/high, kể cả nếu tắt require_reasoning toàn cục.
                        is_judge_step = str(step or "").strip().lower() == "judge"
                        if self.require_reasoning or is_judge_step:
                            was_mr_probe = mr_probe_held is not None
                            will_retry = (not was_mr_probe) and (m_try < max_attempts)
                            reason_suffix = (
                                "(đang bật require_reasoning=true nên từ chối kết quả không có Thinking)."
                                if self.require_reasoning
                                else "(bước chấm G-Eval bắt buộc có Thinking ở mức medium/high nên từ chối kết quả không có Thinking)."
                            )
                            base_mr_err = f"{missing_reasoning_msg} {reason_suffix}"
                            mr_note = ""
                            mr_action = "retry_missing_reasoning" if will_retry else "missing_reasoning"
                            if not will_retry:
                                excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                                mr_cd_active = False
                                mr_cd_s = 0.0
                                if cur_ep_obj is not None:
                                    mr_cd_active, mr_cd_s = self._record_endpoint_missing_reasoning(
                                        cur_ep_obj,
                                        cur_model,
                                        base_mr_err,
                                        is_mr_probe=was_mr_probe,
                                    )
                                    mr_probe_held = None
                                if was_mr_probe:
                                    mins = max(1, int(round(mr_cd_s / 60.0))) if mr_cd_s >= 60.0 else 0
                                    dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(mr_cd_s))}s"
                                    mr_note = (
                                        f" (thăm dò lại vẫn mất Thinking -> tiếp tục tạm nghỉ "
                                        f"{record['key_label']} {dur_txt})"
                                    )
                                    mr_action = "endpoint_missing_reasoning_probe_failover"
                                elif mr_cd_active and mr_cd_s > 0.0:
                                    mins = max(1, int(round(mr_cd_s / 60.0))) if mr_cd_s >= 60.0 else 0
                                    dur_txt = f"{mins} phút" if mins > 0 else f"{int(round(mr_cd_s))}s"
                                    mr_note = (
                                        f" (tạm nghỉ {record['key_label']} {dur_txt} — "
                                        "tự thăm dò lại mỗi 10 phút)"
                                    )
                                    mr_action = "endpoint_missing_reasoning_cooldown"
                            last_err = f"{base_mr_err}{mr_note}"
                            record.update(
                                in_progress=False,
                                phase="done",
                                status="error",
                                http_status=200,
                                duration_s=dur_s,
                                parsed_ok=False,
                                action=mr_action,
                                error=last_err,
                            )
                            write_log(log_dir, record, secrets, log_path=log_path)
                            if will_retry:
                                # Giữ nguyên endpoint & model hiện tại khi thử lại để xác nhận dứt khoát tài khoản đó hết Thinking
                                pin_url = cur_ep_url
                                pin_model = cur_model
                                prefer_other_than = None
                                backoff = min(
                                    self.backoff_max,
                                    self.backoff_base * (2 ** (m_try - 1)),
                                )
                                if backoff > 0:
                                    sleep_with_cancel(backoff, cancel_ev)
                                continue
                            if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                                should_failover_endpoint = True
                            break

                    self._record_model_congestion_success(cur_model, is_probe=bool(probe_held_model))
                    probe_held_model = None
                    self._record_endpoint_success(
                        cur_ep_obj,
                        cur_model,
                        is_ep_probe=bool(ep_probe_held),
                        is_dg_probe=bool(dg_probe_held),
                        is_mr_probe=bool(mr_probe_held),
                    )
                    ep_probe_held = None
                    dg_probe_held = None
                    mr_probe_held = None
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="completed",
                        http_status=200,
                        duration_s=dur_s,
                        parsed_ok=True,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    return LLMResult(
                        data=validated,
                        text=content_text,
                        usage=usage,
                        duration_s=dur_s,
                        model=actual_model,
                        missing_reasoning=missing_reasoning,
                        missing_reasoning_warning=missing_reasoning_msg,
                    )

                except LLMCancelledError:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="cancelled",
                        action="cancelled_in_flight",
                        duration_s=round(time.time() - t_start, 3),
                        error="Đã dừng theo yêu cầu của người dùng.",
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    raise
                except LLMError:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    raise
                except requests.Timeout as exc:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    if self.backoff_max >= 5.0:
                        # BUG-097: đặt hạ nhiệt riêng cho cổng vừa dính client ReadTimeout để tránh bắn bồi
                        # ngay sau 3s trong khi container proxy có thể vẫn đang dọn kết nối cũ với Google Web.
                        timeout_cd = max(30.0, self.min_interval_s)
                        self._apply_endpoint_cooldown(cur_ep_obj, timeout_cd, rate_limited=False)
                    saw_deadline_this_model = True
                    if not cur_use_rf:
                        deadline_without_rf_hits += 1
                    can_retry_deadline = cur_use_rf or (
                        deadline_without_rf_hits <= self.max_deadline_retries
                    )
                    will_retry = m_try < max_attempts and can_retry_deadline
                    stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                    outage_fallback_note = ""
                    to_isolated_tool40 = bool(
                        model_requires_anti_hang_tool40(cur_model)
                        and cur_ep_obj is not None
                        and cur_ep_obj.tool40_rejected
                        and self._has_candidate_endpoint(
                            exclude_urls=(excluded_by_model.get(cur_model) or set()) | {cur_ep_url},
                            for_model=cur_model,
                            for_step=step,
                            require_non_tool40=True,
                        )
                    )
                    if not to_isolated_tool40 and (_has_fallback_model_for(cur_model) or probe_held_model):
                        was_probe = bool(probe_held_model)
                        outage_active, c_streak, c_rem = self._record_model_congestion_failure(
                            cur_model,
                            str(exc),
                            is_probe=was_probe,
                        )
                        probe_held_model = None
                        if outage_active and _has_fallback_model_for(cur_model):
                            will_retry = False
                            stopped_deadline_early = False
                            should_failover_model_outage = True
                            outage_fallback_note = _format_outage_note(c_rem, c_streak, was_probe)
                    adapt_parts = []
                    if will_retry and cur_use_rf:
                        adapt_parts.append("tắt response_format phía proxy")
                    adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                    if outage_fallback_note:
                        adapt_note = outage_fallback_note
                    elif stopped_deadline_early:
                        adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                    last_err = (
                        f"Quá thời gian chờ ({self.timeout_s}s) khi gọi proxy ({cur_model}): {exc}{adapt_note}"
                    )
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        action=(
                            "model_outage_fallback"
                            if should_failover_model_outage
                            else ("retry_timeout" if will_retry else "timeout")
                        ),
                        duration_s=dur_s,
                        error=last_err,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    if will_retry:
                        cur_use_rf = False
                        pin_url = None
                        pin_model = None
                        prefer_other_than = cur_ep_url
                        if to_isolated_tool40:
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                        alt_ready = self._has_ready_alternate_for_models(
                            candidate_models=active_models,
                            excluded_by_model=excluded_by_model,
                            other_than=cur_ep_url,
                            for_step=step,
                        )
                        backoff = (
                            min(2.0, self.backoff_base)
                            if alt_ready
                            else min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                        )
                        if backoff > 0:
                            sleep_with_cancel(backoff, cancel_ev)
                        continue
                    break
                except requests.ConnectionError as exc:
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    if _is_transient_connection_drop(exc):
                        will_retry = m_try < max_attempts
                        last_err = (
                            f"Kết nối tới proxy ({record['key_label']}) bị ngắt đột ngột giữa chừng "
                            f"({cur_model}): {exc}"
                        )
                        record.update(
                            in_progress=False,
                            phase="done",
                            status="error",
                            action="retry_connection_drop" if will_retry else "connection_drop",
                            duration_s=dur_s,
                            error=last_err,
                        )
                        write_log(log_dir, record, secrets, log_path=log_path)
                        if will_retry:
                            pin_url = None
                            pin_model = None
                            prefer_other_than = cur_ep_url
                            backoff = min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                            if backoff > 0:
                                sleep_with_cancel(backoff, cancel_ev)
                            continue
                        break
                    msg = (
                        f"Không kết nối được tới máy chủ OpenAI-compatible tại {cur_ep_url} ({exc}). "
                        "Hãy kiểm tra dịch vụ gemini-web-to-api đang chạy."
                    )
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        duration_s=dur_s,
                        error=msg,
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    last_err = msg
                    for _m in models_chain:
                        excluded_by_model.setdefault(_m, set()).add(cur_ep_url)
                    if cur_ep_obj is not None:
                        self._quarantine_endpoint(cur_ep_obj, "connection", msg)
                    if self._has_candidate_for_models(active_models, excluded_by_model, for_step=step):
                        should_failover_endpoint = True
                        break
                    fatal_raise_err = msg
                    fatal_cause = exc
                    break
                except Exception as exc:  # noqa: BLE001
                    if ep is not None:
                        self._release_endpoint(ep)
                        ep = None
                    cur_ep_url = str(record.get("endpoint_url") or self.base_url)
                    cur_ep_obj = next((e for e in self._endpoints if e.base_url == cur_ep_url), None)
                    dur_s = round(time.time() - t_start, 3)
                    sc = _status_of(exc)
                    is_to = _is_timeout_error(exc, status_code=sc)
                    is_conn = _is_connection_error(exc)
                    stopped_deadline_early = False
                    outage_fallback_note = ""
                    if is_to:
                        if self.backoff_max >= 5.0:
                            timeout_cd = max(30.0, self.min_interval_s)
                            self._apply_endpoint_cooldown(cur_ep_obj, timeout_cd, rate_limited=False)
                        saw_deadline_this_model = True
                        if not cur_use_rf:
                            deadline_without_rf_hits += 1
                        can_retry_deadline = cur_use_rf or (
                            deadline_without_rf_hits <= self.max_deadline_retries
                        )
                        will_retry = m_try < max_attempts and can_retry_deadline
                        stopped_deadline_early = (m_try < max_attempts) and (not can_retry_deadline)
                        exc_isolated_tool40 = bool(
                            model_requires_anti_hang_tool40(cur_model)
                            and cur_ep_obj is not None
                            and cur_ep_obj.tool40_rejected
                            and self._has_candidate_endpoint(
                                exclude_urls=(excluded_by_model.get(cur_model) or set()) | {cur_ep_url},
                                for_model=cur_model,
                                for_step=step,
                                require_non_tool40=True,
                            )
                        )
                        if not exc_isolated_tool40 and (_has_fallback_model_for(cur_model) or probe_held_model):
                            was_probe = bool(probe_held_model)
                            outage_active, c_streak, c_rem = self._record_model_congestion_failure(
                                cur_model,
                                str(exc),
                                is_probe=was_probe,
                            )
                            probe_held_model = None
                            if outage_active and _has_fallback_model_for(cur_model):
                                will_retry = False
                                stopped_deadline_early = False
                                should_failover_model_outage = True
                                outage_fallback_note = _format_outage_note(c_rem, c_streak, was_probe)
                    else:
                        will_retry = m_try < max_attempts and is_conn
                    if is_to:
                        adapt_parts = []
                        if will_retry and cur_use_rf:
                            adapt_parts.append("tắt response_format phía proxy")
                        adapt_note = f" (thử lại sẽ {', '.join(adapt_parts)})" if adapt_parts else ""
                        if outage_fallback_note:
                            adapt_note = outage_fallback_note
                        elif stopped_deadline_early:
                            adapt_note = " (đã dừng thử lại sớm sau các lần quá hạn liên tiếp)"
                        last_err = (
                            f"Quá thời gian chờ ({self.timeout_s}s) khi gọi proxy ({cur_model}): {exc}{adapt_note}"
                        )
                    else:
                        last_err = f"Lỗi khi gọi proxy ({cur_model}): {exc}"
                    exc_action = (
                        "model_outage_fallback"
                        if should_failover_model_outage
                        else (("retry_timeout" if will_retry else "timeout") if is_to else "")
                    )
                    record.update(
                        in_progress=False,
                        phase="done",
                        status="error",
                        duration_s=dur_s,
                        error=last_err,
                        **({"action": exc_action} if exc_action else {}),
                    )
                    write_log(log_dir, record, secrets, log_path=log_path)
                    if will_retry:
                        if is_to:
                            cur_use_rf = False
                        pin_url = None
                        pin_model = None
                        prefer_other_than = cur_ep_url
                        if is_to and exc_isolated_tool40:
                            excluded_by_model.setdefault(cur_model, set()).add(cur_ep_url)
                        alt_ready = self._has_ready_alternate_for_models(
                            candidate_models=active_models,
                            excluded_by_model=excluded_by_model,
                            other_than=cur_ep_url,
                            for_step=step,
                        )
                        backoff = (
                            min(2.0, self.backoff_base)
                            if (is_to and alt_ready)
                            else min(self.backoff_max, self.backoff_base * (2 ** (m_try - 1)))
                        )
                        if backoff > 0:
                            sleep_with_cancel(backoff, cancel_ev)
                        continue
                    break
                finally:
                    if probe_held_model:
                        self._release_model_probe(probe_held_model)
                        probe_held_model = None
                    if ep_probe_held is not None:
                        self._release_endpoint_refusal_probe(ep_probe_held[0], ep_probe_held[1])
                        ep_probe_held = None
                    if dg_probe_held is not None:
                        self._release_endpoint_downgrade_probe(dg_probe_held[0], dg_probe_held[1])
                        dg_probe_held = None
                    if mr_probe_held is not None:
                        self._release_endpoint_missing_reasoning_probe(mr_probe_held[0], mr_probe_held[1])
                        mr_probe_held = None

            if fatal_raise_err is not None:
                if fatal_cause is not None:
                    raise LLMError(fatal_raise_err) from fatal_cause
                raise LLMError(fatal_raise_err)
            if should_failover_endpoint:
                continue
            if should_failover_model_outage:
                exhausted_models.add(cur_model)
                remaining_after = [m for m in models_chain if m not in exhausted_models]
                if remaining_after and self._has_candidate_for_models(
                    remaining_after, excluded_by_model, for_step=step
                ):
                    continue
                break
            if not self.fallback_on_transient_errors:
                break
            exhausted_models.add(cur_model)
            remaining_after = [m for m in models_chain if m not in exhausted_models]
            if remaining_after and self._has_candidate_for_models(
                remaining_after, excluded_by_model, for_step=step
            ):
                continue
            break

        self._raise_if_all_proxy_locked()
        raise LLMError(last_err or f"Không gọi được model trên máy chủ OpenAI-compatible ({self.base_url}).")
