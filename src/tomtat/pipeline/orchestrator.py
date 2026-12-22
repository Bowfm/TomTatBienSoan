"""Điều phối toàn luồng xử lý file (`Pipeline` & `process_file`), hỗ trợ chạy song song, hủy và chạy lại từng bước."""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import threading
import time

from .. import STYLES
from ..checks import resolve_suspicious_status, retry_feedback, run_checks, sync_suspicious_state
from ..docx_io import DocxError
from ..eval_opt import build_rerun_refinement_hints, format_rerun_hints
from ..llm import (
    BaseClient,
    LLMAllModelsOutageError,
    LLMAllProxyLockedError,
    LLMCancelledError,
    LLMError,
    bind_cancel_event,
    bind_model_override,
    check_not_cancelled,
    get_active_cancel_event,
    is_defer_judge_context,
    normalize_model_override,
)
from ..prompts import PromptRenderer
from ..state import (
    DONE_STATUSES,
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_ERROR,
    STATUS_EXPORTED,
    STATUS_MANUAL,
    STATUS_PENDING,
    FileWorkspace,
)
from ..textutil import configure as configure_textutil, nfc
from ..units import compute_budget, inspect_docx
from .stale import (
    LABEL_REVIEW_FLAG,
    STEPS_ORDER,
    _add_flag,
    _clear_stale,
    _format_ai_version_note,
    _mark_stale_after,
    _remove_flag,
    is_stale_abstract_only,
    needs_abstract_rerun,
    sync_manual_label_metadata,
)
from .steps import (
    JUDGE_REWRITE_REJECTED_PREFIX,
    JUDGE_REWRITE_STOPPED_FLAG,
    JUDGE_STOPPED_FLAG,
    _generate_abstract_loop,
    _strip_judge_flags,
    finalize_status,
    step_abstract,
    step_extract,
    step_inspect,
    step_judge,
    step_label,
    step_label_and_extract,
)


class Pipeline:
    """Điều phối toàn bộ quy trình AI xử lý file .docx:
    inspect -> label -> extract -> abstract -> judge.
    """

    def __init__(self, cfg: dict, client: BaseClient, renderer: PromptRenderer | None = None):
        self.cfg = cfg
        self.client = client
        self.renderer = renderer or PromptRenderer(cfg.prompts_dir if hasattr(cfg, "prompts_dir") else cfg["paths"]["prompts"])

    def process(
        self,
        docx_path: str | Path,
        *,
        force: bool = False,
        only_step: str | None = None,
        ignore_mismatch: bool = False,
        restart: bool = False,
        cancel_event: threading.Event | None = None,
        skip_suspicious: bool = False,
        allow_suspicious: bool = False,
        user_note: str = "",
        model_override: str | None = None,
    ) -> dict:
        """Xử lý một file .docx qua pipeline."""
        pkg = sys.modules.get(__package__)
        fn = getattr(pkg, "process_file", process_file) if pkg is not None else process_file
        return fn(
            Path(docx_path),
            self.cfg,
            self.client,
            force=force,
            only_step=only_step,
            ignore_mismatch=ignore_mismatch,
            restart=restart,
            renderer=self.renderer,
            cancel_event=cancel_event,
            skip_suspicious=skip_suspicious,
            allow_suspicious=allow_suspicious,
            user_note=user_note,
            model_override=model_override,
        )

    async def process_async(
        self,
        docx_path: str | Path,
        *,
        force: bool = False,
        only_step: str | None = None,
        ignore_mismatch: bool = False,
        restart: bool = False,
        cancel_event: threading.Event | None = None,
        skip_suspicious: bool = False,
        allow_suspicious: bool = False,
        user_note: str = "",
        model_override: str | None = None,
    ) -> dict:
        """Xử lý bất đồng bộ (asyncio) một file .docx qua pipeline."""
        import asyncio

        return await asyncio.to_thread(
            self.process,
            docx_path,
            force=force,
            only_step=only_step,
            ignore_mismatch=ignore_mismatch,
            restart=restart,
            cancel_event=cancel_event,
            skip_suspicious=skip_suspicious,
            allow_suspicious=allow_suspicious,
            user_note=user_note,
            model_override=model_override,
        )

    async def process_batch_async(
        self,
        docx_paths: list[str | Path],
        *,
        max_concurrency: int = 4,
        force: bool = False,
        only_step: str | None = None,
        skip_suspicious: bool = True,
        allow_suspicious: bool = False,
    ) -> list[dict]:
        """Xử lý bất đồng bộ nhiều file .docx song song với giới hạn concurrency."""
        import asyncio

        if not docx_paths:
            return []
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def _one(p: str | Path) -> dict:
            async with sem:
                return await self.process_async(
                    p,
                    force=force,
                    only_step=only_step,
                    skip_suspicious=skip_suspicious,
                    allow_suspicious=allow_suspicious,
                )

        return list(await asyncio.gather(*(_one(p) for p in docx_paths)))

def _refresh_units_budget(
    units_data: UnitsData | None,
    cfg: dict,
    *,
    st: FileState | None = None,
    work_dir: Path | None = None,
) -> UnitsData | None:
    """Đồng bộ lại `units_data['budget']` theo cấu hình `cfg` hiện hành (và hồ sơ hiệu chỉnh nếu bật)."""
    if units_data and "total_words" in (units_data.get("budget") or {}):
        known_style = str(((st or {}).get("label") or {}).get("value") or "").strip() or None
        units_data["budget"] = compute_budget(
            units_data["budget"]["total_words"],
            cfg,
            style=known_style,
            has_query=bool(str(units_data.get("query") or "").strip()),
            n_docs=len(units_data.get("docs") or ()),
            work_dir=work_dir,
        )
    return units_data


SMART_JUDGE_FLAG_PREFIX = "[Smart Auto-Judge]"


