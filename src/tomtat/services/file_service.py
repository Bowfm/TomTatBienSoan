"""FileService — Tầng nghiệp vụ xử lý, duyệt, lưu trữ và xuất file tài liệu."""
from __future__ import annotations

import copy
from pathlib import Path
import re
import shutil
import threading

from ..checks import (
    SUSPICIOUS_DECISION_INVALID,
    SUSPICIOUS_DECISION_PENDING,
    SUSPICIOUS_DECISION_VALID,
    evaluate_suspicious_rules,
    run_checks,
    sync_suspicious_state,
)
from ..config import Config
from ..docx_io import DocxError, fill_docx
from ..llm import DEFAULT_TIMEOUT_S, get_model_timeout_s
from ..llm.base import (
    _is_payload_qps_429,
    _is_regional_rpm_429,
    _is_transient_processing_429,
    _is_zero_quota_limit_token,
)
from ..memory import (
    backfill_memory_from_workspace,
    delete_suspicious_history_item,
    get_memory_compact_stats,
    get_memory_summary,
    load_memory,
    record_approved_sample,
    record_suspicious_feedback,
    reset_suspicious_calibration,
    set_suspicious_calibration_enabled,
    update_distilled_rules,
)
from ..models import FileState, UnitsData
from ..pipeline import Pipeline, _mark_stale_after, finalize_status, process_file, step_inspect, sync_manual_label_metadata
from ..prompts import DISTILL_RULES_SCHEMA, PromptRenderer
from ..report import _infer_model_from_logs, collect_rows, infer_step_models_from_logs, write_reports
from ..state import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_EXPORTED,
    STATUS_PENDING,
    FileWorkspace,
    _normalize_selections_sig,
    discover_docx_files,
    now_iso,
    read_json,
    write_json_atomic,
)
from ..textutil import count_words, nfc
from ..units import (
    assemble_extract,
    compute_budget,
    inspect_docx,
    normalize_selections,
    shift_selections_after_split,
    split_unit_in_data,
)
from .batch_service import resolve_files

_EXTRACT_STALE_PREFIX = "Bản trích chọn vừa được chỉnh sửa"
_EXTRACT_BASE_WORDS_RE = re.compile(r"(?::\s*(\d+)\s*→\s*\d+\s*từ|giữ nguyên\s+(\d+)\s*từ)")


def _extract_stale_base_words(prev_reason: str, fallback_words: int) -> int:
    """Lấy lại số từ trích chọn gốc trước đợt chỉnh sửa hiện tại để báo biến động cộng dồn chính xác."""
    if prev_reason.startswith(_EXTRACT_STALE_PREFIX):
        m = _EXTRACT_BASE_WORDS_RE.search(prev_reason)
        if m:
            raw = m.group(1) or m.group(2)
            if raw is not None:
                try:
                    return int(raw)
                except ValueError:
                    pass
    return fallback_words


def _format_manual_extract_stale_reason(base_words: int, new_words: int) -> str:
    """Tạo lý do gợi ý chỉnh sửa bản biên soạn khi người dùng tự thêm hoặc bớt bản trích chọn."""
    if base_words <= 0:
        return f"{_EXTRACT_STALE_PREFIX} ({new_words} từ)"
    diff = new_words - base_words
    if diff > 0:
        return f"{_EXTRACT_STALE_PREFIX} (thêm {diff} từ: {base_words} → {new_words} từ)"
    if diff < 0:
        return f"{_EXTRACT_STALE_PREFIX} (bớt {-diff} từ: {base_words} → {new_words} từ)"
    return f"{_EXTRACT_STALE_PREFIX} (thay đổi nội dung, giữ nguyên {new_words} từ)"


