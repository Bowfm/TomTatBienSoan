"""LogService — đọc, phân tích thời gian thực và phát hiện log AI bị treo của từng file."""
from __future__ import annotations

from pathlib import Path
import time

from ..config import Config
from ..llm.openai_compat import _is_canned_refusal
from ..llm.quota import DEFAULT_TIMEOUT_S, get_model_timeout_s
from ..llm.quota_logs import (
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
)
from ..state import FileWorkspace, read_json, write_json_atomic


def _infer_rate_limit_kind(act_str: str, err_low: str) -> str:
    if act_str == "mark_exhausted_rpd" and _is_regional_rpm_429(err_low) and _is_zero_quota_limit_token(err_low):
        return "zero_quota_regional"
    if act_str == "cooldown_regional_rpm" or _is_regional_rpm_429(err_low):
        return "regional_rpm"
    if act_str == "backoff_payload_qps" or _is_payload_qps_429(err_low):
        return "payload_qps"
    if act_str in ("cooldown_bg_overload", "next_key_bg_overload") or _is_transient_processing_429(err_low):
        return "bg_processing_429"
    if act_str == "mark_exhausted_rpd" or (
        "429" in err_low
        and any(t in err_low for t in ("per day", "requests per day", "requestsperday", "daily", "rpd"))
    ):
        return "daily_rpd"
    if (
        act_str in ("cooldown_rpm", "cooldown_429_strike", "cooldown_project_quota")
        or "429" in err_low
        or "resource_exhausted" in err_low
    ):
        return "rpm"
    return ""


def _resolve_model_timeout_s(d: dict, cfg: Config) -> float:
    model_name = str(d.get("model") or "")
    logged_timeout = d.get("timeout_s")
    try:
        if (
            isinstance(logged_timeout, (int, float))
            and not isinstance(logged_timeout, bool)
            and float(logged_timeout) > 0
        ):
            return float(logged_timeout)
        cfg_timeout = get_model_timeout_s(model_name, cfg) if model_name else None
        if cfg_timeout is not None:
            return cfg_timeout
        return DEFAULT_TIMEOUT_S.get(model_name, 180.0) if model_name else 180.0
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S.get(model_name, 180.0) if model_name else 180.0