def _should_trigger_smart_judge(
    units_data: UnitsData,
    st: FileState,
    cfg: dict,
    work_dir: Path,
) -> tuple[bool, dict | None]:
    """Kiểm tra có kích hoạt Smart Auto-Judge cho bài rủi ro G-Eval/BARTScore cao hay không (0 API)."""
    j_cfg = cfg.get("judge") or {}
    if j_cfg.get("enabled", False):
        return False, None
    eo_cfg = cfg.get("eval_opt") or {}
    if not eo_cfg.get("enabled", True) or not eo_cfg.get("smart_auto_judge", True):
        return False, None
    ext_t = str((st.get("extract") or {}).get("text") or "").strip()
    abs_t = str((st.get("abstract") or {}).get("text") or "").strip()
    if not (ext_t and abs_t):
        return False, None

    risk = ((st.get("checks") or {}).get("metrics") or {}).get("eval_risk")
    if not isinstance(risk, dict):
        try:
            from ..eval_opt import predict_file_risk_live

            chk_d = st.get("checks") or {}
            issues_d = chk_d.get("issues") or []
            err_codes = sorted({i.get("code") for i in issues_d if isinstance(i, dict) and i.get("level") == "error" and i.get("code")})
            warn_codes = sorted({i.get("code") for i in issues_d if isinstance(i, dict) and i.get("level") == "warning" and i.get("code")})
            risk = predict_file_risk_live(
                units_data,
                str((st.get("label") or {}).get("value") or ""),
                ext_t,
                abs_t,
                cfg,
                work_dir=work_dir,
                stage="full",
                local_error_codes=err_codes,
                local_warning_codes=warn_codes,
            )
        except Exception:  # noqa: BLE001
            return False, None

    if not isinstance(risk, dict) or not risk.get("available"):
        return False, None
    if risk.get("geval_high_risk") or risk.get("bart_high_risk"):
        return True, risk
    return False, risk


def _blocked_suspicious_result(ws: FileWorkspace, st: FileState, susp_info: dict) -> dict:
    """Dừng chạy tự động khi file nghi hủy chưa được người dùng xác nhận hợp lệ."""
    st["current_step"] = None
    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    ws.save_state(st)
    return {
        "skipped": True,
        "suspicious_blocked": True,
        "suspicious_reasons": list(susp_info.get("suspicious_reasons") or []),
        "state": st,
    }

def _clear_judge_skip_flags(st: dict) -> None:
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
        and not str(f).startswith("Đã dừng thủ công trong lúc tự sửa lại theo góp ý G-Eval")
        and not str(f).startswith(JUDGE_REWRITE_REJECTED_PREFIX)
        and not str(f).startswith(SMART_JUDGE_FLAG_PREFIX)
    ]

def _clear_judge_state(st: dict) -> None:
    """Xóa điểm G-Eval cũ cùng các cờ G-Eval cũ khi bản trích chọn/biên soạn vừa thay đổi."""
    st["judge"] = None
    _clear_stale(st, "judge")
    _strip_judge_flags(st)

class _LinkedCancelEvent:
    """Sự kiện hủy kết hợp: bật khi người dùng bấm Dừng (parent) hoặc luồng anh em thất bại (local)."""

    def __init__(self, parent: threading.Event | None, local: threading.Event):
        self._parent = parent
        self._local = local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._parent is not None and self._parent.is_set())

    def set(self) -> None:
        self._local.set()

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._parent is None:
            return self._local.wait(timeout=timeout)
        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        while True:
            if self.is_set():
                return True
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.05, rem)
            else:
                step = 0.05
            if self._local.wait(timeout=step):
                return True
            if self._parent.is_set():
                return True

class _NoSaveWorkspaceProxy:
    """Proxy trỏ tới FileWorkspace thật nhưng trì hoãn save_state khi chạy song song label + extract."""

    def __init__(self, ws: FileWorkspace):
        self._ws = ws

    def save_state(self, state: dict) -> None:
        return None

    def __getattr__(self, name: str):
        return getattr(self._ws, name)

def _run_label_and_extract_parallel(
    ws: FileWorkspace,
    units_data: UnitsData,
    client: BaseClient,
    renderer: PromptRenderer,
    cfg: dict,
    st: FileState,
    eff_cancel: threading.Event | None,
    *,
    user_note: str = "",
    model_override: str | None = None,
    extract_rerun_hints: str = "",
) -> None:
    """Chạy song song bước Gán nhãn (label) và Trích chọn (extract) vì 2 bước hoàn toàn độc lập.

    - Dùng 2 bản sao state độc lập + proxy không ghi đè state.json giữa chừng.
    - Nếu một bước lỗi hoặc người dùng bấm Dừng -> phát hủy ngay cho bước anh em.
    - Nếu 1 bước kịp xong và bước kia lỗi (không phải người dùng hủy) -> vẫn lưu lại bước đã xong
      để lần chạy nối tiếp không phải gọi lại tốn RPD.
    """
    st_lb = copy.deepcopy(st)
    st_ex = copy.deepcopy(st)
    proxy_ws = _NoSaveWorkspaceProxy(ws)
    pair_cancel = threading.Event()
    linked_ev = _LinkedCancelEvent(eff_cancel, pair_cancel)
    errs: dict[str, BaseException | None] = {"label": None, "extract": None}

    def _run_label_worker() -> None:
        try:
            with bind_cancel_event(linked_ev), bind_model_override(model_override):
                step_label(proxy_ws, dict(units_data), client, renderer, cfg, st_lb, user_note=user_note)
        except BaseException as exc:  # noqa: BLE001
            errs["label"] = exc
            pair_cancel.set()

    def _run_extract_worker() -> None:
        try:
            with bind_cancel_event(linked_ev), bind_model_override(model_override):
                step_extract(
                    proxy_ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st_ex,
                    user_note=user_note,
                    rerun_hints=extract_rerun_hints,
                )
        except BaseException as exc:  # noqa: BLE001
            errs["extract"] = exc
            pair_cancel.set()

    t_lb = threading.Thread(target=_run_label_worker, name=f"tomtat_par_label_{ws.stem}", daemon=True)
    t_ex = threading.Thread(target=_run_extract_worker, name=f"tomtat_par_extract_{ws.stem}", daemon=True)
    t_lb.start()
    t_ex.start()
    t_lb.join()
    t_ex.join()

    # Hợp nhất trước bất kỳ bước anh em nào đã kịp hoàn tất sạch (kể cả khi người dùng bấm Dừng hoặc bước kia lỗi)
    # để không làm mất lượt RPD đã trả về kết quả hợp lệ.
    any_completed = False
    if errs["label"] is None:
        st["label"] = st_lb["label"]
        _remove_flag(st, LABEL_REVIEW_FLAG)
        if LABEL_REVIEW_FLAG in (st_lb.get("flags") or []):
            _add_flag(st, LABEL_REVIEW_FLAG)
        _clear_stale(st, "label")
        any_completed = True
    if errs["extract"] is None:
        st["extract"] = st_ex["extract"]
        _clear_stale(st, "extract")
        any_completed = True

    merged_model = (
        ((st.get("extract") or {}).get("model_used") if errs["extract"] is None else "")
        or ((st.get("label") or {}).get("model_used") if errs["label"] is None else "")
    )
    if merged_model:
        st["model_used"] = merged_model

    if eff_cancel is not None and eff_cancel.is_set():
        if any_completed:
            ws.save_state(st)
        raise LLMCancelledError("Đã dừng chạy AI theo yêu cầu của người dùng.")

    if errs["label"] is not None or errs["extract"] is not None:
        if any_completed:
            ws.save_state(st)
        # Ưu tiên ném lại lỗi gốc (không phải LLMCancelledError phát sinh do hủy luồng anh em)
        primary_err = None
        for key_name in ("label", "extract"):
            e = errs[key_name]
            if e is not None and not isinstance(e, LLMCancelledError):
                primary_err = e
                break
        if primary_err is None:
            primary_err = errs["label"] or errs["extract"]
        raise primary_err

    if st.get("status") not in DONE_STATUSES:
        st["status"] = STATUS_PENDING
    ws.save_state(st)

