"""Kho dữ liệu bài đã chấm (`work/eval_corpus.sqlite`), bộ nhập trực tiếp từ `.docx` + Excel và phân tích sâu."""
from __future__ import annotations

import ast
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable, Iterable

import openpyxl

from .. import STYLES
from ..textutil import configure as configure_textutil, count_words, nfc
from ..units import inspect_docx
from .features import extract_sample_features, length_bucket, truncate_on_sentence_boundary


EVAL_CORPUS_FILENAME = "eval_corpus.sqlite"
EVAL_STATUS_PASS = "verified_pass"
EVAL_STATUS_FAIL = "verified_fail"
EVAL_STATUS_UNGRADED = "ungraded"

_CORPUS_LOCK = threading.RLock()
_LOI_STEM_RE = re.compile(r"^([SM]\d+[A-Za-z0-9_-]*)\b\s*(.*)$")
_SAFE_REPORT_ID_RE = re.compile(r"[^0-9A-Za-z._-]+")


def eval_corpus_path(work_dir: str | Path) -> Path:
    return Path(work_dir) / EVAL_CORPUS_FILENAME


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_eval_corpus_db(work_dir: str | Path) -> Path:
    """Khởi tạo (hoặc đảm bảo schema) cho `work/eval_corpus.sqlite`."""
    db_path = eval_corpus_path(work_dir)
    with _CORPUS_LOCK:
        conn = _connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS eval_reports (
                    report_id TEXT PRIMARY KEY,
                    report_name TEXT NOT NULL,
                    excel_file TEXT NOT NULL DEFAULT '',
                    imported_at TEXT NOT NULL,
                    total_excel_rows INTEGER NOT NULL DEFAULT 0,
                    matched_pass INTEGER NOT NULL DEFAULT 0,
                    matched_fail INTEGER NOT NULL DEFAULT 0,
                    ungraded_count INTEGER NOT NULL DEFAULT 0,
                    pass_rate REAL NOT NULL DEFAULT 0.0,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS eval_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stem TEXT NOT NULL,
                    report_id TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'docx_import',
                    source_path TEXT NOT NULL DEFAULT '',
                    batch_folder TEXT NOT NULL DEFAULT '',
                    docx_sha256 TEXT NOT NULL DEFAULT '',
                    eval_status TEXT NOT NULL,
                    style TEXT NOT NULL DEFAULT '',
                    n_docs INTEGER NOT NULL DEFAULT 1,
                    has_query INTEGER NOT NULL DEFAULT 0,
                    total_words INTEGER NOT NULL DEFAULT 0,
                    length_bucket TEXT NOT NULL DEFAULT '',
                    extract_words INTEGER NOT NULL DEFAULT 0,
                    abstract_words INTEGER NOT NULL DEFAULT 0,
                    compress REAL,
                    ratio_bt REAL,
                    p_real REAL,
                    compress_excel REAL,
                    rouge_real REAL,
                    edit_real REAL,
                    bartscore_real REAL,
                    geval_real REAL,
                    failed_metrics_json TEXT NOT NULL DEFAULT '[]',
                    bartscore_hint TEXT NOT NULL DEFAULT '',
                    loi_reason TEXT NOT NULL DEFAULT '',
                    query_text TEXT NOT NULL DEFAULT '',
                    source_snippet TEXT NOT NULL DEFAULT '',
                    extract_text TEXT NOT NULL DEFAULT '',
                    abstract_text TEXT NOT NULL DEFAULT '',
                    doc_features_json TEXT NOT NULL DEFAULT '{}',
                    features_json TEXT NOT NULL DEFAULT '{}',
                    imported_at TEXT NOT NULL,
                    UNIQUE(stem, report_id)
                );

                CREATE INDEX IF NOT EXISTS idx_eval_samples_status_style
                    ON eval_samples(eval_status, style, length_bucket);
                CREATE INDEX IF NOT EXISTS idx_eval_samples_stem
                    ON eval_samples(stem);
                CREATE INDEX IF NOT EXISTS idx_eval_samples_report
                    ON eval_samples(report_id);
                CREATE INDEX IF NOT EXISTS idx_eval_samples_sha
                    ON eval_samples(docx_sha256);

                CREATE TABLE IF NOT EXISTS calibration_runs (
                    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    sample_count INTEGER NOT NULL DEFAULT 0,
                    pass_count INTEGER NOT NULL DEFAULT 0,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    cv_metrics_json TEXT NOT NULL DEFAULT '{}',
                    profile_json TEXT NOT NULL DEFAULT '{}',
                    active INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.commit()
        finally:
            conn.close()
    return db_path


def _clean_stem(raw: object) -> str:
    s = Path(str(raw or "").strip()).stem.strip()
    if not s or "/" in s or "\\" in s or ".." in s:
        return ""
    return s


def _parse_failed_metrics(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip().lower() for x in raw if str(x or "").strip()]
    s = str(raw).strip()
    if not s or s in ("[]", "none", "nan", "-"):
        return []
    if s.startswith("[") and s.endswith("]"):
        try:
            parsed = ast.literal_eval(s)
            if isinstance(parsed, (list, tuple, set)):
                return [str(x).strip().lower() for x in parsed if str(x or "").strip()]
        except Exception:  # noqa: BLE001
            pass
    cleaned = s.strip("[]")
    return [tok for part in cleaned.split(",") if (tok := part.strip().strip("'\"").strip().lower())]


def _safe_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _is_eval_passed(val: object, failed_metrics: list[str]) -> bool:
    s = nfc(str(val or "")).strip().lower()
    if not s:
        return not failed_metrics
    if "không đạt" in s or "khong dat" in s or s in ("fail", "failed", "false", "0"):
        return False
    if "đạt" in s or "dat" in s or s in ("pass", "passed", "ok", "true", "1"):
        return True
    return not failed_metrics


def _norm_sheet_name(name: str) -> str:
    s = nfc(str(name or "")).strip().lower()
    vi_map = str.maketrans(
        "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    return s.translate(vi_map)


def read_excel_grading_report(excel_path: str | Path) -> tuple[dict[str, dict], dict[str, str], dict]:
    """Đọc file Excel báo cáo chấm điểm hỗ trợ cả sheet `ĐƠN`, `ĐA` (nếu có) và `LỖI`."""
    ep = Path(excel_path)
    if not ep.is_file():
        raise FileNotFoundError(f"Không tìm thấy file Excel báo cáo: {ep}")

    wb = openpyxl.load_workbook(str(ep), read_only=True, data_only=True)
    try:
        sheet_names = list(wb.sheetnames)
        grade_sheets: list[str] = []
        loi_sheets: list[str] = []
        for sname in sheet_names:
            norm_s = _norm_sheet_name(sname)
            if norm_s in ("don", "da") or norm_s.startswith(("don ", "da ", "don_", "da_")):
                grade_sheets.append(sname)
            elif "loi" in norm_s or "error" in norm_s:
                loi_sheets.append(sname)
        if not grade_sheets and sheet_names:
            grade_sheets = [s for s in sheet_names if s not in loi_sheets][:1] or [sheet_names[0]]

        by_stem: dict[str, dict] = {}
        loi_by_stem: dict[str, str] = {}
        total_grade_rows = 0

        for sname in grade_sheets:
            ws = wb[sname]
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            if not header_row:
                continue
            headers = [nfc(str(h or "")).strip().lower() for h in header_row]
            col_idx = {h: i for i, h in enumerate(headers) if h}
            stem_i = col_idx.get("stem", 0)

            def _cell(row_t: tuple, key: str):
                idx = col_idx.get(key)
                if idx is None or idx >= len(row_t):
                    return None
                return row_t[idx]

            for row_t in rows_iter:
                if not row_t or stem_i >= len(row_t):
                    continue
                stem = _clean_stem(row_t[stem_i])
                if not stem:
                    continue
                total_grade_rows += 1
                fms = _parse_failed_metrics(_cell(row_t, "failed_metrics"))
                ev_raw = _cell(row_t, "eval")
                passed = _is_eval_passed(ev_raw, fms)
                bart_hint = nfc(str(_cell(row_t, "bartscore_hint") or "")).strip()
                by_stem[stem] = {
                    "stem": stem,
                    "sheet": sname,
                    "eval": nfc(str(ev_raw or "")).strip(),
                    "passed": passed,
                    "p": _safe_float(_cell(row_t, "p")),
                    "compress": _safe_float(_cell(row_t, "compress")),
                    "rouge": _safe_float(_cell(row_t, "rouge")),
                    "edit": _safe_float(_cell(row_t, "edit")),
                    "bartscore": _safe_float(_cell(row_t, "bartscore")),
                    "geval": _safe_float(_cell(row_t, "geval")),
                    "failed_metrics": fms,
                    "bartscore_hint": bart_hint,
                }

        for sname in loi_sheets:
            ws_loi = wb[sname]
            for row_t in ws_loi.iter_rows(values_only=True):
                if not row_t:
                    continue
                txt = nfc(" ".join(str(x).strip() for x in row_t if x is not None and str(x).strip())).strip()
                if not txt:
                    continue
                m = _LOI_STEM_RE.match(txt)
                if m:
                    st_name = _clean_stem(m.group(1))
                    if st_name:
                        loi_by_stem[st_name] = m.group(2).strip() or txt
                else:
                    first_tok = _clean_stem(txt.split()[0])
                    if first_tok:
                        loi_by_stem[first_tok] = txt

        meta = {
            "sheets": sheet_names,
            "grade_sheets": grade_sheets,
            "loi_sheets": loi_sheets,
            "total_grade_rows": total_grade_rows,
            "total_loi_rows": len(loi_by_stem),
        }
        return by_stem, loi_by_stem, meta
    finally:
        wb.close()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_graded_docx(docx_path: str | Path, cfg: dict) -> dict:
    """Đọc 1 file `.docx` đã gán nhãn (không cần `state.json`/`units.json`) và tính đầy đủ vector đặc trưng."""
    p = Path(docx_path)
    sc = cfg.get("sentence_split") or {}
    configure_textutil(sc.get("abbreviations"), sc.get("heading_words"))

    sha = _file_sha256(p)
    units_data = inspect_docx(p, cfg)
    layout = units_data.get("layout") or {}
    existing = units_data.get("existing_labels") or []
    if not layout.get("label_rows_present") or len(existing) < 3:
        return {"ok": False, "reason": "missing_label_rows", "stem": p.stem, "sha256": sha}

    style = nfc(str(existing[0] or "")).strip().lower()
    extract_text = nfc(str(existing[1] or "")).strip()
    abstract_text = nfc(str(existing[2] or "")).strip()
    if style not in STYLES:
        return {"ok": False, "reason": f"invalid_style:{style[:40]}", "stem": p.stem, "sha256": sha}
    if not extract_text or not abstract_text:
        return {"ok": False, "reason": "empty_extract_or_abstract", "stem": p.stem, "sha256": sha}

    from ..memory.retrieval import (
        _build_representative_snippet,
        _full_text_from_units,
        extract_document_features,
    )

    features = extract_sample_features(units_data, style, extract_text, abstract_text, cfg, run_local_checks=True)
    doc_features = extract_document_features(units_data)

    source_snip = truncate_on_sentence_boundary(_full_text_from_units(units_data, max_chars=2400), 1600)
    rep_snip = truncate_on_sentence_boundary(_build_representative_snippet(units_data, max_chars=900), 700)
    ext_clean = truncate_on_sentence_boundary(extract_text, 2600)
    abs_clean = truncate_on_sentence_boundary(abstract_text, 2600)

    return {
        "ok": True,
        "stem": p.stem.strip(),
        "sha256": sha,
        "style": style,
        "n_docs": int(features["n_docs"]),
        "has_query": int(features["has_query"]),
        "total_words": int(features["total_words"]),
        "length_bucket": str(features["length_bucket"]),
        "extract_words": int(features["extract_words"]),
        "abstract_words": int(features["abstract_words"]),
        "compress": float(features["compress"]),
        "ratio_bt": float(features["ratio_bt"]),
        "query_text": nfc(str(units_data.get("query") or "")).strip(),
        "source_snippet": source_snip or rep_snip,
        "extract_text": ext_clean,
        "abstract_text": abs_clean,
        "doc_features": doc_features,
        "features": features,
    }


def _collect_docx_files(
    docx_dirs: list[str | Path] | str | Path | None = None,
    archive_dir: str | Path | None = None,
) -> list[tuple[Path, str, str]]:
    """Quét đệ quy các thư mục `.docx` (và/hoặc `archive/*/output/*.docx`), khử trùng theo stem (ưu tiên bản mới hơn).

    Trả về danh sách `(docx_path, source_kind, batch_folder)` đã sắp xếp theo stem.
    """
    dirs: list[Path] = []
    if isinstance(docx_dirs, (str, Path)):
        dirs.append(Path(docx_dirs))
    elif docx_dirs:
        dirs.extend(Path(d) for d in docx_dirs if d)

    # stem -> (sort_key, path, source_kind, batch_folder)
    best_by_stem: dict[str, tuple[tuple[str, float], Path, str, str]] = {}

    for root in dirs:
        if not root.exists():
            continue
        for f in sorted(root.rglob("*.docx")):
            if not f.is_file() or f.name.startswith("~$"):
                continue
            stem = _clean_stem(f.name)
            if not stem:
                continue
            rel_parent = f.parent.relative_to(root).as_posix() if f.parent != root else ""
            try:
                mtime = f.stat().st_mtime
            except OSError:
                mtime = 0.0
            key = (rel_parent, mtime)
            prev = best_by_stem.get(stem)
            if prev is None or key > prev[0]:
                best_by_stem[stem] = (key, f, "docx_import", rel_parent)

    if archive_dir:
        arch = Path(archive_dir)
        if arch.is_dir():
            for batch_dir in sorted(arch.iterdir()):
                if not batch_dir.is_dir():
                    continue
                out_dir = batch_dir / "output"
                if not out_dir.is_dir():
                    continue
                for f in sorted(out_dir.glob("*.docx")):
                    if not f.is_file() or f.name.startswith("~$"):
                        continue
                    stem = _clean_stem(f.name)
                    if not stem or stem in best_by_stem:
                        continue
                    try:
                        mtime = f.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    best_by_stem[stem] = ((batch_dir.name, mtime), f, "archive_batch", batch_dir.name)

    return [(v[1], v[2], v[3]) for _, v in sorted(best_by_stem.items())]


def import_graded_corpus(
    work_dir: str | Path,
    cfg: dict,
    *,
    excel_path: str | Path | None = None,
    docx_dirs: list[str | Path] | str | Path | None = None,
    archive_dir: str | Path | None = None,
    passed_stems: Iterable[str] | None = None,
    failed_stems: Iterable[str] | None = None,
    report_name: str = "",
    include_ungraded: bool = True,
    sync_memory: bool = True,
    write_passed_list_to: str | Path | None = None,
    recompute_features: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Nhập kho bài đã chấm trực tiếp từ `.docx` + file Excel báo cáo vào `work/eval_corpus.sqlite`
    và đồng bộ mẫu vàng (`verified_pass`) / cờ trượt (`eval_failed`) sang `work/learned_memory.json`.
    """
    work_p = Path(work_dir)
    db_path = init_eval_corpus_db(work_p)

    by_stem: dict[str, dict] = {}
    loi_by_stem: dict[str, str] = {}
    wb_meta: dict = {}
    excel_file_name = ""
    if excel_path:
        ep = Path(excel_path)
        by_stem, loi_by_stem, wb_meta = read_excel_grading_report(ep)
        excel_file_name = ep.name

    explicit_pass = {_clean_stem(s) for s in (passed_stems or ()) if _clean_stem(s)}
    explicit_fail = {_clean_stem(s) for s in (failed_stems or ()) if _clean_stem(s)}
    explicit_pass -= explicit_fail

    raw_rid = (
        report_name.strip()
        or (Path(excel_file_name).stem if excel_file_name else "")
        or datetime.now().strftime("import_%Y%m%d_%H%M%S")
    )
    report_id = _SAFE_REPORT_ID_RE.sub("_", raw_rid).strip("._-")[:72] or datetime.now().strftime("import_%Y%m%d_%H%M%S")

    discovered = _collect_docx_files(docx_dirs=docx_dirs, archive_dir=archive_dir)
    total_discovered = len(discovered)

    # Tải cache sha256 hiện có trong DB để tránh parse lại file giống hệt 100%
    cached_by_sha: dict[str, dict] = {}
    if not recompute_features:
        with _CORPUS_LOCK:
            conn = _connect(db_path)
            try:
                rows_c = conn.execute(
                    """
                    SELECT docx_sha256, style, n_docs, has_query, total_words, length_bucket,
                           extract_words, abstract_words, compress, ratio_bt, query_text,
                           source_snippet, extract_text, abstract_text, doc_features_json, features_json
                    FROM eval_samples
                    WHERE docx_sha256 != '' AND features_json != '{}'
                    """
                ).fetchall()
                for r in rows_c:
                    cached_by_sha[r["docx_sha256"]] = dict(r)
            finally:
                conn.close()

    now_str = datetime.now().isoformat(timespec="seconds")
    imported_pass: list[str] = []
    imported_fail: list[str] = []
    imported_ungraded: list[str] = []
    skipped: list[dict] = []
    cache_hits = 0
    rows_to_upsert: list[tuple] = []
    memory_records: list[dict] = []

    for idx_f, (f_path, src_kind, batch_folder) in enumerate(discovered, start=1):
        stem = _clean_stem(f_path.name)
        if progress_cb is not None:
            progress_cb(idx_f, total_discovered, stem)

        xl_row = by_stem.get(stem)
        loi_msg = loi_by_stem.get(stem, "")
        fms = list((xl_row or {}).get("failed_metrics") or [])
        if loi_msg and "loi_sheet" not in fms:
            fms.append("loi_sheet")

        if stem in explicit_fail or loi_msg:
            eval_status = EVAL_STATUS_FAIL
        elif xl_row is not None:
            eval_status = EVAL_STATUS_PASS if xl_row["passed"] else EVAL_STATUS_FAIL
        elif stem in explicit_pass:
            eval_status = EVAL_STATUS_PASS
        else:
            eval_status = EVAL_STATUS_UNGRADED

        if eval_status == EVAL_STATUS_UNGRADED and not include_ungraded:
            continue

        try:
            sha = _file_sha256(f_path)
        except OSError as exc:
            skipped.append({"stem": stem, "path": str(f_path), "reason": f"read_error:{exc}"})
            continue

        cached = cached_by_sha.get(sha) if not recompute_features else None
        if cached is not None:
            cache_hits += 1
            parsed = {
                "ok": True,
                "stem": stem,
                "sha256": sha,
                "style": cached["style"],
                "n_docs": int(cached["n_docs"]),
                "has_query": int(cached["has_query"]),
                "total_words": int(cached["total_words"]),
                "length_bucket": cached["length_bucket"],
                "extract_words": int(cached["extract_words"]),
                "abstract_words": int(cached["abstract_words"]),
                "compress": float(cached["compress"]) if cached["compress"] is not None else 0.0,
                "ratio_bt": float(cached["ratio_bt"]) if cached["ratio_bt"] is not None else 0.0,
                "query_text": cached["query_text"],
                "source_snippet": cached["source_snippet"],
                "extract_text": cached["extract_text"],
                "abstract_text": cached["abstract_text"],
                "doc_features": json.loads(cached["doc_features_json"] or "{}"),
                "features": json.loads(cached["features_json"] or "{}"),
            }
        else:
            try:
                parsed = parse_graded_docx(f_path, cfg)
            except Exception as exc:  # noqa: BLE001
                skipped.append({"stem": stem, "path": str(f_path), "reason": f"parse_error:{exc}"})
                continue
            if not parsed.get("ok"):
                skipped.append({"stem": stem, "path": str(f_path), "reason": str(parsed.get("reason") or "invalid")})
                continue

        if eval_status == EVAL_STATUS_PASS:
            imported_pass.append(stem)
        elif eval_status == EVAL_STATUS_FAIL:
            imported_fail.append(stem)
        else:
            imported_ungraded.append(stem)

        rows_to_upsert.append((
            stem,
            report_id,
            src_kind,
            str(f_path),
            batch_folder,
            sha,
            eval_status,
            parsed["style"],
            parsed["n_docs"],
            parsed["has_query"],
            parsed["total_words"],
            parsed["length_bucket"],
            parsed["extract_words"],
            parsed["abstract_words"],
            parsed["compress"],
            parsed["ratio_bt"],
            (xl_row or {}).get("p"),
            (xl_row or {}).get("compress"),
            (xl_row or {}).get("rouge"),
            (xl_row or {}).get("edit"),
            (xl_row or {}).get("bartscore"),
            (xl_row or {}).get("geval"),
            json.dumps(fms, ensure_ascii=False),
            str((xl_row or {}).get("bartscore_hint") or ""),
            loi_msg,
            parsed["query_text"],
            parsed["source_snippet"],
            parsed["extract_text"],
            parsed["abstract_text"],
            json.dumps(parsed["doc_features"], ensure_ascii=False),
            json.dumps(parsed["features"], ensure_ascii=False),
            now_str,
        ))

        if eval_status in (EVAL_STATUS_PASS, EVAL_STATUS_FAIL):
            memory_records.append({
                "stem": stem,
                "eval_status": eval_status,
                "eval_failed": eval_status == EVAL_STATUS_FAIL,
                "eval_report_id": report_id,
                "n_docs": parsed["n_docs"],
                "has_query": bool(parsed["has_query"]),
                "total_words": parsed["total_words"],
                "length_bucket": parsed["length_bucket"],
                "extract_words": parsed["extract_words"],
                "abstract_words": parsed["abstract_words"],
                "human_approved": parsed["style"],
                "snippet": parsed["source_snippet"],
                "features": parsed["doc_features"],
                "compress": round(parsed["compress"], 4),
                "ratio_bt": round(parsed["ratio_bt"], 4),
                "extract_sample": truncate_on_sentence_boundary(parsed["extract_text"], 1400),
                "abstract_sample": truncate_on_sentence_boundary(parsed["abstract_text"], 1600),
                "rouge_real": (xl_row or {}).get("rouge"),
                "geval_real": (xl_row or {}).get("geval"),
                "bartscore_real": (xl_row or {}).get("bartscore"),
                "failed_metrics": fms,
                "learned_at": now_str,
            })

    graded_total = len(imported_pass) + len(imported_fail)
    pass_rate = round(len(imported_pass) / graded_total, 4) if graded_total else 0.0

    with _CORPUS_LOCK:
        conn = _connect(db_path)
        try:
            conn.executemany(
                """
                INSERT INTO eval_samples (
                    stem, report_id, source_kind, source_path, batch_folder, docx_sha256,
                    eval_status, style, n_docs, has_query, total_words, length_bucket,
                    extract_words, abstract_words, compress, ratio_bt,
                    p_real, compress_excel, rouge_real, edit_real, bartscore_real, geval_real,
                    failed_metrics_json, bartscore_hint, loi_reason,
                    query_text, source_snippet, extract_text, abstract_text,
                    doc_features_json, features_json, imported_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?
                )
                ON CONFLICT(stem, report_id) DO UPDATE SET
                    source_kind=excluded.source_kind,
                    source_path=excluded.source_path,
                    batch_folder=excluded.batch_folder,
                    docx_sha256=excluded.docx_sha256,
                    eval_status=excluded.eval_status,
                    style=excluded.style,
                    n_docs=excluded.n_docs,
                    has_query=excluded.has_query,
                    total_words=excluded.total_words,
                    length_bucket=excluded.length_bucket,
                    extract_words=excluded.extract_words,
                    abstract_words=excluded.abstract_words,
                    compress=excluded.compress,
                    ratio_bt=excluded.ratio_bt,
                    p_real=excluded.p_real,
                    compress_excel=excluded.compress_excel,
                    rouge_real=excluded.rouge_real,
                    edit_real=excluded.edit_real,
                    bartscore_real=excluded.bartscore_real,
                    geval_real=excluded.geval_real,
                    failed_metrics_json=excluded.failed_metrics_json,
                    bartscore_hint=excluded.bartscore_hint,
                    loi_reason=excluded.loi_reason,
                    query_text=excluded.query_text,
                    source_snippet=excluded.source_snippet,
                    extract_text=excluded.extract_text,
                    abstract_text=excluded.abstract_text,
                    doc_features_json=excluded.doc_features_json,
                    features_json=excluded.features_json,
                    imported_at=excluded.imported_at
                """,
                rows_to_upsert,
            )
            conn.execute(
                """
                INSERT INTO eval_reports (
                    report_id, report_name, excel_file, imported_at,
                    total_excel_rows, matched_pass, matched_fail, ungraded_count, pass_rate, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_id) DO UPDATE SET
                    report_name=excluded.report_name,
                    excel_file=excluded.excel_file,
                    imported_at=excluded.imported_at,
                    total_excel_rows=excluded.total_excel_rows,
                    matched_pass=excluded.matched_pass,
                    matched_fail=excluded.matched_fail,
                    ungraded_count=excluded.ungraded_count,
                    pass_rate=excluded.pass_rate,
                    meta_json=excluded.meta_json
                """,
                (
                    report_id,
                    report_name or report_id,
                    excel_file_name,
                    now_str,
                    int(wb_meta.get("total_grade_rows") or 0),
                    len(imported_pass),
                    len(imported_fail),
                    len(imported_ungraded),
                    pass_rate,
                    json.dumps(wb_meta, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    if write_passed_list_to:
        out_p = Path(write_passed_list_to)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text("\n".join(sorted(imported_pass)) + ("\n" if imported_pass else ""), encoding="utf-8")

    memory_sync = None
    if sync_memory and memory_records:
        from ..memory.store import sync_verified_eval_samples

        memory_sync = sync_verified_eval_samples(work_p, memory_records)

    return {
        "ok": True,
        "db_path": str(db_path),
        "report_id": report_id,
        "total_discovered": total_discovered,
        "cache_hits": cache_hits,
        "imported_pass": len(imported_pass),
        "imported_fail": len(imported_fail),
        "imported_ungraded": len(imported_ungraded),
        "graded_total": graded_total,
        "pass_rate": pass_rate,
        "skipped_count": len(skipped),
        "skipped_samples": skipped[:20],
        "passed_stems": sorted(imported_pass),
        "failed_stems": sorted(imported_fail),
        "ungraded_stems": sorted(imported_ungraded),
        "memory_sync": memory_sync,
    }


def load_eval_samples(
    work_dir: str | Path,
    *,
    report_id: str | None = None,
    statuses: tuple[str, ...] = (EVAL_STATUS_PASS, EVAL_STATUS_FAIL),
    latest_per_stem: bool = True,
) -> list[dict]:
    """Đọc danh sách mẫu từ `work/eval_corpus.sqlite` kèm `features` đã giải mã JSON."""
    db_path = eval_corpus_path(work_dir)
    if not db_path.is_file():
        return []

    with _CORPUS_LOCK:
        conn = _connect(db_path)
        try:
            placeholders = ",".join("?" for _ in statuses)
            params: list[object] = list(statuses)
            where = f"eval_status IN ({placeholders})"
            if report_id:
                where += " AND report_id = ?"
                params.append(report_id)
            sql = f"SELECT * FROM eval_samples WHERE {where} ORDER BY imported_at DESC, id DESC"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    if latest_per_stem and not report_id:
        seen: set[str] = set()
        deduped: list[dict] = []
        for r in rows:
            st = r["stem"]
            if st in seen:
                continue
            seen.add(st)
            deduped.append(r)
        rows = deduped

    for r in rows:
        r["failed_metrics"] = json.loads(r.get("failed_metrics_json") or "[]")
        r["features"] = json.loads(r.get("features_json") or "{}")
        r["doc_features"] = json.loads(r.get("doc_features_json") or "{}")
    return rows


def get_paired_improvements(work_dir: str | Path) -> list[dict]:
    """Tìm các cặp lịch sử trên CÙNG 1 bài (`stem`) từng Không đạt ở đợt trước và Đạt ở đợt sau."""
    db_path = eval_corpus_path(work_dir)
    if not db_path.is_file():
        return []
    with _CORPUS_LOCK:
        conn = _connect(db_path)
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM eval_samples
                    WHERE eval_status IN (?, ?)
                    ORDER BY stem ASC, imported_at ASC, id ASC
                    """,
                    (EVAL_STATUS_PASS, EVAL_STATUS_FAIL),
                ).fetchall()
            ]
        finally:
            conn.close()

    by_stem: dict[str, list[dict]] = {}
    for r in rows:
        r["failed_metrics"] = json.loads(r.get("failed_metrics_json") or "[]")
        r["features"] = json.loads(r.get("features_json") or "{}")
        by_stem.setdefault(r["stem"], []).append(r)

    pairs: list[dict] = []
    for stem, attempts in by_stem.items():
        if len(attempts) < 2:
            continue
        fails = [a for a in attempts if a["eval_status"] == EVAL_STATUS_FAIL]
        passes = [a for a in attempts if a["eval_status"] == EVAL_STATUS_PASS]
        if fails and passes:
            pairs.append({
                "stem": stem,
                "fail_attempt": fails[-1],
                "pass_attempt": passes[-1],
            })
    return pairs


def get_eval_corpus_summary(work_dir: str | Path) -> dict:
    """Thống kê gọn tình trạng kho `work/eval_corpus.sqlite`."""
    db_path = eval_corpus_path(work_dir)
    if not db_path.is_file():
        return {
            "exists": False,
            "db_path": str(db_path),
            "reports_count": 0,
            "total_samples": 0,
            "verified_pass": 0,
            "verified_fail": 0,
            "ungraded": 0,
            "pass_rate": 0.0,
            "paired_improvements": 0,
            "reports": [],
        }

    with _CORPUS_LOCK:
        conn = _connect(db_path)
        try:
            reports = [dict(r) for r in conn.execute("SELECT * FROM eval_reports ORDER BY imported_at DESC").fetchall()]
            counts_raw = conn.execute(
                """
                SELECT eval_status, COUNT(DISTINCT stem) AS cnt
                FROM eval_samples
                GROUP BY eval_status
                """
            ).fetchall()
            cnt_map = {r["eval_status"]: int(r["cnt"]) for r in counts_raw}
            total_rows = int(conn.execute("SELECT COUNT(*) FROM eval_samples").fetchone()[0])
        finally:
            conn.close()

    vp = cnt_map.get(EVAL_STATUS_PASS, 0)
    vf = cnt_map.get(EVAL_STATUS_FAIL, 0)
    ug = cnt_map.get(EVAL_STATUS_UNGRADED, 0)
    graded = vp + vf
    return {
        "exists": True,
        "db_path": str(db_path),
        "reports_count": len(reports),
        "total_samples": total_rows,
        "verified_pass": vp,
        "verified_fail": vf,
        "ungraded": ug,
        "pass_rate": round(vp / graded, 4) if graded else 0.0,
        "paired_improvements": len(get_paired_improvements(work_dir)),
        "reports": reports,
    }


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return round((s[mid - 1] + s[mid]) / 2.0, 4) if (n % 2 == 0) else round(s[mid], 4)


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = max(0, min(len(s) - 1, int(round((len(s) - 1) * q))))
    return round(s[idx], 4)


def _rank_average(xs: list[float]) -> list[float]:
    n = len(xs)
    order = sorted(range(n), key=lambda i: xs[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg_r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_r
        i = j + 1
    return ranks


def _spearman_corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 5 or len(ys) != n:
        return None
    rx = _rank_average(xs)
    ry = _rank_average(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx <= 0.0 or dy <= 0.0:
        return None
    return round(num / (dx * dy), 4)


def _univariate_auc(pos_vals: list[float], neg_vals: list[float]) -> float | None:
    """Tính ROC-AUC 1 chiều (Mann-Whitney U): AUC > 0.5 nghĩa là `pos` có xu hướng lớn hơn `neg`."""
    n1, n0 = len(pos_vals), len(neg_vals)
    if n1 < 3 or n0 < 3:
        return None
    combined = [(v, 1) for v in pos_vals] + [(v, 0) for v in neg_vals]
    ranks = _rank_average([c[0] for c in combined])
    r1 = sum(r for r, (_, lbl) in zip(ranks, combined) if lbl == 1)
    u1 = r1 - (n1 * (n1 + 1)) / 2.0
    return round(u1 / (n1 * n0), 4)


def _compress_bucket(c: float | None) -> str:
    if c is None:
        return "(không rõ)"
    if c < 0.20:
        return "<20%"
    if c < 0.25:
        return "20-25%"
    if c < 0.30:
        return "25-30%"
    if c < 0.35:
        return "30-35%"
    if c < 0.40:
        return "35-40%"
    if c < 0.45:
        return "40-45%"
    return ">=45%"


def _ext_words_bucket(w: int | None) -> str:
    if w is None or w <= 0:
        return "(không rõ)"
    if w < 250:
        return "<250 từ"
    if w < 350:
        return "250-349 từ"
    if w < 420:
        return "350-419 từ"
    if w < 500:
        return "420-499 từ"
    if w < 700:
        return "500-699 từ"
    return ">=700 từ"


def _bt_bucket(r: float | None) -> str:
    if r is None or r <= 0:
        return "(không rõ)"
    if r < 0.45:
        return "<45%"
    if r < 0.55:
        return "45-55%"
    if r < 0.62:
        return "55-62%"
    if r <= 0.70:
        return "62-70%"
    return ">70%"


def build_corpus_analysis(work_dir: str | Path, *, report_id: str | None = None) -> dict:
    """Phân tích định lượng toàn diện tập `verified_pass` vs `verified_fail` trong `work/eval_corpus.sqlite`."""
    samples = load_eval_samples(work_dir, report_id=report_id, statuses=(EVAL_STATUS_PASS, EVAL_STATUS_FAIL))
    passed = [s for s in samples if s["eval_status"] == EVAL_STATUS_PASS]
    failed = [s for s in samples if s["eval_status"] == EVAL_STATUS_FAIL]
    n_tot = len(samples)
    pass_rate = round(len(passed) / n_tot, 4) if n_tot else 0.0

    metric_cnt: Counter[str] = Counter()
    combo_cnt: Counter[str] = Counter()
    for s in failed:
        fms = s.get("failed_metrics") or []
        for m in fms:
            metric_cnt[m] += 1
        combo_cnt[", ".join(sorted(fms)) if fms else "(không rõ)"] += 1

    def _group_breakdown(key_fn, *, order: list[str] | None = None) -> list[dict]:
        acc: dict[str, dict] = {}
        for s in samples:
            k = str(key_fn(s))
            row = acc.setdefault(
                k,
                {
                    "key": k,
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "rouge_fail": 0,
                    "geval_fail": 0,
                    "bartscore_fail": 0,
                },
            )
            row["total"] += 1
            if s["eval_status"] == EVAL_STATUS_PASS:
                row["passed"] += 1
            else:
                row["failed"] += 1
                fms = set(s.get("failed_metrics") or [])
                if "rouge" in fms:
                    row["rouge_fail"] += 1
                if "geval" in fms:
                    row["geval_fail"] += 1
                if "bartscore" in fms:
                    row["bartscore_fail"] += 1
        rows = list(acc.values())
        for r in rows:
            t = r["total"]
            r["pass_rate"] = round(r["passed"] / t, 4) if t else 0.0
            r["rouge_fail_rate"] = round(r["rouge_fail"] / t, 4) if t else 0.0
            r["geval_fail_rate"] = round(r["geval_fail"] / t, 4) if t else 0.0
        if order is not None:
            rank = {k: i for i, k in enumerate(order)}
            rows.sort(key=lambda r: (rank.get(r["key"], 999), r["key"]))
        else:
            rows.sort(key=lambda r: (-r["failed"], -r["total"], r["key"]))
        return rows

    by_style = _group_breakdown(lambda s: s.get("style") or "(chưa rõ)")
    by_length = _group_breakdown(
        lambda s: s.get("length_bucket") or length_bucket(s.get("total_words") or 0),
        order=["<500", "500-999", "1000-1499", "1500-2499", "2500-3999", ">=4000"],
    )
    by_compress = _group_breakdown(
        lambda s: _compress_bucket(s.get("compress")),
        order=["<20%", "20-25%", "25-30%", "30-35%", "35-40%", "40-45%", ">=45%", "(không rõ)"],
    )
    by_ext_words = _group_breakdown(
        lambda s: _ext_words_bucket(s.get("extract_words")),
        order=["<250 từ", "250-349 từ", "350-419 từ", "420-499 từ", "500-699 từ", ">=700 từ", "(không rõ)"],
    )
    by_ratio_bt = _group_breakdown(
        lambda s: _bt_bucket(s.get("ratio_bt")),
        order=["<45%", "45-55%", "55-62%", "62-70%", ">70%", "(không rõ)"],
    )
    by_batch = _group_breakdown(lambda s: s.get("batch_folder") or "(gốc)")
    by_batch.sort(key=lambda r: r["key"])
    by_query = _group_breakdown(lambda s: "Có query" if s.get("has_query") else "Không query")
    by_sane_ai = _group_breakdown(
        lambda s: "Có ai_extract chuẩn" if (s.get("features") or {}).get("has_sane_ai_extract") else "Không có ai_extract chuẩn"
    )

    def _crit_bucket(s: dict) -> str:
        f = s.get("features") or {}
        ca = int(f.get("critical_added") or 0)
        th = int(f.get("critical_title_hits") or 0)
        if ca >= 3 or th > 0:
            return ">=3 cụm hoặc tiêu đề"
        if ca >= 1:
            return "1-2 cụm"
        return "0 cụm"

    by_critical = _group_breakdown(_crit_bucket, order=["0 cụm", "1-2 cụm", ">=3 cụm hoặc tiêu đề"])

    # Phân tích tách biệt đặc trưng (Univariate AUC & p25/med/p75) cho ROUGE-fail và G-Eval-fail
    rouge_fails = [s for s in failed if "rouge" in (s.get("failed_metrics") or [])]
    rouge_pass_pool = [s for s in samples if "rouge" not in (s.get("failed_metrics") or [])]
    geval_fails = [s for s in failed if "geval" in (s.get("failed_metrics") or [])]
    geval_pass_pool = [s for s in samples if "geval" not in (s.get("failed_metrics") or [])]

    def _feature_separation(fail_list: list[dict], ok_list: list[dict], feat_keys: list[str]) -> list[dict]:
        rows: list[dict] = []
        for fk in feat_keys:
            f_vals = [float(v) for s in fail_list if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
            o_vals = [float(v) for s in ok_list if isinstance((v := (s.get("features") or {}).get(fk)), (int, float))]
            auc = _univariate_auc(f_vals, o_vals)
            if auc is None:
                continue
            rows.append({
                "feature": fk,
                "auc_fail_higher": auc,
                "strength": round(abs(auc - 0.5) * 2.0, 4),
                "direction": "fail_cao_hon" if auc >= 0.5 else "fail_thap_hon",
                "fail_n": len(f_vals),
                "ok_n": len(o_vals),
                "fail_median": _median(f_vals),
                "ok_median": _median(o_vals),
                "ok_p25": _quantile(o_vals, 0.25),
                "ok_p75": _quantile(o_vals, 0.75),
            })
        rows.sort(key=lambda r: -r["strength"])
        return rows

    rouge_feature_keys = [
        "total_words", "extract_words", "compress", "r2_est_current", "r2_vs_ai_extract",
        "r2_vs_ai_extract_raw", "r2_vs_ai_precision", "r2_vs_ai_recall", "r2_global", "r2_submodular",
        "ai_extract_compress", "has_sane_ai_extract", "matched_unit_ratio", "excerpt_unit_ratio",
        "lead1_selected", "lead3_selected_ratio", "q1_word_share", "q2_word_share", "q3_word_share",
        "q4_word_share", "heading_selected_ratio", "ocr_noise_count", "seq_gap_count",
    ]
    geval_feature_keys = [
        "total_words", "extract_words", "abstract_words", "compress", "ratio_bt", "edit_length_ratio",
        "bart_est_current", "uni_src_cov", "uni_ext_cov", "bi_src_cov", "bi_ext_cov",
        "novel_word_ratio", "novel_bigram_ratio", "jaccard_vs_ai_abstract", "bigram_f1_vs_ai_abstract",
        "critical_added", "critical_title_hits", "quote_pair_count", "third_person_markers",
        "missing_nums_count", "paragraph_count", "line_count", "sentence_count", "avg_sent_words",
        "has_title_line", "bullet_line_count", "local_error_count", "local_warning_count",
    ]

    rouge_sep = _feature_separation(rouge_fails, rouge_pass_pool, rouge_feature_keys)
    geval_sep = _feature_separation(geval_fails, geval_pass_pool, geval_feature_keys)

    # Tương quan Spearman trên các bài có `rouge_real` (229 bài lỗi)
    rouge_corrs: list[dict] = []
    for fk in (
        "compress", "extract_words", "total_words", "r2_est_current", "r2_vs_ai_extract",
        "r2_vs_ai_extract_raw", "r2_vs_ai_precision", "r2_vs_ai_recall", "r2_global", "r2_submodular",
        "lead3_selected_ratio", "q1_word_share", "matched_unit_ratio", "excerpt_unit_ratio",
    ):
        xs: list[float] = []
        ys: list[float] = []
        for s in failed:
            rv = s.get("rouge_real")
            fv = (s.get("features") or {}).get(fk)
            if isinstance(rv, (int, float)) and isinstance(fv, (int, float)):
                xs.append(float(fv))
                ys.append(float(rv))
        rho = _spearman_corr(xs, ys)
        if rho is not None:
            rouge_corrs.append({"feature": fk, "n": len(xs), "spearman_with_rouge_real": rho})
    rouge_corrs.sort(key=lambda r: -abs(r["spearman_with_rouge_real"]))

    # Backtest bộ kiểm tra cơ học hiện hành (sau BUG-151..154) trên 678 Đạt vs 229 Trượt
    def _check_backtest(subset: list[dict]) -> dict:
        err_any = 0
        warn_any = 0
        err_code_cnt: Counter[str] = Counter()
        warn_code_cnt: Counter[str] = Counter()
        for s in subset:
            f = s.get("features") or {}
            ec = f.get("local_error_codes") or []
            wc = f.get("local_warning_codes") or []
            if ec:
                err_any += 1
            if wc:
                warn_any += 1
            for c in ec:
                err_code_cnt[c] += 1
            for c in wc:
                warn_code_cnt[c] += 1
        n = len(subset)
        return {
            "total": n,
            "caught_by_error": err_any,
            "caught_by_error_rate": round(err_any / n, 4) if n else 0.0,
            "caught_by_error_or_warn": sum(
                1
                for s in subset
                if ((s.get("features") or {}).get("local_error_codes") or (s.get("features") or {}).get("local_warning_codes"))
            ),
            "top_errors": dict(err_code_cnt.most_common(12)),
            "top_warnings": dict(warn_code_cnt.most_common(12)),
        }

    backtest_current_checks = {
        "on_verified_pass": _check_backtest(passed),
        "on_verified_fail_all": _check_backtest(failed),
        "on_rouge_fail": _check_backtest(rouge_fails),
        "on_geval_fail": _check_backtest(geval_fails),
    }

    # Ma trận (style × length_bucket) cho vùng ngọt
    sweet_spot_matrix: list[dict] = []
    seg_groups: dict[tuple[str, str], list[dict]] = {}
    for s in samples:
        key = (s.get("style") or "(chưa rõ)", s.get("length_bucket") or length_bucket(s.get("total_words") or 0))
        seg_groups.setdefault(key, []).append(s)
    for (st_name, lb_name), items in sorted(seg_groups.items()):
        p_items = [x for x in items if x["eval_status"] == EVAL_STATUS_PASS]
        f_items = [x for x in items if x["eval_status"] == EVAL_STATUS_FAIL]
        p_ext = [float(x["extract_words"]) for x in p_items if x.get("extract_words")]
        p_comp = [float(x["compress"]) for x in p_items if x.get("compress") is not None]
        p_bt = [float(x["ratio_bt"]) for x in p_items if x.get("ratio_bt") is not None]
        sweet_spot_matrix.append({
            "style": st_name,
            "length_bucket": lb_name,
            "total": len(items),
            "passed": len(p_items),
            "failed": len(f_items),
            "pass_rate": round(len(p_items) / len(items), 4) if items else 0.0,
            "pass_ext_p25": _quantile(p_ext, 0.25),
            "pass_ext_med": _median(p_ext),
            "pass_ext_p75": _quantile(p_ext, 0.75),
            "pass_comp_med": _median(p_comp),
            "pass_bt_med": _median(p_bt),
        })

    return {
        "overview": {
            "total_graded": n_tot,
            "verified_pass": len(passed),
            "verified_fail": len(failed),
            "pass_rate": pass_rate,
            "rouge_fail_count": len(rouge_fails),
            "geval_fail_count": len(geval_fails),
            "by_metric": dict(metric_cnt.most_common()),
            "by_metric_combo": dict(combo_cnt.most_common()),
        },
        "by_style": by_style,
        "by_length_bucket": by_length,
        "by_compress": by_compress,
        "by_extract_words": by_ext_words,
        "by_ratio_bt": by_ratio_bt,
        "by_critical_framing": by_critical,
        "by_query": by_query,
        "by_sane_ai_extract": by_sane_ai,
        "by_batch_folder": by_batch,
        "rouge_feature_separation": rouge_sep[:15],
        "geval_feature_separation": geval_sep[:15],
        "rouge_spearman_correlations": rouge_corrs[:12],
        "backtest_current_checks": backtest_current_checks,
        "sweet_spot_matrix": sweet_spot_matrix,
    }


def render_corpus_analysis_markdown(analysis: dict, *, title: str = "Báo cáo Phân tích Định lượng Tập Đạt vs Không Đạt") -> str:
    """Sinh báo cáo Markdown chi tiết từ kết quả `build_corpus_analysis`."""
    ov = analysis["overview"]
    lines = [
        f"# {title}",
        "",
        f"- **Tổng bài đã chấm có `.docx`:** **{ov['total_graded']}** | Đạt: **{ov['verified_pass']}** (**{ov['pass_rate']:.2%}**) | Không đạt: **{ov['verified_fail']}** ({1.0 - ov['pass_rate']:.2%})",
        f"- **Phân rã tổ hợp tiêu chí trượt:** " + ", ".join(f"`{k}`: {v}" for k, v in (ov.get("by_metric_combo") or {}).items()),
        "",
    ]

    def _tbl(heading: str, rows: list[dict], first_col: str) -> None:
        if not rows:
            return
        lines.append(f"## {heading}")
        lines.append(f"| {first_col} | Tổng | Đạt | Trượt | Tỷ lệ Đạt | Trượt ROUGE | Trượt G-Eval |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for r in rows:
            lines.append(
                f"| {r['key']} | {r['total']} | {r['passed']} | {r['failed']} | "
                f"**{r['pass_rate']:.1%}** | {r['rouge_fail']} ({r['rouge_fail_rate']:.1%}) | "
                f"{r['geval_fail']} ({r['geval_fail_rate']:.1%}) |"
            )
        lines.append("")

    _tbl("1. Theo phong cách chức năng", analysis["by_style"], "Phong cách")
    _tbl("2. Theo bậc độ dài văn bản gốc", analysis["by_length_bucket"], "Độ dài gốc (từ)")
    _tbl("3. Theo tỷ lệ nén (compress)", analysis["by_compress"], "Mức nén")
    _tbl("4. Theo số từ trích chọn (extract_words)", analysis["by_extract_words"], "Số từ trích chọn")
    _tbl("5. Theo tỷ lệ B/T (abstract/extract)", analysis["by_ratio_bt"], "Tỷ lệ B/T")
    _tbl("6. Theo mật độ cụm phê phán ngoài bản gốc", analysis["by_critical_framing"], "Cụm phê phán thêm")
    _tbl("7. Theo trạng thái gợi ý ai_extract", analysis["by_sane_ai_extract"], "Gợi ý AI")
    _tbl("8. Theo từng ngày nộp bài", analysis["by_batch_folder"], "Thư mục ngày")

    def _sep_tbl(heading: str, rows: list[dict]) -> None:
        if not rows:
            return
        lines.append(f"## {heading}")
        lines.append("| Đặc trưng | AUC (Fail > OK) | Độ mạnh | Chiều lệch | Trung vị Trượt | Trung vị Đạt (p25–p75) |")
        lines.append("|---|---:|---:|---|---:|---:|")
        for r in rows[:12]:
            dir_vi = "Trượt CAO hơn" if r["direction"] == "fail_cao_hon" else "Trượt THẤP hơn"
            lines.append(
                f"| `{r['feature']}` | {r['auc_fail_higher']:.3f} | {r['strength']:.3f} | {dir_vi} | "
                f"{r['fail_median']} | {r['ok_median']} ({r['ok_p25']}–{r['ok_p75']}) |"
            )
        lines.append("")

    _sep_tbl("9. Top đặc trưng phân tách mạnh nhất cho lỗi ROUGE-2", analysis["rouge_feature_separation"])
    _sep_tbl("10. Top đặc trưng phân tách mạnh nhất cho lỗi G-Eval", analysis["geval_feature_separation"])

    if analysis.get("rouge_spearman_correlations"):
        lines.append("## 11. Tương quan Spearman với điểm `rouge` thật (trên tập bài trượt)")
        lines.append("| Đặc trưng | Số mẫu | Spearman ρ |")
        lines.append("|---|---:|---:|")
        for r in analysis["rouge_spearman_correlations"]:
            lines.append(f"| `{r['feature']}` | {r['n']} | **{r['spearman_with_rouge_real']:+.3f}** |")
        lines.append("")

    bt = analysis.get("backtest_current_checks") or {}
    if bt:
        lines.append("## 12. Backtest bộ kiểm tra cơ học hiện hành (sau BUG-151..154)")
        lines.append("| Nhóm bài | Tổng | Bắt được bằng ERROR | Tỷ lệ bắt ERROR | Top mã lỗi / cảnh báo |")
        lines.append("|---|---:|---:|---:|---|")
        for label_vi, key in (
            ("Đạt thật (False Positive check)", "on_verified_pass"),
            ("Tất cả Không đạt", "on_verified_fail_all"),
            ("Trượt ROUGE-2", "on_rouge_fail"),
            ("Trượt G-Eval", "on_geval_fail"),
        ):
            item = bt.get(key) or {}
            top_e = ", ".join(f"`{k}`:{v}" for k, v in list((item.get("top_errors") or {}).items())[:4])
            top_w = ", ".join(f"`{k}`:{v}" for k, v in list((item.get("top_warnings") or {}).items())[:4])
            desc = (f"ERR: {top_e}" if top_e else "ERR: 0") + (f" | WARN: {top_w}" if top_w else "")
            lines.append(
                f"| {label_vi} | {item.get('total', 0)} | {item.get('caught_by_error', 0)} | "
                f"{item.get('caught_by_error_rate', 0.0):.1%} | {desc} |"
            )
        lines.append("")

    return "\n".join(lines)