def read_file_logs(
    cfg: Config,
    ws: FileWorkspace,
    stem: str,
    limit: int = 60,
    *,
    is_running: bool = False,
    server_started_epoch: float | None = None,
) -> dict:
    """Đọc danh sách log các lần gọi LLM của một file (hỗ trợ theo dõi thời gian thực và tự nhận diện log treo)."""
    st = ws.load_state()
    items: list[dict] = []
    now_ts = time.time()

    if ws.logs_dir.exists():
        all_files = [
            lp for lp in sorted(ws.logs_dir.glob("*.json"))
            if not lp.name.startswith(".") and not lp.name.endswith(".tmp")
        ]
        raw_entries: list[tuple[Path, dict]] = []
        for lp in all_files[-limit:]:
            d = read_json(lp)
            if d:
                raw_entries.append((lp, d))

        inferred_try = 0
        prev_step_attempt: tuple[str, int] | None = None
        prev_had_error = False

        for lp, d in raw_entries:
            try:
                step_name = str(d.get("step", ""))
                attempt_num = int(d.get("attempt", 1) or 1)
                cur_key = (step_name, attempt_num)
                if cur_key == prev_step_attempt and prev_had_error:
                    inferred_try += 1
                else:
                    inferred_try = 1
                prev_step_attempt = cur_key
                prev_had_error = bool(d.get("error"))

                saved_net_try = d.get("net_try")
                try:
                    parsed_net_try = int(saved_net_try) if saved_net_try is not None else 0
                except (TypeError, ValueError):
                    parsed_net_try = 0
                net_try = parsed_net_try if parsed_net_try >= 1 else inferred_try

                in_prog = bool(d.get("in_progress", False))
                started_epoch = float(d.get("started_epoch") or 0.0)
                dur = d.get("duration_s", 0)
                if in_prog:
                    elapsed = round(max(0.0, now_ts - started_epoch), 1) if started_epoch > 0 else 0.0
                    if started_epoch > 0:
                        dur = elapsed
                    started_before_server = (
                        server_started_epoch is not None
                        and (started_epoch <= 0 or started_epoch < server_started_epoch)
                    )
                    not_running_in_server = (
                        server_started_epoch is not None
                        and not is_running
                    )
                    actively_in_current_server = (
                        is_running
                        and not started_before_server
                        and started_epoch > 0
                    )
                    if not actively_in_current_server:
                        model_timeout = _resolve_model_timeout_s(d, cfg)
                        wait_s_val = float(d.get("wait_s") or 0.0)
                        stale_after_s = max(180.0, model_timeout + wait_s_val + 30.0, wait_s_val + 60.0)
                        if (
                            started_before_server
                            or not_running_in_server
                            or started_epoch <= 0
                            or elapsed > stale_after_s
                        ):
                            in_prog = False
                            if not d.get("error"):
                                d["error"] = "Quá thời gian chờ hoặc tiến trình cũ đã kết thúc"
                            if server_started_epoch is not None:
                                d["in_progress"] = False
                                d["phase"] = "done"
                                if str(d.get("status") or "") in ("", "running", "waiting", "in_progress", "queued"):
                                    d["status"] = "error"
                                d["duration_s"] = dur
                                try:
                                    write_json_atomic(lp, d)
                                except Exception:  # noqa: BLE001
                                    pass

                act_str = str(d.get("action") or "")
                err_str = str(d.get("error") or "")
                err_low = err_str.lower()
                resp_str = str(d.get("response_text") or "")
                refusal_detected = bool(d.get("refusal_detected", False))
                if (
                    not refusal_detected
                    and not in_prog
                    and str(d.get("provider") or "").strip().lower() == "openai_compat"
                    and act_str in ("invalid_json", "retry_invalid_json", "")
                    and resp_str.strip()
                    and _is_canned_refusal(resp_str)
                ):
                    refusal_detected = True
                    if act_str == "retry_invalid_json":
                        act_str = "retry_refusal"
                    elif act_str in ("invalid_json", ""):
                        act_str = "refusal"

                rate_limit_kind = str(d.get("rate_limit_kind") or "") or _infer_rate_limit_kind(act_str, err_low)
                effort_str = str(d.get("reasoning_effort") or "").strip().lower()
                gen_cfg = d.get("generation_config") if isinstance(d.get("generation_config"), dict) else {}
                thinking_lvl = str(d.get("thinking_level") or gen_cfg.get("thinking_level") or "").strip().lower()
                reasoning_level = effort_str or thinking_lvl
                reasoning_str = str(d.get("reasoning_text") or "")
                missing_reasoning = bool(d.get("missing_reasoning", False))
                missing_reasoning_warning = str(d.get("missing_reasoning_warning") or "")
                if (
                    not missing_reasoning
                    and str(d.get("provider") or "").strip().lower() == "openai_compat"
                    and str(d.get("status") or "").strip().lower() == "completed"
                    and not in_prog
                    and effort_str in ("medium", "high")
                    and not reasoning_str.strip()
                ):
                    missing_reasoning = True
                    if not missing_reasoning_warning:
                        m_lbl = str(d.get("model") or "model")
                        missing_reasoning_warning = (
                            f"Proxy trả về 0 ký tự suy luận (reasoning_text trống) cho '{m_lbl}' "
                            f"dù đang yêu cầu reasoning_effort='{effort_str}' — nhiều khả năng "
                            "Google Web đã bỏ qua pha Thinking hoặc hạ ngầm sang chế độ Fast."
                        )

                items.append({
                    "filename": lp.name,
                    "started_at": d.get("started_at", ""),
                    "started_epoch": started_epoch,
                    "step": step_name,
                    "attempt": attempt_num,
                    "net_try": net_try,
                    "model": d.get("model", ""),
                    "requested_model": d.get("requested_model", ""),
                    "model_downgraded": bool(d.get("model_downgraded", False)),
                    "downgrade_warning": d.get("downgrade_warning", ""),
                    "reasoning_effort": effort_str,
                    "thinking_level": thinking_lvl,
                    "reasoning_level": reasoning_level,
                    "missing_reasoning": missing_reasoning,
                    "missing_reasoning_warning": missing_reasoning_warning,
                    "model_override": str(d.get("model_override") or ""),
                    "key_label": d.get("key_label", ""),
                    "in_progress": in_prog,
                    "status": d.get("status", ""),
                    "action": act_str,
                    "refusal_detected": refusal_detected,
                    "rate_limit_kind": rate_limit_kind,
                    "strikes_429": d.get("strikes_429"),
                    "phase": d.get("phase", ""),
                    "background": bool(d.get("background", False)),
                    "stream": bool(d.get("stream", False)),
                    "stream_phase": str(d.get("stream_phase") or ""),
                    "stream_text_chars": int(d.get("stream_text_chars") or 0),
                    "stream_thought_chars": int(d.get("stream_thought_chars") or 0),
                    "stream_reconnects": int(d.get("stream_reconnects") or 0),
                    "wait_s": d.get("wait_s", 0),
                    "wait_reason": d.get("wait_reason", ""),
                    "duration_s": dur,
                    "usage": d.get("usage") or {},
                    "error": err_str,
                    "reasoning_text": reasoning_str,
                    "response_text": d.get("response_text", ""),
                    "prompt": d.get("prompt", ""),
                })
            except Exception:  # noqa: BLE001
                pass
        items.reverse()  # Mới nhất lên đầu

    has_live_log = any(bool(it.get("in_progress")) for it in items)
    raw_cur_step = st.get("current_step") or ""
    if server_started_epoch is not None and not is_running and raw_cur_step:
        st["current_step"] = None
        raw_cur_step = ""
        try:
            write_json_atomic(ws.state_path, st)
        except Exception:  # noqa: BLE001
            pass
    eff_cur_step = raw_cur_step if (is_running or (server_started_epoch is None and has_live_log)) else ""
    return {
        "stem": stem,
        "file": st.get("file") or f"{stem}.docx",
        "status": st.get("status", ""),
        "status_vi": st.get("status_vi", ""),
        "current_step": eff_cur_step,
        "logs": items,
        "log_dir": str(ws.logs_dir),
    }