class FileService:
    """Service điều phối nghiệp vụ file docx dùng chung cho cả Web và CLI."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def resolve_files(self) -> dict[str, Path]:
        """Lấy bản đồ {stem: docx_path} cho tất cả các file trong hệ thống."""
        return resolve_files(self.cfg)

    def resolve_file(self, stem: str) -> Path:
        """Lấy nhanh đường dẫn file .docx của một stem cụ thể (ưu tiên kiểm tra trực tiếp O(1))."""
        if not stem or stem.startswith("~$"):
            raise FileNotFoundError(f"Không tìm thấy file '{stem}'.")
        direct = self.cfg.input_dir / f"{stem}.docx"
        if direct.is_file():
            return direct
        work_state = self.cfg.work_dir / stem / "state.json"
        if work_state.is_file():
            ws = FileWorkspace(self.cfg.work_dir, self.cfg.work_dir / stem / f"{stem}.docx")
            st = ws.load_state()
            src = Path(st.get("source_path") or direct)
            if src.is_file():
                return src
        files_map = self.resolve_files()
        if stem in files_map:
            return files_map[stem]
        raise FileNotFoundError(f"Không tìm thấy file '{stem}'.")

    def discover_files(self, target_dir: Path | None = None) -> list[Path]:
        """Tìm các file .docx trong thư mục chỉ định hoặc input_dir."""
        target = target_dir or self.cfg.input_dir
        return discover_docx_files(target)

    def get_workspace(self, docx_path_or_stem: str | Path) -> FileWorkspace:
        """Lấy FileWorkspace cho một file hoặc stem."""
        if isinstance(docx_path_or_stem, Path):
            return FileWorkspace(self.cfg.work_dir, docx_path_or_stem)
        try:
            path = self.resolve_file(str(docx_path_or_stem))
        except FileNotFoundError:
            path = self.cfg.input_dir / f"{docx_path_or_stem}.docx"
        return FileWorkspace(self.cfg.work_dir, path)

    def inspect_file(
        self,
        docx_path: Path,
        force: bool = False,
        reset: bool = False,
        *,
        sync_suspicious: bool = True,
        copy_units: bool = True,
    ) -> tuple[FileWorkspace, FileState, UnitsData | None]:
        """Kiểm tra và bóc tách các câu/đơn vị từ file .docx.

        - force: luôn chạy lại bước inspect.
        - reset: bỏ state cũ, bắt đầu từ state mặc định (dùng khi upload ghi đè).
        - sync_suspicious: có đồng bộ trạng thái nghi hủy ngay trong bước inspect hay không.
        - copy_units: deepcopy `units` từ cache RAM (đặt False ở luồng chỉ đọc như `get_file_detail`).
        """
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        st = ws.default_state() if reset else ws.load_state()
        units = None if (force or reset) else ws.load_units(copy_data=copy_units)
        if units is None and docx_path.exists():
            units = step_inspect(ws, self.cfg, st)
        elif units is not None and sync_suspicious:
            sync_suspicious_state(st, units, work_dir=self.cfg.work_dir)
        if units and "total_words" in (units.get("budget") or {}):
            new_budget = compute_budget(units["budget"]["total_words"], self.cfg)
            if copy_units:
                units["budget"] = new_budget
            else:
                units = {**units, "budget": new_budget}
        return ws, st, units

    def process(
        self,
        docx_path: Path,
        client,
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
        """Chạy pipeline AI cho một file docx."""
        pipeline = Pipeline(self.cfg, client)
        return pipeline.process(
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

    async def process_async(
        self,
        docx_path: Path,
        client,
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
        """Chạy pipeline AI bất đồng bộ (asyncio) cho một file docx."""
        pipeline = Pipeline(self.cfg, client)
        return await pipeline.process_async(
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

    @staticmethod
    def _apply_draft_fields(
        st: FileState,
        units_data: UnitsData | None,
        style: str,
        extract: str,
        abstract: str,
        selections: dict | None = None,
        custom_edited: bool | None = None,
        cfg: dict | None = None,
    ) -> None:
        style = nfc(style).strip()
        extract = nfc(extract)
        abstract = nfc(abstract)
        sync_manual_label_metadata(st, style, cfg)
        ext = st.setdefault("extract", {})
        if selections is not None:
            ext["selections"] = selections
        total = (units_data.get("budget") or {}).get("total_words", 0) if units_data else 0
        n_ext = count_words(extract)
        ext["text"] = extract
        ext["words"] = n_ext
        ext["compress"] = round(n_ext / total, 4) if total else 0.0
        if custom_edited is not None:
            ext["custom_edited"] = bool(custom_edited)
        ab = st.setdefault("abstract", {})
        ab["text"] = abstract
        ab["words"] = count_words(abstract)

    def save_draft(
        self,
        stem: str,
        style: str,
        extract: str,
        abstract: str,
        selections: dict | None = None,
        note: str = "",
        custom_edited: bool = False,
        *,
        create_version: bool = True,
        source: str = "user",
        dismiss_stale: bool = False,
    ) -> dict:
        """Lưu bản nháp hiện tại và (tùy chọn) ghi thêm một phiên bản lịch sử."""
        docx_path = self.resolve_file(stem)
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        st = ws.load_state()
        prev_style = nfc(str((st.get("label") or {}).get("value") or "")).strip()
        new_style = nfc(str(style or "")).strip()
        prev_ext = st.get("extract") or {}
        prev_ext_txt = nfc(str(prev_ext.get("text") or "")).strip()
        prev_ext_words = count_words(prev_ext_txt)
        prev_ab_txt = nfc(str((st.get("abstract") or {}).get("text") or "")).strip()
        prev_stale_reason = str(st.get("stale_reason") or "")
        is_label_stale = (
            prev_stale_reason.startswith("Nhãn phong cách đã thay đổi")
            or prev_stale_reason.startswith("Đã gán nhãn phong cách")
        )
        is_extract_stale = prev_stale_reason.startswith(_EXTRACT_STALE_PREFIX)

        latest_snap = ws.latest_draft_version()
        ref_snap = latest_snap if create_version else None
        ref_ext = copy.deepcopy((ref_snap or st).get("extract") or {})
        ref_ab = copy.deepcopy((ref_snap or st).get("abstract") or {})
        units_data = ws.load_units()
        if not units_data:
            units_data = step_inspect(ws, self.cfg, st)
        if units_data and "total_words" in (units_data.get("budget") or {}):
            units_data["budget"] = compute_budget(units_data["budget"]["total_words"], self.cfg)

        self._apply_draft_fields(
            st,
            units_data,
            style,
            extract,
            abstract,
            selections=selections,
            custom_edited=custom_edited,
            cfg=self.cfg,
        )
        chk = run_checks(
            units_data,
            st["label"]["value"],
            st["extract"]["text"],
            st["abstract"]["text"],
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        st["checks"] = chk.to_dict()
        sync_suspicious_state(st, units_data, work_dir=self.cfg.work_dir)
        if st["status"] not in (STATUS_APPROVED, STATUS_EXPORTED):
            st["status"] = STATUS_DRAFT if chk.ok else STATUS_PENDING

        new_ext_txt = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
        new_ext_words = count_words(new_ext_txt)
        new_ab_txt = nfc(str((st.get("abstract") or {}).get("text") or "")).strip()

        style_changed_now = bool(new_style and prev_style and new_style != prev_style)
        extract_changed_now = new_ext_txt != prev_ext_txt
        abstract_changed_now = new_ab_txt != prev_ab_txt

        latest_clean = bool(latest_snap is not None and not (latest_snap.get("stale_steps") or []))
        baseline_style = nfc(str(((latest_snap or {}).get("label") or {}).get("value") or "")).strip()
        baseline_ext = (latest_snap or {}).get("extract") or {}
        baseline_ext_txt = nfc(str(baseline_ext.get("text") or "")).strip()
        baseline_ext_words = count_words(baseline_ext_txt)

        if dismiss_stale:
            st["stale_steps"] = []
            st["stale_reason"] = None
        elif style_changed_now:
            if (
                latest_clean
                and new_style == baseline_style
                and is_label_stale
                and new_ext_txt == baseline_ext_txt
            ):
                st["stale_steps"] = []
                st["stale_reason"] = None
            elif (
                latest_clean
                and new_style == baseline_style
                and is_label_stale
                and new_ext_txt != baseline_ext_txt
            ):
                st["stale_steps"] = []
                if new_ext_txt:
                    _mark_stale_after(
                        st,
                        "extract",
                        reason=_format_manual_extract_stale_reason(baseline_ext_words, new_ext_words),
                    )
            else:
                _mark_stale_after(
                    st,
                    "label",
                    reason=f"Nhãn phong cách đã thay đổi từ '{prev_style}' sang '{new_style}'",
                )
        elif extract_changed_now:
            if (
                latest_clean
                and new_ext_txt == baseline_ext_txt
                and new_style == baseline_style
                and is_extract_stale
            ):
                st["stale_steps"] = []
                st["stale_reason"] = None
            elif not new_ext_txt:
                if is_extract_stale:
                    st["stale_steps"] = []
                    st["stale_reason"] = None
            elif is_label_stale and bool(st.get("stale_steps")) and not create_version:
                pass
            else:
                if prev_ext_words == 0 and not (st.get("stale_steps") or []) and latest_clean and baseline_ext_words > 0:
                    base_words = baseline_ext_words
                else:
                    base_words = _extract_stale_base_words(prev_stale_reason, prev_ext_words)
                _mark_stale_after(
                    st,
                    "extract",
                    reason=_format_manual_extract_stale_reason(base_words, new_ext_words),
                )

        if create_version and st.get("stale_steps"):
            stale = list(st.get("stale_steps") or [])
            cur_ext_txt = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
            ref_ext_txt = nfc(str(ref_ext.get("text") or "")).strip()
            cur_ext_sel = _normalize_selections_sig((st.get("extract") or {}).get("selections"))
            ref_ext_sel = _normalize_selections_sig(ref_ext.get("selections"))
            if (
                "extract" in stale
                and not style_changed_now
                and (cur_ext_txt != ref_ext_txt or cur_ext_sel != ref_ext_sel)
            ):
                stale.remove("extract")
            cur_ab_txt = nfc(str((st.get("abstract") or {}).get("text") or "")).strip()
            ref_ab_txt = nfc(str(ref_ab.get("text") or "")).strip()
            abstract_resolved = False
            if (
                "abstract" in stale
                and not (extract_changed_now and not abstract_changed_now)
                and cur_ab_txt != ref_ab_txt
            ):
                stale.remove("abstract")
                abstract_resolved = True
            st["stale_steps"] = stale
            if not stale:
                st["stale_reason"] = None
            elif abstract_resolved and stale == ["judge"]:
                st["stale_reason"] = "Bản biên soạn vừa được chỉnh sửa"

        if create_version:
            ver = ws.save_draft_version(
                st,
                source=source,
                note=nfc(note).strip() or "Lưu thủ công",
            )
            saved_new_version = True
        else:
            ver = int(st.get("current_version") or 0)
            saved_new_version = False

        ws.save_state(st)
        versions = ws.list_draft_versions()
        latest_after = versions[0] if versions else None
        prev_snap = ws.find_previous_version(st, versions=versions)
        return {
            "version": ver,
            "saved_new_version": saved_new_version,
            "has_unsaved_changes": ws.differs_from_latest_version(st, latest=latest_after),
            "previous_version": prev_snap.get("version") if prev_snap else None,
            "state": st,
            "versions": versions,
            "checks": chk.to_dict(),
        }

    def restore_draft(
        self,
        stem: str,
        version: int | None = None,
        *,
        current_draft: dict | None = None,
    ) -> dict:
        """Khôi phục một phiên bản nháp từ lịch sử (hoặc lùi về version trước nếu version=None)."""
        docx_path = self.resolve_file(stem)
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        st = ws.load_state()
        units_data = ws.load_units()
        if not units_data and docx_path.exists():
            units_data = step_inspect(ws, self.cfg, st)
        if units_data and "total_words" in (units_data.get("budget") or {}):
            units_data["budget"] = compute_budget(units_data["budget"]["total_words"], self.cfg)

        # Đồng bộ bản sửa tay mới nhất trên trình duyệt (nếu chưa kịp auto-save) để không mất khi rollback
        if isinstance(current_draft, dict):
            self._apply_draft_fields(
                st,
                units_data,
                style=str(current_draft.get("style", (st.get("label") or {}).get("value", ""))),
                extract=str(current_draft.get("extract", (st.get("extract") or {}).get("text", ""))),
                abstract=str(current_draft.get("abstract", (st.get("abstract") or {}).get("text", ""))),
                selections=current_draft.get("selections"),
                custom_edited=current_draft.get("custom_edited"),
                cfg=self.cfg,
            )

        if version is None:
            prev_snap = ws.find_previous_version(st)
            if not prev_snap:
                raise ValueError("Chưa có phiên bản trước đó để rollback.")
            target_ver = int(prev_snap["version"])
            snap = prev_snap
        else:
            target_ver = int(version)
            snap = ws.get_draft_version(target_ver)
            if not snap:
                raise ValueError(f"Không tìm thấy phiên bản v{target_ver:03d}.")

        # Bảo toàn các chỉnh sửa chưa tạo mốc version trước khi ghi đè state bằng bản khôi phục
        if ws.differs_from_latest_version(st):
            ws.save_draft_version(
                st,
                source="auto:before_restore",
                note=f"Tự động lưu trước khi rollback về v{target_ver:03d}",
            )

        defaults = ws.default_state()
        if "label" in snap and isinstance(snap["label"], dict):
            lb = copy.deepcopy(defaults["label"])
            lb.update(copy.deepcopy(snap["label"]))
            st["label"] = lb
        if "extract" in snap and isinstance(snap["extract"], dict):
            ex = copy.deepcopy(defaults["extract"])
            ex.update(copy.deepcopy(snap["extract"]))
            ex_text = nfc(ex.get("text") or "")
            ex["text"] = ex_text
            ex["words"] = count_words(ex_text)
            total_w = (units_data.get("budget") or {}).get("total_words", 0) if units_data else 0
            if total_w:
                ex["compress"] = round(ex["words"] / total_w, 4)
            st["extract"] = ex
        if "abstract" in snap and isinstance(snap["abstract"], dict):
            ab = copy.deepcopy(defaults["abstract"])
            ab.update(copy.deepcopy(snap["abstract"]))
            ab_text = nfc(ab.get("text") or "")
            ab["text"] = ab_text
            ab["words"] = count_words(ab_text)
            st["abstract"] = ab
        if "judge" in snap:
            st["judge"] = copy.deepcopy(snap["judge"])
        if "flags" in snap:
            st["flags"] = copy.deepcopy(snap.get("flags") or [])
        else:
            st["flags"] = [
                f for f in (st.get("flags") or [])
                if not str(f).startswith("Gọi Gemini thất bại")
                and not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
            ]
        # Rollback là chủ động khôi phục một snapshot lịch sử cụ thể; không kế thừa
        # cảnh báo tạm (stale_steps / stale_reason) từ thời điểm AI vừa chạy một bước đơn lẻ.
        st["stale_steps"] = []
        st["stale_reason"] = None
        st["error_message"] = None
        st["current_step"] = None
        sync_manual_label_metadata(st, (st.get("label") or {}).get("value", ""), self.cfg)
        if "model_used" in snap:
            st["model_used"] = snap.get("model_used") or ""
        else:
            st["model_used"] = (
                (st.get("abstract") or {}).get("model_used")
                or (st.get("extract") or {}).get("model_used")
                or (st.get("label") or {}).get("model_used")
                or ""
            )

        if units_data:
            finalize_status(units_data, st, self.cfg, ignore_mismatch=True, work_dir=self.cfg.work_dir)
            if st.get("status") not in (STATUS_APPROVED, STATUS_EXPORTED):
                st["output_path"] = None

        new_ver = ws.save_draft_version(
            st,
            source="restore",
            note=f"Khôi phục từ v{target_ver:03d}",
            restored_from=target_ver,
        )
        ws.save_state(st)
        versions = ws.list_draft_versions()
        prev_after = ws.find_previous_version(st, versions=versions)
        return {
            "version": new_ver,
            "restored_from": target_ver,
            "has_unsaved_changes": False,
            "previous_version": prev_after.get("version") if prev_after else None,
            "state": st,
            "versions": versions,
        }

    def approve_and_export(
        self,
        stem: str,
        style: str,
        extract: str,
        abstract: str,
        confirmed_warnings: bool = False,
        allow_overwrite: bool = True,
    ) -> dict:
        """Duyệt bài và xuất file docx vào thư mục output_dir."""
        docx_path = self.resolve_file(stem)
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        st = ws.load_state()
        units_data = ws.load_units() or step_inspect(ws, self.cfg, st)

        style = nfc(style).strip()
        extract = nfc(extract)
        abstract = nfc(abstract)

        if st.get("suspicious_decision") == SUSPICIOUS_DECISION_INVALID:
            return {
                "ok": False,
                "error": "File này đã được đánh dấu HỦY BÀI. Hãy bỏ đánh dấu hủy trước khi duyệt và ghi file .docx.",
                "checks": st.get("checks"),
            }

        self._apply_draft_fields(st, units_data, style, extract, abstract, cfg=self.cfg)
        chk = run_checks(
            units_data,
            style,
            extract,
            abstract,
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        st["checks"] = chk.to_dict()

        if not chk.ok:
            ws.save_state(st)
            return {
                "ok": False,
                "error": f"Còn {len(chk.errors)} LỖI cơ học, chưa thể duyệt và ghi file.",
                "checks": chk.to_dict(),
            }

        if chk.warnings and not confirmed_warnings:
            return {
                "ok": False,
                "need_confirm": True,
                "message": f"Bài làm không có lỗi nhưng còn {len(chk.warnings)} CẢNH BÁO. Bạn có chắc muốn duyệt và ghi file .docx?",
                "checks": chk.to_dict(),
            }

        out_path = self.cfg.output_dir / docx_path.name
        fill_info = fill_docx(
            docx_path,
            out_path,
            style,
            extract,
            abstract,
            protected_dirs=[self.cfg.input_dir],
            allow_overwrite_content=allow_overwrite,
        )

        st["status"] = STATUS_EXPORTED if out_path.exists() else STATUS_APPROVED
        st["output_path"] = str(out_path)
        st["stale_steps"] = []
        st["stale_reason"] = None
        latest_snap = ws.latest_draft_version()
        if latest_snap is not None and not ws.differs_from_latest_version(st):
            latest_ver = int(latest_snap["version"])
            ws.mark_version_approved(latest_ver, status=st["status"], checks=st["checks"])
            st["current_version"] = latest_ver
        else:
            ws.save_draft_version(
                st,
                source="approve",
                note="Đã duyệt và xuất .docx",
                approved=True,
            )
        ws.save_state(st)
        mem = record_approved_sample(self.cfg.work_dir, units_data, st, style, extract, abstract)
        versions = ws.list_draft_versions()
        prev_snap = ws.find_previous_version(st, versions=versions)
        return {
            "ok": True,
            "fill": fill_info,
            "state": st,
            "versions": versions,
            "has_unsaved_changes": False,
            "previous_version": prev_snap.get("version") if prev_snap else None,
            "learned_count": mem.get("total_approved_learned", 0),
        }

    def export_batch(
        self,
        targets: list[str] | list[Path] | None = None,
        include_drafts: bool = False,
    ) -> dict:
        """Xuất hàng loạt các file theo danh sách hoặc toàn bộ file đã duyệt."""
        known = self.resolve_files()
        if targets:
            selected = []
            for t in targets:
                stem = Path(t).stem
                if stem in known:
                    selected.append(known[stem])
                elif Path(t).exists():
                    selected.append(Path(t).resolve())
        else:
            selected = list(known.values())

        allowed_statuses = {STATUS_APPROVED, STATUS_EXPORTED}
        if include_drafts:
            allowed_statuses.add(STATUS_DRAFT)

        exported, skipped, failed = 0, 0, 0
        details: list[dict] = []
        for docx_path in selected:
            ws = FileWorkspace(self.cfg.work_dir, docx_path)
            st = ws.load_state()
            if not targets and st["status"] not in allowed_statuses:
                skipped += 1
                continue
            units_data = ws.load_units() or step_inspect(ws, self.cfg, st)
            style = (st.get("label") or {}).get("value", "")
            extract = (st.get("extract") or {}).get("text", "")
            abstract = (st.get("abstract") or {}).get("text", "")
            chk = run_checks(
                units_data,
                style,
                extract,
                abstract,
                self.cfg,
                suspicious_decision=st.get("suspicious_decision"),
                suspicious_note=st.get("suspicious_note"),
                work_dir=self.cfg.work_dir,
                exclude_stem=docx_path.stem,
            )
            if not chk.ok:
                failed += 1
                details.append({"file": docx_path.name, "status": "blocked", "errors": len(chk.errors)})
                continue
            out_path = self.cfg.output_dir / docx_path.name
            try:
                info = fill_docx(
                    docx_path,
                    out_path,
                    style,
                    extract,
                    abstract,
                    protected_dirs=[self.cfg.input_dir],
                    allow_overwrite_content=True,
                )
                st["status"] = STATUS_EXPORTED
                st["output_path"] = str(out_path)
                ws.save_state(st)
                exported += 1
                details.append({"file": docx_path.name, "status": "exported", "info": info})
            except DocxError as exc:
                failed += 1
                details.append({"file": docx_path.name, "status": "error", "error": str(exc)})

        return {
            "exported": exported,
            "skipped": skipped,
            "failed": failed,
            "details": details,
        }

    def delete_files(self, stems: list[str], mode: str = "selected") -> list[str]:
        """Xóa file khỏi input, output, và work."""
        files_map = self.resolve_files()
        if mode == "all":
            target_stems = list(files_map.keys())
        elif mode in ("pending", "approved"):
            target_stems = []
            for stem, src_path in files_map.items():
                ws = FileWorkspace(self.cfg.work_dir, src_path)
                st = ws.load_state()
                is_app = st["status"] in (STATUS_APPROVED, STATUS_EXPORTED)
                if (mode == "approved" and is_app) or (mode == "pending" and not is_app):
                    target_stems.append(stem)
        else:
            target_stems = [s for s in stems if s in files_map or (self.cfg.work_dir / s).exists()]

        deleted: list[str] = []
        for stem in target_stems:
            inp_file = self.cfg.input_dir / f"{stem}.docx"
            out_file = self.cfg.output_dir / f"{stem}.docx"
            work_sub = self.cfg.work_dir / stem
            if inp_file.exists():
                inp_file.unlink(missing_ok=True)
            if out_file.exists():
                out_file.unlink(missing_ok=True)
            if work_sub.exists() and work_sub.is_dir():
                shutil.rmtree(work_sub, ignore_errors=True)
            deleted.append(f"{stem}.docx")

        return deleted

    def get_status_rows(self) -> list[dict]:
        """Thu thập danh sách trạng thái chi tiết của tất cả các file."""
        return collect_rows(self.cfg)

    def get_learned_count(self) -> int:
        """Lấy tổng số mẫu bài đã duyệt được hệ thống tự học."""
        return int(get_memory_compact_stats(self.cfg.work_dir).get("total_approved_learned", 0))

    def get_memory_compact_stats(self) -> dict:
        """Lấy thống kê gọn của bộ nhớ tự học cho `/api/files`."""
        return get_memory_compact_stats(self.cfg.work_dir)

    def get_memory_info(self) -> dict:
        """Lấy thông tin đầy đủ của bộ nhớ tự học cho modal quản lý."""
        return get_memory_summary(self.cfg.work_dir)

    def backfill_memory(self) -> dict:
        """Quét `work/` nạp các bài đã duyệt và file nghi hủy trước đó vào kho tìm kiếm."""
        return backfill_memory_from_workspace(self.cfg.work_dir)

    def save_distilled_rules(self, payload: dict) -> dict:
        """Lưu chỉnh sửa thủ công hoặc bật/tắt Sổ tay quy tắc."""
        summary = update_distilled_rules(
            self.cfg.work_dir,
            enabled=payload.get("enabled") if "enabled" in payload else None,
            label_rules=payload.get("label_rules") if "label_rules" in payload else None,
            abstract_rules=payload.get("abstract_rules") if "abstract_rules" in payload else None,
            style_rules=payload.get("style_rules") if "style_rules" in payload else None,
            summary=payload.get("summary") if "summary" in payload else None,
        )
        return {"ok": True, "summary": summary}

    def distill_rules_with_ai(self, client) -> dict:
        """Chạy bước `distill_rules` (khóa cứng trên Flash-Lite) để đúc kết Sổ tay quy tắc."""
        mem = load_memory(self.cfg.work_dir)
        corrs = list(mem.get("label_corrections") or [])[:40]
        hist = list(mem.get("approved_history") or [])
        edited_first = [h for h in hist if h.get("abstract_edited") or h.get("edits_note")]
        others = [h for h in hist if not (h.get("abstract_edited") or h.get("edits_note"))]
        abs_samples = (edited_first[:15] + others[:10])[:20]

        if not corrs and not abs_samples:
            raise ValueError(
                "Chưa có bài duyệt hoặc ca sửa nhãn nào trong kho lịch sử để đúc kết quy tắc. "
                "Hãy duyệt bài hoặc bấm 'Quét nạp lịch sử từ work/' trước."
            )

        renderer = PromptRenderer(self.cfg.prompts_dir)
        prompt = renderer.render(
            "distill_rules.md",
            label_corrections=corrs,
            edited_abstracts=abs_samples,
            existing_rules=mem.get("distilled_rules") or {},
        )
        log_dir = self.cfg.work_dir / "_memory_logs"
        res = client.generate_json(
            "distill_rules",
            renderer.system(),
            prompt,
            DISTILL_RULES_SCHEMA,
            log_dir=log_dir,
            attempt=1,
            context={"label_corrections": corrs, "edited_abstracts": abs_samples},
        )
        out = res.data or {}
        summary = update_distilled_rules(
            self.cfg.work_dir,
            enabled=True,
            label_rules=out.get("label_rules") or [],
            abstract_rules=out.get("abstract_rules") or [],
            style_rules=out.get("style_rules") if isinstance(out.get("style_rules"), dict) else None,
            summary=out.get("summary") or "",
            model_used=res.model or "",
            source_approved_count=int(mem.get("total_approved_learned") or len(hist)),
            source_corrections_count=len(mem.get("label_corrections") or []),
        )
        return {
            "ok": True,
            "model_used": res.model or "",
            "duration_s": round(float(res.duration_s or 0.0), 2),
            "summary": summary,
        }

    def delete_suspicious_learned_item(self, stem: str) -> dict:
        return delete_suspicious_history_item(self.cfg.work_dir, stem)

    def reset_suspicious_learning_calibration(self) -> dict:
        return reset_suspicious_calibration(self.cfg.work_dir)

    def set_suspicious_learning_calibration_enabled(self, enabled: bool) -> dict:
        return set_suspicious_calibration_enabled(self.cfg.work_dir, enabled)

    def get_file_detail(self, stem: str) -> dict:
        """Lấy chi tiết state, units (kèm kiểm tra cơ học mới nhất) và danh sách phiên bản của một file."""
        docx_path = self.resolve_file(stem)
        ws, st, units_data = self.inspect_file(docx_path, sync_suspicious=False, copy_units=False)
        sync_manual_label_metadata(st, (st.get("label") or {}).get("value", ""), self.cfg)
        if units_data:
            chk = run_checks(
                units_data,
                st.get("label", {}).get("value", ""),
                st.get("extract", {}).get("text", ""),
                st.get("abstract", {}).get("text", ""),
                self.cfg,
                suspicious_decision=st.get("suspicious_decision"),
                suspicious_note=st.get("suspicious_note"),
                work_dir=self.cfg.work_dir,
                exclude_stem=stem,
            )
            st["checks"] = chk.to_dict()
        sync_suspicious_state(st, units_data, work_dir=self.cfg.work_dir)
        step_models = infer_step_models_from_logs(ws, st)
        for step_name, m_name in step_models.items():
            if step_name == "label" and isinstance(st.get("label"), dict) and st["label"].get("manual_edited"):
                continue
            if isinstance(st.get(step_name), dict) and not st[step_name].get("model_used"):
                st[step_name]["model_used"] = m_name
        if not st.get("model_used"):
            inferred = _infer_model_from_logs(ws, st)
            if inferred:
                st["model_used"] = inferred
        versions = ws.list_draft_versions()
        latest_snap = versions[0] if versions else None
        prev_snap = ws.find_previous_version(st, versions=versions)
        return {
            "state": st,
            "units": units_data,
            "versions": versions,
            "has_unsaved_changes": ws.differs_from_latest_version(st, latest=latest_snap),
            "previous_version": prev_snap.get("version") if prev_snap else None,
        }

    def get_file_versions(self, stem: str) -> dict:
        """Lấy danh sách phiên bản lịch sử và gợi ý rollback của một file."""
        docx_path = self.resolve_file(stem)
        ws = FileWorkspace(self.cfg.work_dir, docx_path)
        st = ws.load_state()
        versions = ws.list_draft_versions()
        latest_snap = versions[0] if versions else None
        prev_snap = ws.find_previous_version(st, versions=versions)
        return {
            "stem": stem,
            "file": st.get("file") or f"{stem}.docx",
            "current_version": int(st.get("current_version") or 0),
            "has_unsaved_changes": ws.differs_from_latest_version(st, latest=latest_snap),
            "previous_version": prev_snap.get("version") if prev_snap else None,
            "versions": versions,
        }

    def set_suspicious_decision(self, stem: str, decision: str, *, note: str = "") -> dict:
        """Ghi nhận quyết định của người dùng với file nghi hủy hoặc đánh dấu hủy thủ công ('valid', 'invalid', hoặc '')."""
        raw = nfc(str(decision or "")).strip().lower()
        if raw in ("", "reset", "pending"):
            clean_dec = SUSPICIOUS_DECISION_PENDING
        elif raw in (SUSPICIOUS_DECISION_VALID, SUSPICIOUS_DECISION_INVALID):
            clean_dec = raw
        else:
            raise ValueError(
                f"Quyết định không hợp lệ: {decision!r}. Chỉ nhận 'valid', 'invalid' hoặc ''."
            )

        clean_note = nfc(str(note or "")).strip()[:240]
        docx_path = self.resolve_file(stem)
        ws, st, units_data = self.inspect_file(docx_path)
        rule_hits = [h["rule_id"] for h in evaluate_suspicious_rules(units_data)] if units_data else []
        sync_suspicious_state(st, units_data, work_dir=self.cfg.work_dir)
        st["suspicious_decision"] = clean_dec
        st["suspicious_decided_at"] = now_iso() if clean_dec else None
        if clean_dec == SUSPICIOUS_DECISION_INVALID:
            st["suspicious_note"] = clean_note
            if st.get("status") in (STATUS_APPROVED, STATUS_EXPORTED):
                st["status"] = STATUS_PENDING
                st["output_path"] = None
        else:
            st["suspicious_note"] = ""

        # Ghi nhận vào bộ nhớ tự học nghi hủy (hoặc gỡ bỏ nếu người dùng hoàn tác về '')
        record_suspicious_feedback(
            self.cfg.work_dir,
            units_data,
            st,
            clean_dec,
            user_reason=st.get("suspicious_note", ""),
            triggered_rules=rule_hits,
        )

        susp_info = sync_suspicious_state(st, units_data, work_dir=self.cfg.work_dir)
        if units_data:
            chk = run_checks(
                units_data,
                (st.get("label") or {}).get("value", ""),
                (st.get("extract") or {}).get("text", ""),
                (st.get("abstract") or {}).get("text", ""),
                self.cfg,
                suspicious_decision=st.get("suspicious_decision"),
                suspicious_note=st.get("suspicious_note"),
                work_dir=self.cfg.work_dir,
                exclude_stem=stem,
            )
            st["checks"] = chk.to_dict()
        ws.save_state(st)
        detail = self.get_file_detail(stem)
        return {
            "ok": True,
            "stem": stem,
            "suspicious_decision": detail["state"].get("suspicious_decision", ""),
            "suspicious_note": detail["state"].get("suspicious_note", ""),
            "is_suspicious": susp_info["is_suspicious"],
            "manual_discard": bool(susp_info.get("manual_discard", False)),
            "suspicious_reasons": susp_info["suspicious_reasons"],
            "state": detail["state"],
            "units": detail["units"],
            "versions": detail["versions"],
            "memory_stats": get_memory_compact_stats(self.cfg.work_dir),
        }

    def cleanup_orphaned_running_states(
        self,
        *,
        active_stems: set[str] | list[str] | None = None,
        server_started_epoch: float | None = None,
    ) -> dict:
        """Dọn dẹp trạng thái `current_step` và các bản ghi log `in_progress=True` bị mồ côi
        từ phiên web server cũ (ví dụ khi chạy `khoi_dong.bat` mở server mới đè lên server cũ đang chạy AI)."""
        import time

        active_set = set(active_stems or ())
        now_ts = time.time()
        cleaned_states: list[str] = []
        cleaned_logs: list[str] = []

        if not self.cfg.work_dir.exists():
            return {"cleaned_states": cleaned_states, "cleaned_logs": cleaned_logs}

        for d in sorted(self.cfg.work_dir.iterdir()):
            if not d.is_dir():
                continue
            stem = d.name
            is_active = stem in active_set

            state_path = d / "state.json"
            if not is_active and state_path.exists():
                st = read_json(state_path)
                if isinstance(st, dict) and st.get("current_step"):
                    st["current_step"] = None
                    try:
                        write_json_atomic(state_path, st)
                        cleaned_states.append(stem)
                    except Exception:  # noqa: BLE001
                        pass

            logs_dir = d / "logs"
            if not logs_dir.exists():
                continue
            log_files = [
                lp for lp in sorted(logs_dir.glob("*.json"))
                if not lp.name.startswith(".") and not lp.name.endswith(".tmp")
            ]
            for lp in log_files[-10:]:
                rec = read_json(lp)
                if not isinstance(rec, dict) or not rec.get("in_progress"):
                    continue
                try:
                    started_epoch = float(rec.get("started_epoch") or 0.0)
                except (TypeError, ValueError):
                    started_epoch = 0.0
                started_before_server = (
                    server_started_epoch is not None
                    and (started_epoch <= 0 or started_epoch < server_started_epoch)
                )
                if started_before_server or not is_active:
                    elapsed = round(max(0.0, now_ts - started_epoch), 1) if started_epoch > 0 else 0.0
                    rec["in_progress"] = False
                    rec["phase"] = "done"
                    if str(rec.get("status") or "") in ("", "running", "waiting", "in_progress", "queued"):
                        rec["status"] = "error"
                    if not rec.get("duration_s"):
                        rec["duration_s"] = elapsed
                    if not rec.get("error"):
                        rec["error"] = "Quá thời gian chờ hoặc tiến trình cũ đã kết thúc"
                    try:
                        write_json_atomic(lp, rec)
                        cleaned_logs.append(f"{stem}/{lp.name}")
                    except Exception:  # noqa: BLE001
                        pass

        return {"cleaned_states": cleaned_states, "cleaned_logs": cleaned_logs}

    def get_file_logs(
        self,
        stem: str,
        limit: int = 60,
        *,
        is_running: bool = False,
        server_started_epoch: float | None = None,
    ) -> dict:
        """Đọc danh sách log các lần gọi Gemini của một file (hỗ trợ theo dõi thời gian thực)."""
        import time

        ws = self.get_workspace(stem)
        st = ws.load_state()
        items = []
        now_ts = time.time()
        if ws.logs_dir.exists():
            all_files = [
                lp for lp in sorted(ws.logs_dir.glob("*.json"))
                if not lp.name.startswith(".") and not lp.name.endswith(".tmp")
            ]
            # Duyệt theo thứ tự thời gian tăng dần để tự động suy luận số thứ tự retry (net_try)
            # chính xác cho cả các file log cũ chưa lưu trường net_try.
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
                            model_name = str(d.get("model") or "")
                            logged_timeout = d.get("timeout_s")
                            try:
                                if (
                                    isinstance(logged_timeout, (int, float))
                                    and not isinstance(logged_timeout, bool)
                                    and float(logged_timeout) > 0
                                ):
                                    model_timeout = float(logged_timeout)
                                else:
                                    cfg_timeout = get_model_timeout_s(model_name, self.cfg) if model_name else None
                                    if cfg_timeout is not None:
                                        model_timeout = cfg_timeout
                                    else:
                                        model_timeout = (
                                            DEFAULT_TIMEOUT_S.get(model_name, 180.0) if model_name else 180.0
                                        )
                            except (TypeError, ValueError):
                                model_timeout = DEFAULT_TIMEOUT_S.get(model_name, 180.0) if model_name else 180.0
                            wait_s_val = float(d.get("wait_s") or 0.0)
                            # Ngưỡng phát hiện log treo phải lớn hơn timeout thực tế của model (+30s đệm)
                            # cộng thời gian chờ giãn cách RPM để tránh báo lỗi giả khi API vẫn đang chạy;
                            # nếu log có từ trước khi server hiện tại khởi động hoặc file hiện không nằm trong
                            # danh sách luồng đang chạy của server -> chắc chắn tiến trình cũ đã kết thúc.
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
                    ):
                        from ..llm.openai_compat import _is_canned_refusal
                        if _is_canned_refusal(resp_str):
                            refusal_detected = True
                            if act_str == "retry_invalid_json":
                                act_str = "retry_refusal"
                            elif act_str in ("invalid_json", ""):
                                act_str = "refusal"
                    rate_limit_kind = str(d.get("rate_limit_kind") or "")
                    if not rate_limit_kind:
                        if act_str == "mark_exhausted_rpd" and _is_regional_rpm_429(err_low) and _is_zero_quota_limit_token(err_low):
                            rate_limit_kind = "zero_quota_regional"
                        elif act_str == "cooldown_regional_rpm" or _is_regional_rpm_429(err_low):
                            rate_limit_kind = "regional_rpm"
                        elif act_str == "backoff_payload_qps" or _is_payload_qps_429(err_low):
                            rate_limit_kind = "payload_qps"
                        elif act_str in ("cooldown_bg_overload", "next_key_bg_overload") or _is_transient_processing_429(err_low):
                            rate_limit_kind = "bg_processing_429"
                        elif act_str == "mark_exhausted_rpd" or (
                            "429" in err_low
                            and any(t in err_low for t in ("per day", "requests per day", "requestsperday", "daily", "rpd"))
                        ):
                            rate_limit_kind = "daily_rpd"
                        elif (
                            act_str in ("cooldown_rpm", "cooldown_429_strike", "cooldown_project_quota")
                            or "429" in err_low
                            or "resource_exhausted" in err_low
                        ):
                            rate_limit_kind = "rpm"
                    effort_str = str(d.get("reasoning_effort") or "").strip().lower()
                    reasoning_str = str(d.get("reasoning_text") or "")
                    missing_reasoning = bool(d.get("missing_reasoning", False))
                    missing_reasoning_warning = str(d.get("missing_reasoning_warning") or "")
                    # Suy luận ngược cho các file log Proxy Web cũ đã ghi trước khi có cờ missing_reasoning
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

    def check_content(self, stem: str, style: str, extract: str, abstract: str) -> dict:
        """Kiểm tra cơ học tức thì cho nội dung nhãn / trích chọn / biên soạn của một file."""
        docx_path = self.resolve_file(stem)
        ws = self.get_workspace(docx_path)
        st = ws.load_state()
        units_data = ws.load_units()
        if not units_data:
            raise ValueError("File chưa được inspect.")
        if "total_words" in (units_data.get("budget") or {}):
            units_data["budget"] = compute_budget(units_data["budget"]["total_words"], self.cfg)
        chk = run_checks(
            units_data,
            style,
            extract,
            abstract,
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        return {"checks": chk.to_dict()}

    def assemble_extract_from_selections(
        self, stem: str, selections: dict, style: str = "", abstract: str = ""
    ) -> dict:
        """Ghép bản trích chọn từ danh sách ID đơn vị được chọn và chạy kiểm tra cơ học."""
        docx_path = self.resolve_file(stem)
        ws = self.get_workspace(docx_path)
        st = ws.load_state()
        units_data = ws.load_units()
        if not units_data:
            raise ValueError("File chưa được inspect.")
        if "total_words" in (units_data.get("budget") or {}):
            units_data["budget"] = compute_budget(units_data["budget"]["total_words"], self.cfg)
        sel_clean, id_errors = normalize_selections(units_data, selections)
        text, per_doc_words = assemble_extract(units_data, sel_clean)
        chk = run_checks(
            units_data,
            style,
            text,
            abstract,
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        return {
            "extract": text,
            "selections": {str(k): v for k, v in sel_clean.items()},
            "per_doc_words": {str(k): v for k, v in per_doc_words.items()},
            "id_errors": id_errors,
            "checks": chk.to_dict(),
        }

    def split_unit(self, stem: str, doc_n: int, unit_id: int, split_pos: int) -> dict:
        """Tách thủ công 1 đơn vị câu thành 2 câu trong `units.json`, dịch chuyển `selections` và kiểm tra lại."""
        docx_path = self.resolve_file(stem)
        ws = self.get_workspace(docx_path)
        st = ws.load_state()
        units_data = ws.load_units()
        if not units_data:
            if docx_path.exists():
                units_data = step_inspect(ws, self.cfg, st)
            else:
                raise ValueError("File chưa được inspect.")

        new_units, new_pair = split_unit_in_data(units_data, int(doc_n), int(unit_id), int(split_pos), self.cfg)
        ws.save_units(new_units)

        ext = st.setdefault("extract", {})
        ext["selections"] = shift_selections_after_split(ext.get("selections"), int(doc_n), int(unit_id))
        total = int((new_units.get("budget") or {}).get("total_words") or 0)
        ext_text = str(ext.get("text") or "")
        ext["words"] = count_words(ext_text)
        ext["compress"] = round(ext["words"] / total, 4) if total else 0.0

        chk = run_checks(
            new_units,
            (st.get("label") or {}).get("value", ""),
            ext_text,
            (st.get("abstract") or {}).get("text", ""),
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        st["checks"] = chk.to_dict()
        sync_suspicious_state(st, new_units, work_dir=self.cfg.work_dir)
        ws.save_state(st)
        return {
            "ok": True,
            "doc": int(doc_n),
            "new_unit_ids": list(new_pair),
            "state": st,
            "units": new_units,
            "checks": st["checks"],
        }

    def resplit_units_from_docx(self, stem: str) -> dict:
        """Chạy lại bộ tách câu từ file `.docx` gốc và tự động ánh xạ lại `selections` mà vẫn giữ nguyên bản nháp."""
        docx_path = self.resolve_file(stem)
        if not docx_path.exists():
            raise FileNotFoundError(f"Không tìm thấy file gốc '{docx_path.name}'.")
        ws = self.get_workspace(docx_path)
        st = ws.load_state()
        old_units = ws.load_units()
        old_count = sum(len(d.get("units") or []) for d in (old_units or {}).get("docs") or [])

        new_units = inspect_docx(docx_path, self.cfg)
        new_count = sum(len(d.get("units") or []) for d in (new_units or {}).get("docs") or [])
        ws.save_units(new_units)

        ext = st.setdefault("extract", {})
        ext_text = str(ext.get("text") or "")
        style = (st.get("label") or {}).get("value", "")
        abstract_text = (st.get("abstract") or {}).get("text", "")

        chk = run_checks(
            new_units,
            style,
            ext_text,
            abstract_text,
            self.cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=self.cfg.work_dir,
            exclude_stem=stem,
        )
        if ext_text.strip():
            remapped: dict[str, list[int]] = {}
            for item in chk.matched_units:
                dn_key = str(int(item["doc"]))
                remapped.setdefault(dn_key, []).append(int(item["id"]))
            for k in remapped:
                remapped[k] = sorted(set(remapped[k]))
            ext["selections"] = remapped
            total = int((new_units.get("budget") or {}).get("total_words") or 0)
            ext["words"] = count_words(ext_text)
            ext["compress"] = round(ext["words"] / total, 4) if total else 0.0

        st["checks"] = chk.to_dict()
        sync_suspicious_state(st, new_units, work_dir=self.cfg.work_dir)
        ws.save_state(st)
        return {
            "ok": True,
            "old_unit_count": old_count,
            "new_unit_count": new_count,
            "state": st,
            "units": new_units,
            "checks": st["checks"],
        }

    def write_reports(self, out_xlsx: Path | None = None) -> tuple[Path, Path]:
        """Ghi báo cáo Excel và CSV."""
        return write_reports(self.cfg, out_xlsx=out_xlsx)