def _commit_draft_before_judge(
    ws: FileWorkspace,
    units_data: UnitsData,
    cfg: dict,
    st: FileState,
    *,
    ignore_mismatch: bool,
    version_source: str,
    version_note: str,
) -> int | None:
    """Chốt ngay trạng thái `Đã có nháp` + bản chụp nháp sau khi xong `abstract`, TRƯỚC khi vào `judge` (BUG-128).

    Chạy khi `judge.enabled=True` HOẶC khi Smart Auto-Judge sắp kích hoạt trên bài rủi ro cao.
    Trả về số version vừa lưu (`int`) nếu đã ghi snapshot mới để cuối chuỗi cập nhật tại chỗ
    (không đẻ thêm version trùng, bảo toàn `BUG-057`), hoặc `None` nếu không ghi mới.
    """
    if not ((st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text")):
        return None
    judge_on = bool((cfg.get("judge") or {}).get("enabled", False))
    if not judge_on:
        smart_on, _ = _should_trigger_smart_judge(units_data, st, cfg, ws.dir.parent)
        if not smart_on:
            return None
    finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
    saved_ver: int | None = None
    if ws.differs_from_latest_version(st):
        saved_ver = ws.save_draft_version(st, source=version_source, note=version_note)
    ws.save_state(st)
    return saved_ver


def _run_judge_if_eligible(
    ws: FileWorkspace,
    units_data: UnitsData,
    client: BaseClient,
    renderer: PromptRenderer,
    cfg: dict,
    st: FileState,
    *,
    ignore_mismatch: bool,
    eff_cancel: threading.Event | None,
    backup_cb,
    force_check: bool = False,
    defer_judge: bool = False,
    defer_state: dict | None = None,
) -> tuple[bool, str | None]:
    """Chạy bước G-Eval khi judge.enabled=True và vượt qua gatekeeper only_if_checks_ok.

    Trả về `(ran_judge, skipped_reason)`:
    - Nếu bị chặn bởi `only_if_checks_ok`, ghi cờ giải thích rõ lý do lên `st["flags"]`
      để người dùng không nhầm tưởng pipeline bỏ sót bước chấm G-Eval.
    - Nếu `defer_judge=True` và bản nháp đạt kiểm tra cơ học (`BUG-142`): không gọi `step_judge`
      đồng bộ tại chỗ để luồng Pro nhả slot ngay; đánh dấu `defer_state["deferred"] = True`
      để `BatchManager` đẩy bài sang hàng đợi làn `🎯 Chấm G-Eval` song song.
    - Nếu người dùng bấm Dừng (`LLMCancelledError`) khi bài đã xong `abstract` (`BUG-128`):
      giữ nguyên bản nháp đã hoàn tất (`Đã có nháp` nếu đạt kiểm tra cơ học) và chỉ gắn cờ;
      nếu dừng lúc đang tự sửa lại vòng 2 (`rewrite_once_if_below`), `step_judge` đã hoàn tác
      về bản nháp vòng 1 và giữ điểm G-Eval vòng 1 kèm cờ `JUDGE_REWRITE_STOPPED_FLAG`.
    """
    j_cfg = cfg.get("judge", {})
    smart_triggered = False
    smart_risk: dict | None = None
    eff_cfg = cfg
    if not j_cfg.get("enabled", False):
        if st.get("checks") is None or force_check:
            finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
        smart_triggered, smart_risk = _should_trigger_smart_judge(units_data, st, cfg, ws.dir.parent)
        if not smart_triggered:
            return False, None
        eo_cfg = cfg.get("eval_opt") or {}
        if eo_cfg.get("smart_judge_rewrite", True):
            eff_cfg = copy.deepcopy(cfg)
            eff_cfg.setdefault("judge", {})["rewrite_once_if_below"] = True

    _clear_judge_skip_flags(st)
    if smart_triggered and smart_risk is not None:
        gp = float(smart_risk.get("geval_fail_prob") or 0.0)
        bp = float(smart_risk.get("bart_fail_prob") or 0.0)
        _add_flag(
            st,
            f"{SMART_JUDGE_FLAG_PREFIX} Tự động kích hoạt chấm G-Eval do dự báo rủi ro cao "
            f"(G-Eval={gp:.0%}, BART={bp:.0%}).",
        )
    chk_cur = st.get("checks")
    if chk_cur is None or force_check:
        chk_cur = finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent).get("checks")
    checks_passed = bool((chk_cur or {}).get("ok"))
    if j_cfg.get("only_if_checks_ok", True) and not checks_passed:
        n_err = int((chk_cur or {}).get("n_errors") or 0)
        err_part = f"còn {n_err} lỗi cơ học" if n_err > 0 else "chưa đạt kiểm tra cơ học"
        reason = (
            f"Bỏ qua bước tự chấm G-Eval vì bản nháp {err_part} "
            "(đang bật only_if_checks_ok để tiết kiệm RPD; bạn vẫn có thể bấm 'AI: Chấm G-Eval' để chấm thủ công)."
        )
        _add_flag(st, reason)
        return False, reason

    if defer_judge and checks_passed:
        if defer_state is not None:
            defer_state["deferred"] = True
        return False, None

    try:
        check_not_cancelled(eff_cancel)
        backup_cb("judge")
        st["current_step"] = "judge"
        ws.save_state(st)
        # Bước judge tự động trong chuỗi chạy lại luôn dùng chuỗi cấu hình riêng (BUG-032),
        # tránh tiêu tốn RPD của model chính mà người dùng khóa cho bước trích chọn/biên soạn.
        with bind_model_override(None):
            step_judge(ws, units_data, client, renderer, eff_cfg, st)
        if st.get("judge") is None:
            # BUG-147: Tự sửa lại bản biên soạn vòng 2 thành công nhưng lượt chấm lại G-Eval bị lỗi ->
            # đã xóa điểm cũ và giữ bản mới để tự động vào danh sách chấm bù G-Eval.
            skip_flag = next(
                (str(f) for f in (st.get("flags") or []) if str(f).startswith("Bỏ qua bước tự chấm G-Eval")),
                "Bỏ qua bước tự chấm G-Eval sau khi tự sửa lại bản biên soạn.",
            )
            return False, skip_flag
        return True, None
    except LLMCancelledError:
        if JUDGE_REWRITE_STOPPED_FLAG in (st.get("flags") or []) and st.get("judge"):
            return True, JUDGE_REWRITE_STOPPED_FLAG
        existing_skip = next(
            (str(f) for f in (st.get("flags") or []) if str(f).startswith("Bỏ qua bước tự chấm G-Eval")),
            None,
        )
        if not existing_skip:
            _add_flag(st, JUDGE_STOPPED_FLAG)
            ws.save_state(st)
        return False, existing_skip or JUDGE_STOPPED_FLAG
    except LLMError as judge_exc:
        reason = f"Bỏ qua bước tự chấm G-Eval ({judge_exc})."
        _add_flag(st, reason)
        return False, reason

def process_file(docx_path: Path, cfg: dict, client: BaseClient, *,
                 force: bool = False, only_step: str | None = None,
                 ignore_mismatch: bool = False, restart: bool = False,
                 renderer: PromptRenderer | None = None,
                 cancel_event: threading.Event | None = None,
                 skip_suspicious: bool = False,
                 allow_suspicious: bool = False,
                 user_note: str = "",
                 model_override: str | None = None,
                 defer_judge: bool | None = None) -> dict:
    """Xử lý một file .docx (toàn bộ pipeline hoặc chỉ một bước / chạy nối tiếp từ một bước)."""
    ws = FileWorkspace(cfg.work_dir, docx_path)
    st = ws.load_state()
    if not force and not only_step and st["status"] in DONE_STATUSES:
        allow_stale_draft = (
            st["status"] == STATUS_DRAFT
            and needs_abstract_rerun(st)
        )
        if not allow_stale_draft:
            return {"skipped": True, "state": st}

    eff_cancel = cancel_event if cancel_event is not None else get_active_cancel_event()
    eff_defer_judge = is_defer_judge_context() if defer_judge is None else bool(defer_judge)
    clean_note = nfc(str(user_note or "")).strip()[:1000]
    clean_model = normalize_model_override(model_override)
    ai_ver_note = _format_ai_version_note(clean_note, clean_model)
    prev_status = st.get("status")
    had_local_edits = ws.differs_from_latest_version(st)
    had_prev_judge = bool(st.get("judge"))
    mutated_by_ai = False

    if renderer is None:
        renderer = PromptRenderer(cfg.prompts_dir)
    # Kiểm tra trước bước hợp lệ và điều kiện tiên quyết của chế độ chạy từ một bước
    # trước khi chạm vào state/flags để tránh làm hỏng trạng thái nếu thiếu dữ liệu đầu vào.
    valid_only_steps = (*STEPS_ORDER, "label_extract", "extract_abstract", "from_extract", "from_abstract")
    if only_step and only_step not in valid_only_steps:
        raise ValueError(f"Bước không hợp lệ: {only_step}. Chọn: {valid_only_steps}")
    if only_step in ("from_extract", "from_abstract"):
        cur_lb = nfc(str((st.get("label") or {}).get("value") or "")).strip()
        if cur_lb not in STYLES:
            target_vi = "Trích chọn" if only_step == "from_extract" else "Biên soạn"
            return {
                "skipped": True,
                "validation_error": True,
                "error": (
                    f"Chưa có nhãn phong cách hợp lệ để chạy từ bước {target_vi}. "
                    "Hãy chọn phong cách hoặc chạy AI Gán nhãn trước."
                ),
                "state": st,
            }
        if only_step == "from_abstract":
            cur_ext = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
            if not cur_ext:
                return {
                    "skipped": True,
                    "validation_error": True,
                    "error": (
                        "Chưa có Bản trích chọn để chạy từ bước Biên soạn. "
                        "Hãy chọn câu hoặc chạy bước Trích chọn trước."
                    ),
                    "state": st,
                }

    # Thu thập gợi ý tinh chỉnh tự động từ bản nháp trước (0 API) khi chạy lại mà không có ghi chú người dùng,
    # thực hiện TRƯỚC khi nhánh `restart=True` xóa trắng `st` (BUG-155).
    extract_rerun_hints = ""
    abstract_rerun_hints = ""
    if not clean_note and bool((cfg.get("eval_opt") or {}).get("enabled", True)):
        prev_ext_present = bool(str((st.get("extract") or {}).get("text") or "").strip())
        prev_abs_present = bool(str((st.get("abstract") or {}).get("text") or "").strip())
        is_rerun_with_draft = bool(
            (prev_ext_present or prev_abs_present)
            and (
                restart
                or force
                or only_step in (
                    "label_extract",
                    "extract",
                    "extract_abstract",
                    "from_extract",
                    "abstract",
                    "from_abstract",
                )
            )
        )
        if is_rerun_with_draft and only_step not in ("inspect", "label", "judge"):
            prev_units_for_hints = _refresh_units_budget(ws.load_units(), cfg, st=st, work_dir=ws.dir.parent)
            if prev_units_for_hints is not None:
                prev_stale_set = set(st.get("stale_steps") or [])
                keep_ext_for_judge = bool(
                    only_step in ("abstract", "from_abstract")
                    and "abstract" not in prev_stale_set
                )
                try:
                    hints_map = build_rerun_refinement_hints(
                        st,
                        prev_units_for_hints,
                        cfg,
                        work_dir=ws.dir.parent,
                        include_judge_abstract_issues=keep_ext_for_judge,
                    )
                    extract_rerun_hints = format_rerun_hints(hints_map.get("extract"))
                    abstract_rerun_hints = format_rerun_hints(hints_map.get("abstract"))
                except Exception:  # noqa: BLE001
                    extract_rerun_hints = ""
                    abstract_rerun_hints = ""

    # Xóa thông báo lỗi cũ trong flags mỗi khi bắt đầu chạy lại
    old_err = st.get("error_message")
    st["flags"] = [
        f for f in (st.get("flags") or [])
        if f != old_err
        and not f.startswith("Gọi Gemini thất bại")
        and not f.startswith("Gọi Gemini tạm nghỉ")
        and not f.startswith("Bỏ qua bước tự chấm G-Eval")
        and not f.startswith("Đã dừng thủ công trong lúc tự sửa lại theo góp ý G-Eval")
        and "UndefinedError" not in f
        and "APITimeoutError" not in f
        and "TimeoutError" not in f
        and "ReadTimeout" not in f
        and "ConnectTimeout" not in f
        and "InternalServerError" not in f
        and "RateLimitError" not in f
        and "Error:" not in f
        and "Exception:" not in f
    ]
    st["error_message"] = None
    if st.get("status") == STATUS_ERROR:
        st["status"] = STATUS_PENDING
    init_step_map = {
        "extract_abstract": "extract",
        "from_extract": "extract",
        "from_abstract": "abstract",
    }
    auto_from_abstract = (not only_step) and (not restart) and is_stale_abstract_only(st)
    st["current_step"] = (
        init_step_map.get(only_step, only_step)
        if only_step
        else ("abstract" if auto_from_abstract else "inspect")
    )
    ws.save_state(st)
    pre_ai_backed_up = False

    def _backup_before_ai(step_label: str) -> None:
        nonlocal pre_ai_backed_up
        if pre_ai_backed_up:
            return
        pre_ai_backed_up = True
        if ws.differs_from_latest_version(st):
            ws.save_draft_version(
                st,
                source="auto:before_ai",
                note=f"Tự động lưu trước khi AI chạy lại ({step_label})",
            )

    try:
        with bind_cancel_event(eff_cancel), bind_model_override(clean_model):
            check_not_cancelled(eff_cancel)
            if only_step:
                units_data = _refresh_units_budget(ws.load_units(), cfg, st=st, work_dir=ws.dir.parent)
                if only_step == "inspect" or units_data is None:
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "inspect"
                    ws.save_state(st)
                    units_data = step_inspect(ws, cfg, st)
                if only_step != "inspect":
                    susp_info = sync_suspicious_state(st, units_data, work_dir=ws.dir.parent)
                    if skip_suspicious and susp_info["blocked_auto"] and not allow_suspicious:
                        return _blocked_suspicious_result(ws, st, susp_info)
                    check_not_cancelled(eff_cancel)
                    if only_step in ("extract", "extract_abstract", "from_extract", "abstract", "from_abstract", "judge"):
                        sync_manual_label_metadata(
                            st,
                            (st.get("label") or {}).get("value", ""),
                            cfg,
                        )
                    _backup_before_ai(only_step)
                prev_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                label_changed = False
                new_label = prev_label
                judge_skipped_reason: str | None = None
                pre_saved_draft_ver: int | None = None
                if only_step == "label":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "label"
                    ws.save_state(st)
                    step_label(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    new_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                    differs = new_label != prev_label
                    newly_marked: list[str] = []
                    if differs:
                        reason = (
                            f"Nhãn phong cách đã thay đổi từ '{prev_label}' sang '{new_label}'"
                            if prev_label
                            else f"Đã gán nhãn phong cách '{new_label}'"
                        )
                        newly_marked = _mark_stale_after(st, "label", reason=reason)
                    label_changed = bool(differs and (prev_label or newly_marked))
                elif only_step == "label_extract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "label_extract"
                    ws.save_state(st)
                    step_label_and_extract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=extract_rerun_hints,
                    )
                    mutated_by_ai = True
                    new_label = nfc(str((st.get("label") or {}).get("value") or "")).strip()
                    differs = new_label != prev_label
                    label_changed = bool(differs and prev_label)
                    reason = (
                        f"Nhãn phong cách đã đổi sang '{new_label}' và Bản trích chọn vừa được AI tạo lại"
                        if label_changed
                        else "Bản trích chọn vừa được AI tạo lại"
                    )
                    _mark_stale_after(st, "extract", reason=reason)
                elif only_step == "extract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=extract_rerun_hints,
                    )
                    mutated_by_ai = True
                    _mark_stale_after(st, "extract", reason="Bản trích chọn vừa được AI tạo lại")
                elif only_step == "extract_abstract":
                    if not (st.get("label") or {}).get("value"):
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "label"
                        ws.save_state(st)
                        step_label(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=extract_rerun_hints,
                    )
                    mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=abstract_rerun_hints,
                    )
                    _clear_judge_state(st)
                    _mark_stale_after(st, "abstract", reason="Bản trích chọn và Bản biên soạn vừa được AI tạo lại")
                elif only_step == "from_extract":
                    # Ghi đè an toàn từng bước: chỉ cập nhật state khi bước hoàn tất,
                    # xóa điểm G-Eval cũ & đánh dấu stale bước sau phòng khi lỗi/dừng giữa chừng.
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=extract_rerun_hints,
                    )
                    mutated_by_ai = True
                    _clear_judge_state(st)
                    _mark_stale_after(st, "extract", reason="Bản trích chọn vừa được AI tạo lại")
                    ws.save_state(st)

                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=abstract_rerun_hints,
                    )
                    _clear_judge_state(st)
                    ws.save_state(st)
                    pre_saved_draft_ver = _commit_draft_before_judge(
                        ws,
                        units_data,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        version_source="ai:from_extract",
                        version_note=ai_ver_note,
                    )

                    _, judge_skipped_reason = _run_judge_if_eligible(
                        ws,
                        units_data,
                        client,
                        renderer,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        eff_cancel=eff_cancel,
                        backup_cb=_backup_before_ai,
                        force_check=pre_saved_draft_ver is None,
                    )
                elif only_step == "from_abstract":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=abstract_rerun_hints,
                    )
                    mutated_by_ai = True
                    _clear_judge_state(st)
                    ws.save_state(st)
                    pre_saved_draft_ver = _commit_draft_before_judge(
                        ws,
                        units_data,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        version_source="ai:from_abstract",
                        version_note=ai_ver_note,
                    )

                    _, judge_skipped_reason = _run_judge_if_eligible(
                        ws,
                        units_data,
                        client,
                        renderer,
                        cfg,
                        st,
                        ignore_mismatch=ignore_mismatch,
                        eff_cancel=eff_cancel,
                        backup_cb=_backup_before_ai,
                        force_check=pre_saved_draft_ver is None,
                    )
                elif only_step == "abstract":
                    if not st["label"]["value"]:
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "label"
                        ws.save_state(st)
                        step_label(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    if not st["extract"]["text"]:
                        check_not_cancelled(eff_cancel)
                        st["current_step"] = "extract"
                        ws.save_state(st)
                        step_extract(ws, units_data, client, renderer, cfg, st)
                        mutated_by_ai = True
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    step_abstract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=abstract_rerun_hints,
                    )
                    mutated_by_ai = True
                    _clear_judge_state(st)
                    _mark_stale_after(st, "abstract", reason="Bản biên soạn vừa được AI viết lại")
                elif only_step == "judge":
                    check_not_cancelled(eff_cancel)
                    st["current_step"] = "judge"
                    ws.save_state(st)
                    step_judge(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    mutated_by_ai = True
                    _mark_stale_after(st, "judge")
                    if st.get("judge") is None:
                        judge_skipped_reason = next(
                            (
                                str(f)
                                for f in (st.get("flags") or [])
                                if str(f).startswith("Bỏ qua bước tự chấm G-Eval")
                            ),
                            "Bỏ qua bước tự chấm G-Eval sau khi tự sửa lại bản biên soạn.",
                        )
                else:
                    _mark_stale_after(st, only_step)
                if (st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text"):
                    finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
                st["current_step"] = None
                if only_step != "inspect":
                    ws.save_draft_version(
                        st,
                        source=f"ai:{only_step}",
                        note=ai_ver_note,
                        replace_version=pre_saved_draft_ver,
                    )
                ws.save_state(st)
                res_out: dict = {"skipped": False, "state": st}
                if judge_skipped_reason:
                    res_out["judge_skipped_reason"] = judge_skipped_reason
                    if (
                        judge_skipped_reason in (JUDGE_STOPPED_FLAG, JUDGE_REWRITE_STOPPED_FLAG)
                        or "(đã dừng thủ công)" in judge_skipped_reason
                    ):
                        res_out["judge_cancelled"] = True
                if only_step in ("label", "label_extract"):
                    res_out.update({
                        "label_changed": label_changed,
                        "previous_label": prev_label,
                        "new_label": new_label,
                    })
                return res_out

            # Kiểm tra dấu hiệu nghi hủy TRƯỚC khi xóa state cũ (restart) hoặc gọi bất kỳ AI nào
            if skip_suspicious and not allow_suspicious and restart and ws.docx_path.exists():
                check_not_cancelled(eff_cancel)
                peek_units = inspect_docx(ws.docx_path, cfg)
                peek_susp = resolve_suspicious_status(st, peek_units, work_dir=ws.dir.parent)
                if peek_susp["blocked_auto"]:
                    ws.save_units(peek_units)
                    sync_suspicious_state(st, peek_units, work_dir=ws.dir.parent)
                    return _blocked_suspicious_result(ws, st, peek_susp)

            # Chạy toàn bộ pipeline: tự động kế thừa thông minh những bước đã làm xong đạt chuẩn,
            # chỉ gọi AI cho những bước còn thiếu hoặc cần sửa, trừ khi có yêu cầu restart từ đầu.
            if restart:
                _backup_before_ai("cả bài")
                mutated_by_ai = True
                defaults = ws.default_state()
                st["status"] = STATUS_PENDING
                st["label"] = defaults["label"]
                st["extract"] = defaults["extract"]
                st["abstract"] = defaults["abstract"]
                st["judge"] = None
                st["checks"] = None
                st["flags"] = []
                st["stale_steps"] = []
                st["stale_reason"] = None
                st["model_used"] = ""
                ws.save_state(st)

            # Tải units_data đã tách câu (nếu chưa có hoặc đang restart từ đầu thì gọi step_inspect)
            units_data = None if (restart and ws.docx_path.exists()) else _refresh_units_budget(ws.load_units(), cfg, st=st, work_dir=ws.dir.parent)
            if units_data is None:
                check_not_cancelled(eff_cancel)
                st["current_step"] = "inspect"
                ws.save_state(st)
                units_data = step_inspect(ws, cfg, st)

            susp_info = sync_suspicious_state(st, units_data, work_dir=ws.dir.parent)
            if skip_suspicious and susp_info["blocked_auto"] and not allow_suspicious:
                return _blocked_suspicious_result(ws, st, susp_info)

            if (
                units_data.get("filename_mismatch")
                and cfg.get("layout", {}).get("on_mismatch", "stop") == "stop"
                and not ignore_mismatch
            ):
                st["status"] = STATUS_PENDING
                st["current_step"] = None
                ws.save_state(st)
                return {"skipped": False, "state": st}

            ran_ai = False

            # Nếu file chỉ đang stale từ bước Biên soạn (vd đổi phong cách chức năng hoặc sửa Bản trích chọn)
            # và đã có sẵn phong cách hợp lệ + Bản trích chọn không rỗng -> luôn giữ nguyên phong cách &
            # Bản trích chọn hiện tại (tuyệt đối không ghi đè trích chọn kể cả khi có lỗi cơ học),
            # chạy lại Biên soạn mới hoàn toàn -> xóa G-Eval cũ -> tự chấm G-Eval (giống `from_abstract`).
            if auto_from_abstract:
                sync_manual_label_metadata(
                    st,
                    (st.get("label") or {}).get("value", ""),
                    cfg,
                )
                check_not_cancelled(eff_cancel)
                _backup_before_ai("from_abstract")
                st["current_step"] = "abstract"
                ws.save_state(st)
                step_abstract(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                mutated_by_ai = True
                ran_ai = True
                _clear_judge_state(st)
                ws.save_state(st)
                pre_saved_auto_abs_ver = _commit_draft_before_judge(
                    ws,
                    units_data,
                    cfg,
                    st,
                    ignore_mismatch=ignore_mismatch,
                    version_source="ai:from_abstract",
                    version_note=ai_ver_note,
                )

                defer_auto_abs: dict[str, bool] = {"deferred": False}
                _, judge_skipped_reason = _run_judge_if_eligible(
                    ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st,
                    ignore_mismatch=ignore_mismatch,
                    eff_cancel=eff_cancel,
                    backup_cb=_backup_before_ai,
                    force_check=pre_saved_auto_abs_ver is None,
                    defer_judge=eff_defer_judge,
                    defer_state=defer_auto_abs,
                )
                finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
                st["current_step"] = None
                ws.save_draft_version(
                    st,
                    source="ai:from_abstract",
                    note=ai_ver_note,
                    replace_version=pre_saved_auto_abs_ver,
                )
                ws.save_state(st)
                res_auto_abs: dict = {"skipped": False, "state": st, "auto_from_abstract": True}
                if defer_auto_abs["deferred"]:
                    res_auto_abs["judge_deferred"] = True
                if judge_skipped_reason:
                    res_auto_abs["judge_skipped_reason"] = judge_skipped_reason
                    if judge_skipped_reason in (JUDGE_STOPPED_FLAG, JUDGE_REWRITE_STOPPED_FLAG):
                        res_auto_abs["judge_cancelled"] = True
                return res_auto_abs

            # Kiểm tra trạng thái hiện có của Bước 1 (label) và Bước 2 (extract)
            has_valid_label = bool(
                (st.get("label") or {}).get("value") in STYLES
                and (st.get("label") or {}).get("confidence")
            )
            prev_ext_text = (st.get("extract") or {}).get("text", "")
            prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
            prev_ext_excs = (st.get("extract") or {}).get("excerpts")
            prev_ext_words = (st.get("extract") or {}).get("words", 0)
            has_valid_extract = False
            if prev_ext_text and prev_ext_sels and prev_ext_words > 0:
                chk_prev = run_checks(
                    units_data,
                    (st.get("label") or {}).get("value") or STYLES[0],
                    prev_ext_text,
                    "ok.",
                    cfg,
                    suspicious_decision=st.get("suspicious_decision"),
                    suspicious_note=st.get("suspicious_note"),
                    work_dir=ws.dir.parent,
                    exclude_stem=ws.stem,
                    extract_selections=prev_ext_sels,
                    extract_excerpts=prev_ext_excs,
                )
                has_valid_extract = len(chk_prev.of(level="error", target="extract")) == 0

            stale_now = set(st.get("stale_steps") or [])
            need_label = restart or not has_valid_label
            need_extract = restart or ("extract" in stale_now) or not has_valid_extract

            from ..llm import GeminiClient
            can_combine_le = bool(cfg.get("combine_label_extract", False))
            can_parallel_le = bool(
                not can_combine_le
                and cfg.get("parallel_label_extract", True)
                and (isinstance(client, GeminiClient) or getattr(client, "supports_parallel_steps", False))
            )

            if need_label and need_extract and can_combine_le:
                # Gộp Bước 1 & 2 thành 1 lượt gọi AI duy nhất để tiết kiệm 33% RPD non-lite & giảm rủi ro QPS
                check_not_cancelled(eff_cancel)
                _backup_before_ai("label_extract")
                st["label"] = {}
                st["extract"] = {}
                mutated_by_ai = True
                st["current_step"] = "label_extract"
                ws.save_state(st)
                step_label_and_extract(
                    ws, units_data, client, renderer, cfg, st,
                    user_note=clean_note,
                    rerun_hints=extract_rerun_hints,
                )
                ran_ai = True
                has_valid_label = bool(
                    (st.get("label") or {}).get("value") in STYLES
                    and (st.get("label") or {}).get("confidence")
                )
                prev_ext_text = (st.get("extract") or {}).get("text", "")
                prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                prev_ext_words = (st.get("extract") or {}).get("words", 0)
                has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)
            elif need_label and need_extract and can_parallel_le:
                # Bước 1 & 2 độc lập nhau -> chạy song song để rút ngắn gần một nửa thời gian chờ
                check_not_cancelled(eff_cancel)
                _backup_before_ai("label_extract")
                st["label"] = {}
                st["extract"] = {}
                mutated_by_ai = True
                st["current_step"] = "label_extract"
                ws.save_state(st)
                _run_label_and_extract_parallel(
                    ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st,
                    eff_cancel,
                    user_note=clean_note,
                    model_override=clean_model,
                    extract_rerun_hints=extract_rerun_hints,
                )
                ran_ai = True
                has_valid_label = bool(
                    (st.get("label") or {}).get("value") in STYLES
                    and (st.get("label") or {}).get("confidence")
                )
                prev_ext_text = (st.get("extract") or {}).get("text", "")
                prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                prev_ext_words = (st.get("extract") or {}).get("words", 0)
                has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)
            else:
                # Bước 1: Gán nhãn phong cách chức năng (label)
                if need_label:
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("label")
                    st["label"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                    mutated_by_ai = True
                    st["current_step"] = "label"
                    ws.save_state(st)
                    step_label(ws, units_data, client, renderer, cfg, st, user_note=clean_note)
                    ran_ai = True
                    has_valid_label = bool(
                        (st.get("label") or {}).get("value") in STYLES
                        and (st.get("label") or {}).get("confidence")
                    )

                # Bước 2: Trích chọn câu (extract)
                # 100% hoàn thành nghĩa là: có text, selections hợp lệ, words > 0, và không có lỗi error
                if need_extract:
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("extract")
                    st["extract"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                    mutated_by_ai = True
                    st["current_step"] = "extract"
                    ws.save_state(st)
                    step_extract(
                        ws, units_data, client, renderer, cfg, st,
                        user_note=clean_note,
                        rerun_hints=extract_rerun_hints,
                    )
                    ran_ai = True
                    prev_ext_text = (st.get("extract") or {}).get("text", "")
                    prev_ext_sels = (st.get("extract") or {}).get("selections") or {}
                    prev_ext_words = (st.get("extract") or {}).get("words", 0)
                    has_valid_extract = bool(prev_ext_text and prev_ext_sels and prev_ext_words > 0)

            # Bước 3: Biên soạn tóm tắt (abstract)
            # 100% hoàn thành nghĩa là: có text, words > 0, không bị đánh dấu stale, và chk_abs.ok
            prev_abs_text = (st.get("abstract") or {}).get("text", "")
            prev_abs_words = (st.get("abstract") or {}).get("words", 0)
            abstract_is_stale = needs_abstract_rerun(st)
            has_valid_abstract = False
            abstract_regenerated = False
            if (
                prev_abs_text
                and prev_abs_words > 0
                and has_valid_label
                and has_valid_extract
                and not abstract_is_stale
            ):
                chk_abs = run_checks(
                    units_data,
                    st["label"]["value"],
                    st["extract"]["text"],
                    prev_abs_text,
                    cfg,
                    suspicious_decision=st.get("suspicious_decision"),
                    suspicious_note=st.get("suspicious_note"),
                    work_dir=ws.dir.parent,
                    exclude_stem=ws.stem,
                    extract_selections=(st.get("extract") or {}).get("selections"),
                    extract_excerpts=(st.get("extract") or {}).get("excerpts"),
                )
                has_valid_abstract = chk_abs.ok
                if not has_valid_abstract:
                    # Nếu abstract cũ có lỗi cơ học, gửi lỗi cũ để AI sửa
                    check_not_cancelled(eff_cancel)
                    _backup_before_ai("abstract")
                    st["current_step"] = "abstract"
                    ws.save_state(st)
                    fb = retry_feedback(chk_abs, cfg, target="abstract")
                    err_list = fb or [i.message for i in chk_abs.errors]
                    _generate_abstract_loop(
                        ws, units_data, client, renderer, cfg, st,
                        extra_errors=err_list,
                        user_note=clean_note,
                        rerun_hints=abstract_rerun_hints,
                    )
                    _clear_judge_state(st)
                    mutated_by_ai = True
                    ran_ai = True
                    abstract_regenerated = True
                else:
                    st["checks"] = chk_abs.to_dict()
            else:
                check_not_cancelled(eff_cancel)
                _backup_before_ai("abstract")
                if not abstract_is_stale:
                    st["abstract"] = {}  # Nếu bước trước làm dở/chưa xong 100%, hủy bỏ và làm lại từ đầu bước này
                _clear_judge_state(st)
                st["current_step"] = "abstract"
                ws.save_state(st)
                step_abstract(
                    ws, units_data, client, renderer, cfg, st,
                    user_note=clean_note,
                    rerun_hints="" if abstract_is_stale else abstract_rerun_hints,
                )
                mutated_by_ai = True
                ran_ai = True
                abstract_regenerated = True

            # Bước 4: Tự chấm G-Eval (nếu được bật, chưa có điểm và đạt ngưỡng kiểm tra cơ học khi bật gatekeeper)
            # BUG-128: Chốt ngay trạng thái `Đã có nháp` + bản chụp phiên bản ngay khi xong `abstract`
            # trước khi bước vào `judge`, để file được coi là đã có nháp kể cả khi dừng lúc đang chấm G-Eval.
            judge_skipped_reason: str | None = None
            pre_saved_full_ver: int | None = None
            defer_full: dict[str, bool] = {"deferred": False}
            if restart or abstract_regenerated or not st.get("judge"):
                pre_saved_full_ver = _commit_draft_before_judge(
                    ws,
                    units_data,
                    cfg,
                    st,
                    ignore_mismatch=ignore_mismatch,
                    version_source="ai:pipeline",
                    version_note=ai_ver_note,
                )
                ran_judge, judge_skipped_reason = _run_judge_if_eligible(
                    ws,
                    units_data,
                    client,
                    renderer,
                    cfg,
                    st,
                    ignore_mismatch=ignore_mismatch,
                    eff_cancel=eff_cancel,
                    backup_cb=_backup_before_ai,
                    force_check=abstract_regenerated and pre_saved_full_ver is None,
                    defer_judge=eff_defer_judge,
                    defer_state=defer_full,
                )
                if ran_judge:
                    mutated_by_ai = True
                    ran_ai = True

            finalize_status(units_data, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
            st["current_step"] = None
            if pre_saved_full_ver is not None:
                ws.save_draft_version(
                    st,
                    source="ai:pipeline",
                    note=ai_ver_note,
                    replace_version=pre_saved_full_ver,
                )
            elif ran_ai or ws.differs_from_latest_version(st):
                ws.save_draft_version(st, source="ai:pipeline", note=ai_ver_note)
            ws.save_state(st)
            res_full: dict = {"skipped": False, "state": st}
            if defer_full["deferred"]:
                res_full["judge_deferred"] = True
            if judge_skipped_reason:
                res_full["judge_skipped_reason"] = judge_skipped_reason
                if (
                    judge_skipped_reason in (JUDGE_STOPPED_FLAG, JUDGE_REWRITE_STOPPED_FLAG)
                    or "(đã dừng thủ công)" in judge_skipped_reason
                ):
                    res_full["judge_cancelled"] = True
            return res_full
    except LLMCancelledError:
        interrupted_step = st.get("current_step")
        st["current_step"] = None
        st["error_message"] = None
        if interrupted_step == "judge":
            if JUDGE_REWRITE_STOPPED_FLAG not in (st.get("flags") or []):
                has_skip_flag = any(
                    str(f).startswith("Bỏ qua bước tự chấm G-Eval")
                    for f in (st.get("flags") or [])
                )
                if not had_prev_judge and not st.get("judge") and not has_skip_flag:
                    _add_flag(st, JUDGE_STOPPED_FLAG)
        if (
            not mutated_by_ai
            and not had_local_edits
            and not ws.differs_from_latest_version(st)
            and prev_status in (STATUS_APPROVED, STATUS_EXPORTED)
        ):
            st["status"] = prev_status
        elif (st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text"):
            u_cur = _refresh_units_budget(ws.load_units(), cfg, st=st, work_dir=ws.dir.parent)
            if u_cur:
                finalize_status(u_cur, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
            else:
                st["status"] = STATUS_PENDING
        else:
            st["status"] = STATUS_PENDING
        ws.save_state(st)
        return {"skipped": False, "cancelled": True, "state": st}
    except (DocxError, LLMError) as exc:
        failed_step = st.get("current_step")
        if isinstance(exc, LLMAllProxyLockedError) and exc.has_schedule:
            # Tạm nghỉ chờ tài khoản Proxy tự mở theo giờ hẹn: không đóng dấu lỗi đỏ lên file
            st["current_step"] = None
            st["error_message"] = None
            if (st.get("extract") or {}).get("text") and (st.get("abstract") or {}).get("text"):
                u_cur = _refresh_units_budget(ws.load_units(), cfg, st=st, work_dir=ws.dir.parent)
                if u_cur:
                    finalize_status(u_cur, st, cfg, ignore_mismatch=ignore_mismatch, work_dir=ws.dir.parent)
                else:
                    st["status"] = STATUS_PENDING
            else:
                st["status"] = STATUS_PENDING
            ws.save_state(st)
            res_locked: dict = {
                "skipped": False,
                "state": st,
                "error": str(exc),
                "all_proxy_locked": True,
                "proxy_lock_has_schedule": True,
                "proxy_unlock_in_s": float(getattr(exc, "unlock_in_s", 0.0) or 0.0),
                "proxy_unlock_at": str(getattr(exc, "unlock_at", "") or ""),
                "proxy_unlock_at_epoch": float(getattr(exc, "unlock_at_epoch", 0.0) or 0.0),
                "proxy_unlock_label": str(getattr(exc, "earliest_label", "") or ""),
            }
            if failed_step:
                res_locked["failed_step"] = failed_step
            return res_locked
        st["status"] = STATUS_PENDING if isinstance(exc, DocxError) else STATUS_ERROR
        st["current_step"] = None
        st["error_message"] = str(exc)
        _add_flag(st, str(exc))
        ws.save_state(st)
        res_err: dict = {"skipped": False, "state": st, "error": str(exc)}
        if failed_step:
            res_err["failed_step"] = failed_step
        if isinstance(exc, LLMAllModelsOutageError):
            res_err["all_models_outage"] = True
            res_err["outage_retry_after_s"] = float(getattr(exc, "retry_after_s", 0.0) or 0.0)
            res_err["outage_models"] = list(getattr(exc, "outage_models", []) or [])
        if isinstance(exc, LLMAllProxyLockedError):
            res_err["all_proxy_locked"] = True
            res_err["proxy_lock_has_schedule"] = False
        return res_err
    except Exception as exc:  # noqa: BLE001
        st["status"] = STATUS_ERROR
        st["current_step"] = None
        st["error_message"] = f"{type(exc).__name__}: {exc}"
        _add_flag(st, st["error_message"])
        ws.save_state(st)
        return {"skipped": False, "state": st, "error": st["error_message"]}
