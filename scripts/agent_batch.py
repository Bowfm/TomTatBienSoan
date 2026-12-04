"""Công cụ điều phối xử lý hàng loạt trực tiếp qua Agent (Zero-API, tối ưu quota).

Quy trình 3 lệnh:
  1. prepare: Quét input/, chạy inspect cục bộ, lọc file nghi hủy và chia lô theo ngân sách từ.
  2. apply:   Kiểm chứng cơ học (run_checks), tự bổ sung đề mục còn thiếu và lưu nháp vào work/.
  3. status:  Báo cáo nhanh tiến độ toàn bộ workspace và các lô đang mở.

Ví dụ:
  .venv\\Scripts\\python.exe scripts\\agent_batch.py prepare --mode pending
  .venv\\Scripts\\python.exe scripts\\agent_batch.py apply work\\_agent_batches\\batch_01_out.json
  .venv\\Scripts\\python.exe scripts\\agent_batch.py status
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tomtat import STYLES
from tomtat.checks import (
    SUSPICIOUS_DECISION_INVALID,
    clean_abstract_text,
    resolve_suspicious_status,
    run_checks,
)
from tomtat.config import Config, load_config
from tomtat.pipeline import step_inspect
from tomtat.pipeline.stale import LABEL_REVIEW_FLAG, _add_flag, _remove_flag
from tomtat.report import collect_rows
from tomtat.services.file_service import FileService
from tomtat.state import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_ERROR,
    STATUS_EXPORTED,
    STATUS_PENDING,
    FileWorkspace,
    now_iso,
    read_json,
    write_json_atomic,
)
from tomtat.textutil import configure as configure_textutil, nfc
from tomtat.units import (
    abstract_targets,
    assemble_extract,
    compute_budget,
    detect_doc_numbered_sequences,
    detect_doc_section_headings,
    ensure_excerpt_terminal_punctuation,
    ensure_extract_headings,
    normalize_excerpts,
    normalize_selections,
)

DEFAULT_BATCH_SUBDIR = "_agent_batches"


def _setup_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def _natural_key(s: str) -> list[int | str]:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(s))]


def _compact_doc_packet(stem: str, un: dict, st: dict) -> str:
    """Biên soạn gói văn bản siêu gọn cho Agent (giảm ~50% token so với dump JSON thô)."""
    b = un["budget"]
    docs = un.get("docs") or []
    kind = un.get("kind") or ("M" if len(docs) > 1 else "S")
    lines: list[str] = [
        f"==================== FILE: {stem} ({kind}, {len(docs)} VB, {b['total_words']} từ) ====================",
        (
            f"Budget trích chọn: mục tiêu {b['extract_target_low']}-{b['extract_target_high']} từ "
            f"(lý tưởng ~{b['extract_target_mid']} từ; cứng {b['extract_min']}-{b['extract_max']} từ). "
            "Biên soạn: B/T mục tiêu 48%-60% (cứng <= 70%)."
        ),
    ]
    query = nfc(str(un.get("query") or "")).strip()
    if query:
        lines.append(f"Query: {query}")

    cur_lb = (st.get("label") or {}).get("value") or ""
    cur_chk = st.get("checks") or {}
    cur_issues = [
        f"[{it.get('level')}] {it.get('code')}: {it.get('message')}"
        for it in (cur_chk.get("issues") or [])
        if it.get("level") in ("error", "warning")
    ]
    if cur_lb or cur_issues:
        lines.append(
            f"Trạng thái hiện tại: {st.get('status')} | nhãn={cur_lb or '(trống)'} | "
            f"ext={(st.get('extract') or {}).get('words') or 0}w | abs={(st.get('abstract') or {}).get('words') or 0}w"
        )
        for msg in cur_issues[:6]:
            lines.append(f"  ! {msg}")

    for d in docs:
        units = d.get("units") or []
        h_ids, _, _ = detect_doc_section_headings(units)
        seqs = detect_doc_numbered_sequences(units)
        seq_summary = ""
        if seqs:
            seq_parts = [",".join(it["label"] for it in seq) for seq in seqs[:4]]
            seq_summary = f" | seqs=[{'; '.join(seq_parts)}]"
        lines.append(
            f"--- VB {d['n']} ({d['words']} từ, {len(units)} câu, headings={sorted(h_ids)}{seq_summary}) ---"
        )
        for u in units:
            uid = int(u["id"])
            h_tag = "[H] " if uid in h_ids else ""
            lines.append(f"[{uid}] ({u['words']}w) {h_tag}{u['text']}")
    lines.append("")
    return "\n".join(lines)


def _should_select_file(st: dict, mode: str) -> bool:
    status = st.get("status") or STATUS_PENDING
    if status in (STATUS_EXPORTED, STATUS_APPROVED):
        return False
    if mode == "pending":
        return status in (STATUS_PENDING, STATUS_ERROR)
    if mode == "fix-warnings":
        chk = st.get("checks") or {}
        return status == STATUS_DRAFT and (
            int(chk.get("n_errors") or 0) > 0 or int(chk.get("n_warnings") or 0) > 0
        )
    if mode == "all-todo":
        return True
    raise ValueError(f"Chế độ mode không hợp lệ: {mode}")


def prepare_batches(
    cfg: Config,
    *,
    mode: str = "pending",
    max_words: int = 14000,
    max_files: int = 10,
    include_suspicious: bool = False,
    stems: list[str] | None = None,
    out_dir: Path | None = None,
) -> dict:
    """Quét input/, chạy inspect cục bộ cho file mới và chia thành các lô cân bằng số từ."""
    sc = cfg.get("sentence_split", {})
    configure_textutil(sc.get("abbreviations"), sc.get("heading_words"))

    svc = FileService(cfg)
    files_map = svc.resolve_files()
    if stems:
        wanted = {Path(s).stem for s in stems}
        target_stems = sorted((s for s in files_map if s in wanted), key=_natural_key)
    else:
        target_stems = sorted(files_map.keys(), key=_natural_key)

    batch_dir = Path(out_dir) if out_dir else (cfg.work_dir / DEFAULT_BATCH_SUBDIR)
    batch_dir.mkdir(parents=True, exist_ok=True)
    # Dọn các packet cũ để manifest luôn phản ánh đúng lần prepare hiện tại
    for old_txt in batch_dir.glob("batch_*.txt"):
        old_txt.unlink(missing_ok=True)

    ready_items: list[tuple[str, int, str]] = []
    suspicious_skipped: list[dict] = []
    discarded_skipped: list[str] = []
    exported_skipped: list[str] = []
    inspect_errors: list[dict] = []

    for stem in target_stems:
        docx_path = files_map[stem]
        ws = FileWorkspace(cfg.work_dir, docx_path)
        st = ws.load_state()
        if st.get("suspicious_decision") == SUSPICIOUS_DECISION_INVALID:
            discarded_skipped.append(stem)
            continue
        if not stems and not _should_select_file(st, mode):
            if st.get("status") in (STATUS_EXPORTED, STATUS_APPROVED):
                exported_skipped.append(stem)
            continue

        un = ws.load_units()
        if un is None:
            try:
                un = step_inspect(ws, cfg, st)
            except Exception as exc:  # noqa: BLE001
                inspect_errors.append({"stem": stem, "error": str(exc)})
                continue
        un["budget"] = compute_budget(un["budget"]["total_words"], cfg)

        susp = resolve_suspicious_status(st, un, work_dir=cfg.work_dir)
        if susp["needs_review"] and not include_suspicious:
            suspicious_skipped.append({
                "stem": stem,
                "reasons": list(susp["suspicious_reasons"]),
            })
            continue

        total_w = int(un["budget"]["total_words"])
        packet = _compact_doc_packet(stem, un, st)
        ready_items.append((stem, total_w, packet))

    # Gom lô theo ngân sách từ (max_words) và trần số file (max_files)
    chunks: list[list[tuple[str, int, str]]] = []
    cur_chunk: list[tuple[str, int, str]] = []
    cur_words = 0
    for item in ready_items:
        _, w, _ = item
        if cur_chunk and (len(cur_chunk) >= max_files or (cur_words + w > max_words)):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_words = 0
        cur_chunk.append(item)
        cur_words += w
    if cur_chunk:
        chunks.append(cur_chunk)

    batches_meta: list[dict] = []
    for idx, chunk in enumerate(chunks, start=1):
        bid = f"batch_{idx:02d}"
        pkt_path = batch_dir / f"{bid}.txt"
        out_hint = batch_dir / f"{bid}_out.json"
        header = (
            f"# {bid.upper()} | {len(chunk)} files | {sum(w for _, w, _ in chunk)} words\n"
            f"# Xuất kết quả JSON vào: {out_hint}\n\n"
        )
        pkt_path.write_text(header + "\n".join(p for _, _, p in chunk), encoding="utf-8")
        batches_meta.append({
            "batch_id": bid,
            "packet_path": str(pkt_path),
            "output_json_hint": str(out_hint),
            "file_count": len(chunk),
            "total_words": sum(w for _, w, _ in chunk),
            "stems": [s for s, _, _ in chunk],
        })

    manifest = {
        "created_at": now_iso(),
        "mode": mode,
        "max_words": max_words,
        "max_files": max_files,
        "ready_files": len(ready_items),
        "batch_count": len(batches_meta),
        "batches": batches_meta,
        "suspicious_skipped": suspicious_skipped,
        "discarded_skipped": discarded_skipped,
        "exported_skipped_count": len(exported_skipped),
        "inspect_errors": inspect_errors,
    }
    write_json_atomic(batch_dir / "manifest.json", manifest)
    return manifest


def _clean_api_error_flags(flags: list | None) -> list[str]:
    return [
        f for f in (flags or [])
        if not str(f).startswith("Gọi Gemini thất bại")
        and not str(f).startswith("Gọi Gemini tạm nghỉ")
        and not str(f).startswith("Bỏ qua bước tự chấm G-Eval")
        and not str(f).startswith("Thiếu suy luận (Thinking) ở bước")
    ]


def apply_results(
    cfg: Config,
    payload: dict[str, dict],
    *,
    dry_run: bool = False,
    strict: bool = False,
    allow_errors: bool = False,
    auto_export: bool = False,
    model_tag: str = "antigravity",
) -> dict:
    """Kiểm chứng cơ học và lưu bản nháp hàng loạt từ JSON kết quả Agent."""
    sc = cfg.get("sentence_split", {})
    configure_textutil(sc.get("abbreviations"), sc.get("heading_words"))

    svc = FileService(cfg)
    results: list[dict] = []
    saved_count = 0
    exported_count = 0
    failed_count = 0
    warning_count = 0

    for stem, spec in payload.items():
        stem_clean = Path(str(stem)).stem
        try:
            docx_path = svc.resolve_file(stem_clean)
        except FileNotFoundError as exc:
            failed_count += 1
            results.append({"stem": stem_clean, "ok": False, "saved": False, "error": str(exc), "issues": []})
            continue

        ws = FileWorkspace(cfg.work_dir, docx_path)
        st = ws.load_state()
        un = ws.load_units()
        if un is None:
            un = step_inspect(ws, cfg, st)
        un["budget"] = compute_budget(un["budget"]["total_words"], cfg)

        style = nfc(str(spec.get("style") or (st.get("label") or {}).get("value") or "")).strip()
        keep_extract = bool(spec.get("keep_extract", False))
        per_doc_w: dict[int, int] = {}
        exc_serialized: dict[str, dict[str, list[str]]] = {}

        if keep_extract:
            ext_sel = (st.get("extract") or {}).get("selections")
            ext_text = nfc(str((st.get("extract") or {}).get("text") or ""))
            custom_edited = bool((st.get("extract") or {}).get("custom_edited", False))
        else:
            raw_sel = spec.get("selections")
            if raw_sel is None:
                failed_count += 1
                results.append({
                    "stem": stem_clean,
                    "ok": False,
                    "saved": False,
                    "error": "Thiếu trường 'selections' (hoặc đặt keep_extract=true).",
                    "issues": [],
                })
                continue
            sel_map, id_errs = normalize_selections(un, raw_sel)
            if id_errs:
                failed_count += 1
                results.append({
                    "stem": stem_clean,
                    "ok": False,
                    "saved": False,
                    "error": "; ".join(id_errs),
                    "issues": [],
                })
                continue
            exc_map, _ = normalize_excerpts(un, raw_sel, excerpts=spec.get("excerpts"))
            exc_map = ensure_excerpt_terminal_punctuation(un, sel_map, excerpts=exc_map)
            sel_map, _ = ensure_extract_headings(un, sel_map)
            ext_text, per_doc_w = assemble_extract(un, sel_map, excerpts=exc_map)
            ext_sel = {str(k): v for k, v in sel_map.items()}
            exc_serialized = {
                str(dn): {str(uid): sps for uid, sps in umap.items()}
                for dn, umap in exc_map.items()
                if umap
            }
            custom_edited = False

        src_plain = nfc(" ".join(u["text"] for d in un["docs"] for u in d["units"]))
        raw_abs = nfc(str(spec.get("abstract") or ""))
        ab_text = clean_abstract_text(raw_abs, n_docs=len(un["docs"]), preserve_source=src_plain).strip()

        chk = run_checks(
            un,
            style,
            ext_text,
            ab_text,
            cfg,
            suspicious_decision=st.get("suspicious_decision"),
            suspicious_note=st.get("suspicious_note"),
            work_dir=cfg.work_dir,
            exclude_stem=stem_clean,
        )
        n_err = len(chk.errors)
        n_warn = len(chk.warnings)
        if n_warn > 0:
            warning_count += 1

        blocked = (n_err > 0 and not allow_errors) or (strict and n_warn > 0)
        item_res = {
            "stem": stem_clean,
            "ok": chk.ok and (not strict or n_warn == 0),
            "saved": False,
            "exported": False,
            "version": None,
            "n_errors": n_err,
            "n_warnings": n_warn,
            "metrics": chk.metrics,
            "issues": [it.to_dict() for it in chk.issues if it.level in ("error", "warning")],
        }
        if blocked:
            failed_count += 1
            results.append(item_res)
            continue

        if dry_run:
            results.append(item_res)
            continue

        # Chuẩn bị metadata sạch trước khi gọi FileService.save_draft
        st["flags"] = _clean_api_error_flags(st.get("flags"))
        st["error_message"] = None
        st["current_step"] = None

        cur_lb = st.get("label") or {}
        keep_manual_label = bool(cur_lb.get("manual_edited") and nfc(str(cur_lb.get("value") or "")).strip() == style)
        updated_label_obj: dict | None = None
        need_label_review_flag: bool | None = None
        if not keep_manual_label and style in STYLES:
            conf = nfc(str(spec.get("confidence") or "cao")).strip() or "cao"
            reason = nfc(str(spec.get("label_reason") or cur_lb.get("reason") or f"Gán nhãn phong cách '{style}' bởi {model_tag}.")).strip()
            doc_words = {int(d["n"]): int(d.get("words") or 0) for d in un["docs"]}
            raw_per_doc = spec.get("per_doc")
            if isinstance(raw_per_doc, list) and raw_per_doc:
                per_doc = []
                for item in raw_per_doc:
                    if not isinstance(item, dict):
                        continue
                    try:
                        dn = int(item.get("doc", 1))
                    except (TypeError, ValueError):
                        dn = 1
                    lb_doc = nfc(str(item.get("label") or style)).strip()
                    per_doc.append({
                        "doc": dn,
                        "label": lb_doc,
                        "words": doc_words.get(dn, int(item.get("words") or 0)),
                        "reason": nfc(str(item.get("reason") or reason)).strip(),
                    })
            else:
                per_doc = [
                    {"doc": d["n"], "label": style, "words": d["words"], "reason": reason}
                    for d in un["docs"]
                ]
            style_words: dict[str, int] = {}
            for item in per_doc:
                lb_doc = item.get("label", "")
                if lb_doc in STYLES:
                    style_words[lb_doc] = style_words.get(lb_doc, 0) + int(item.get("words") or 0)
            majority = max(style_words, key=style_words.get) if style_words else style

            ok_conf = set(cfg.get("label", {}).get("ok_confidence", ["cao"]))
            need_label_review_flag = bool(
                conf not in ok_conf or (style in STYLES and majority in STYLES and style != majority)
            )
            _remove_flag(st, LABEL_REVIEW_FLAG)
            if need_label_review_flag:
                _add_flag(st, LABEL_REVIEW_FLAG)

            updated_label_obj = {
                "value": style,
                "model_label": style,
                "computed_majority": majority,
                "per_doc": per_doc,
                "confidence": conf,
                "reason": reason,
                "model_used": model_tag,
                "manual_edited": False,
            }
            st["label"] = dict(updated_label_obj)
        ws.save_state(st)

        note = nfc(str(spec.get("note") or "Biên soạn trực tiếp qua Agent batch")).strip()
        save_res = svc.save_draft(
            stem_clean,
            style=style,
            extract=ext_text,
            abstract=ab_text,
            selections=ext_sel,
            note=note,
            custom_edited=custom_edited,
            create_version=True,
            source=f"ai:{model_tag}",
            dismiss_stale=True,
            excerpts=(exc_serialized if (not keep_extract and exc_serialized) else None),
        )

        st_after = ws.load_state()
        metrics_after = (save_res.get("checks") or {}).get("metrics") or {}
        if updated_label_obj is not None:
            st_after["label"] = dict(updated_label_obj)
            _remove_flag(st_after, LABEL_REVIEW_FLAG)
            if need_label_review_flag:
                _add_flag(st_after, LABEL_REVIEW_FLAG)
        st_after["model_used"] = model_tag
        st_after["abstract"]["model_used"] = model_tag
        st_after["extract"]["rouge2_est"] = metrics_after.get("rouge2_est")
        st_after["extract"]["ratio"] = metrics_after.get("compress")
        if not keep_extract:
            st_after["extract"]["model_used"] = model_tag
            st_after["extract"]["per_doc_words"] = {str(k): v for k, v in per_doc_w.items()}
            if exc_serialized:
                st_after["extract"]["excerpts"] = exc_serialized
            else:
                st_after["extract"].pop("excerpts", None)
        ws.save_state(st_after)

        ver = int(save_res["version"])
        snap_path = ws.drafts_dir / f"v{ver:03d}.json"
        snap = read_json(snap_path)
        if snap:
            if updated_label_obj is not None:
                snap["label"] = dict(updated_label_obj)
                snap["flags"] = list(st_after.get("flags") or [])
            snap["model_used"] = model_tag
            snap["abstract"]["model_used"] = model_tag
            snap["extract"]["rouge2_est"] = metrics_after.get("rouge2_est")
            if not keep_extract:
                snap["extract"]["model_used"] = model_tag
                snap["extract"]["per_doc_words"] = {str(k): v for k, v in per_doc_w.items()}
                if exc_serialized:
                    snap["extract"]["excerpts"] = exc_serialized
                else:
                    snap["extract"].pop("excerpts", None)
            write_json_atomic(snap_path, snap)

        item_res["saved"] = True
        item_res["version"] = ver
        saved_count += 1

        if auto_export and n_err == 0 and n_warn == 0:
            exp_res = svc.approve_and_export(
                stem_clean,
                style=style,
                extract=ext_text,
                abstract=ab_text,
                confirmed_warnings=False,
                allow_overwrite=True,
            )
            if exp_res.get("ok"):
                item_res["exported"] = True
                exported_count += 1

        results.append(item_res)

    return {
        "total": len(payload),
        "saved": saved_count,
        "exported": exported_count,
        "failed": failed_count,
        "with_warnings": warning_count,
        "dry_run": dry_run,
        "strict": strict,
        "results": results,
    }


def collect_status_summary(cfg: Config) -> dict:
    """Tổng hợp tiến độ nhanh của toàn bộ workspace và manifest lô hiện tại."""
    rows = collect_rows(cfg)
    counts = {
        "total": len(rows),
        "exported": 0,
        "approved": 0,
        "draft_clean": 0,
        "draft_warnings": 0,
        "pending": 0,
        "error": 0,
        "suspicious_needs_review": 0,
    }
    todo_stems: list[str] = []
    warn_stems: list[str] = []
    susp_stems: list[str] = []
    for r in rows:
        stem = Path(r["file"]).stem
        st = r.get("status")
        if r.get("suspicious_needs_review"):
            counts["suspicious_needs_review"] += 1
            susp_stems.append(stem)
        if st == STATUS_EXPORTED:
            counts["exported"] += 1
        elif st == STATUS_APPROVED:
            counts["approved"] += 1
        elif st == STATUS_DRAFT:
            if int(r.get("n_errors") or 0) == 0 and int(r.get("n_warnings") or 0) == 0:
                counts["draft_clean"] += 1
            else:
                counts["draft_warnings"] += 1
                warn_stems.append(stem)
        elif st == STATUS_ERROR:
            counts["error"] += 1
            todo_stems.append(stem)
        else:
            counts["pending"] += 1
            todo_stems.append(stem)

    manifest = read_json(cfg.work_dir / DEFAULT_BATCH_SUBDIR / "manifest.json")
    return {
        "counts": counts,
        "todo_stems": todo_stems,
        "warn_stems": warn_stems,
        "suspicious_stems": susp_stems,
        "manifest": manifest,
    }


def _cmd_prepare(args: argparse.Namespace, cfg: Config) -> int:
    stems = [s.strip() for s in args.stems.split(",") if s.strip()] if args.stems else None
    manifest = prepare_batches(
        cfg,
        mode=args.mode,
        max_words=args.max_words,
        max_files=args.max_files,
        include_suspicious=args.include_suspicious,
        stems=stems,
        out_dir=Path(args.out_dir) if args.out_dir else None,
    )
    print(
        f"PREPARE ({manifest['mode']}): {manifest['ready_files']} file sẵn sàng -> "
        f"{manifest['batch_count']} lô (max {manifest['max_words']} từ / {manifest['max_files']} file mỗi lô)"
    )
    for b in manifest["batches"]:
        print(
            f"  - {b['batch_id']}: {b['file_count']} file, {b['total_words']} từ "
            f"[{', '.join(b['stems'])}] -> {b['packet_path']}"
        )
    if manifest["suspicious_skipped"]:
        print(f"Tách riêng {len(manifest['suspicious_skipped'])} file NGHI HỦY cần bạn xác nhận trước:")
        for s in manifest["suspicious_skipped"]:
            print(f"  ! {s['stem']}: {'; '.join(s['reasons'])}")
    if manifest["inspect_errors"]:
        print(f"Lỗi inspect ({len(manifest['inspect_errors'])} file):")
        for e in manifest["inspect_errors"]:
            print(f"  x {e['stem']}: {e['error']}")
    return 0


def _cmd_apply(args: argparse.Namespace, cfg: Config) -> int:
    json_path = Path(args.result_json)
    if not json_path.is_file():
        print(f"LỖI: Không tìm thấy file JSON: {json_path}")
        return 1
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        print("LỖI: File JSON kết quả phải là object dạng {stem: {...}}.")
        return 1

    summary = apply_results(
        cfg,
        payload,
        dry_run=args.dry_run,
        strict=args.strict,
        allow_errors=args.allow_errors,
        auto_export=args.export,
        model_tag=args.model_tag,
    )
    tag = "DRY-RUN" if args.dry_run else "APPLY"
    print(
        f"{tag}: tổng {summary['total']} | đã lưu {summary['saved']} | "
        f"đã xuất {summary['exported']} | chưa đạt {summary['failed']} | có cảnh báo {summary['with_warnings']}"
    )
    for item in summary["results"]:
        m = item.get("metrics") or {}
        t = m.get("abstract_targets") or {}
        status_lbl = "OK" if item["ok"] else "FIX"
        ver_str = f" v{item['version']:03d}" if item.get("version") else ""
        exp_str = " [EXPORTED]" if item.get("exported") else ""
        if item.get("error"):
            print(f"  [FIX] {item['stem']}: {item['error']}")
            continue
        print(
            f"  [{status_lbl}] {item['stem']}{ver_str}{exp_str} | "
            f"ext={m.get('extract_words')}/{m.get('total_words')} ({m.get('compress')}) r2={m.get('rouge2_est')} | "
            f"abs={m.get('abstract_words')} (B/T={m.get('ratio')}, goal={t.get('short_low')}-{t.get('short_high')}, max={t.get('short_max')}) | "
            f"bart={m.get('bartscore_est')} geval={m.get('geval_est')} | err={item['n_errors']} warn={item['n_warnings']}"
        )
        for iss in item.get("issues") or []:
            print(f"      - [{iss['level']}] ({iss['target']}) {iss['code']}: {iss['message']}")
    return 0 if summary["failed"] == 0 else 2


def _cmd_status(args: argparse.Namespace, cfg: Config) -> int:
    info = collect_status_summary(cfg)
    c = info["counts"]
    print(
        f"STATUS ({c['total']} file): đã xuất={c['exported']} | đã duyệt={c['approved']} | "
        f"nháp sạch={c['draft_clean']} | nháp có cảnh báo={c['draft_warnings']} | "
        f"chưa xử lý={c['pending']} | lỗi={c['error']} | nghi hủy chờ xem={c['suspicious_needs_review']}"
    )
    if info["todo_stems"]:
        print(f"  Chưa làm / lỗi ({len(info['todo_stems'])}): {', '.join(info['todo_stems'][:20])}")
    if info["warn_stems"]:
        print(f"  Nháp còn cảnh báo ({len(info['warn_stems'])}): {', '.join(info['warn_stems'][:20])}")
    if info["suspicious_stems"]:
        print(f"  Nghi hủy chờ xác nhận ({len(info['suspicious_stems'])}): {', '.join(info['suspicious_stems'][:20])}")
    m = info.get("manifest")
    if m and m.get("batches"):
        print(f"  Manifest hiện tại ({m.get('created_at')}): {m.get('batch_count')} lô, {m.get('ready_files')} file.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Agent Batch Toolkit cho TomTatBienSoan (Zero-API)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Quét input/ và chia lô theo ngân sách từ")
    p_prep.add_argument("--mode", choices=("pending", "fix-warnings", "all-todo"), default="pending")
    p_prep.add_argument("--max-words", type=int, default=14000)
    p_prep.add_argument("--max-files", type=int, default=10)
    p_prep.add_argument("--include-suspicious", action="store_true")
    p_prep.add_argument("--stems", default="", help="Danh sách stem cụ thể, phân tách bằng dấu phẩy")
    p_prep.add_argument("--out-dir", default="")
    p_prep.set_defaults(func=_cmd_prepare)

    p_app = sub.add_parser("apply", help="Kiểm chứng cơ học và lưu bản nháp hàng loạt từ JSON")
    p_app.add_argument("result_json", help="Đường dẫn file JSON {stem: {...}}")
    p_app.add_argument("--dry-run", action="store_true", help="Chỉ chạy kiểm tra, không ghi ổ đĩa")
    p_app.add_argument("--strict", action="store_true", help="Chặn lưu nếu còn bất kỳ cảnh báo nào")
    p_app.add_argument("--allow-errors", action="store_true", help="Cho phép lưu kể cả khi còn lỗi cơ học")
    p_app.add_argument("--export", action="store_true", help="Tự động duyệt & xuất .docx cho bài 0 lỗi / 0 cảnh báo")
    p_app.add_argument("--model-tag", default="antigravity")
    p_app.set_defaults(func=_cmd_apply)

    p_st = sub.add_parser("status", help="Xem tiến độ toàn bộ workspace và các lô")
    p_st.set_defaults(func=_cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    _setup_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(root=ROOT)
    return int(args.func(args, cfg))


if __name__ == "__main__":
    raise SystemExit(main())
