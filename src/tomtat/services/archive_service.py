"""Dịch vụ lưu kho batch theo ngày (`archive/`) và đối chiếu báo cáo chấm điểm / khôi phục bài không đạt."""
from __future__ import annotations

import ast
from collections import Counter
import copy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Iterable

import openpyxl

from ..checks import SUSPICIOUS_DECISION_INVALID, run_checks
from ..config import Config, get_llm_provider, get_openai_compat_config
from ..memory import sync_eval_failed_flags
from ..pipeline.stale import _add_flag
from ..pipeline.steps import _strip_judge_flags
from ..state import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_EXPORTED,
    STATUS_PENDING,
    FileWorkspace,
    now_iso,
    read_json,
    write_json_atomic,
)
from ..textutil import count_words, find_excessive_critical_framing, nfc
from ..units import compute_budget
from .batch_service import resolve_files

ARCHIVE_SCHEMA_VERSION = 1
ARCHIVE_INDEX_FILENAME = "index.json"
BATCH_META_FILENAME = "batch_meta.json"
PREV_EVAL_FLAG_PREFIX = "[Chấm điểm đợt trước]"

_ARCHIVE_LOCK = threading.RLock()
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_TAG_RE = re.compile(r"[^0-9A-Za-z_-]+")
_SAFE_BATCH_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,79}$")
_SAFE_STEM_RE = re.compile(r"^[0-9A-Za-zÀ-ỹđĐ._ -]{1,180}$")
_LOI_STEM_RE = re.compile(r"^([SM]\d+[A-Za-z0-9_-]*)\b\s*(.*)$")


def _clean_stem(raw: str) -> str:
    s = Path(str(raw or "").strip()).stem.strip()
    if not s or "/" in s or "\\" in s or ".." in s or not _SAFE_STEM_RE.match(s):
        return ""
    return s


_VI_ASCII_MAP = str.maketrans(
    "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ",
    "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd"
    "AAAAAAAAAAAAAAAAAEEEEEEEEEEEIIIIIOOOOOOOOOOOOOOOOOUUUUUUUUUUUYYYYYD",
)
_BATCH_DATE_TAG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:-\d+file)?(?:_(.+))?$")


def _normalize_date_and_tag(batch_date: str | None = None, tag: str = "") -> tuple[str, str]:
    """Chuẩn hóa cặp `(date_part, clean_tag)` dùng làm khóa gộp cùng ngày/cùng nhãn."""
    raw_date = str(batch_date or "").strip()
    if raw_date:
        if not _DATE_RE.match(raw_date):
            raise ValueError(f"Ngày batch không hợp lệ '{raw_date}' (cần định dạng YYYY-MM-DD).")
        date_part = raw_date
    else:
        date_part = datetime.now().strftime("%Y-%m-%d")

    raw_tag = nfc(str(tag or "")).strip()
    if not raw_tag:
        return date_part, ""
    ascii_tag = raw_tag.translate(_VI_ASCII_MAP)
    clean_tag = _SAFE_TAG_RE.sub("_", ascii_tag).strip("_-")[:40]
    return date_part, clean_tag


def _sanitize_custom_batch_id(raw: str) -> str:
    """Chuẩn hóa và kiểm tra tên thư mục batch do người dùng tự nhập/đổi tên."""
    text = nfc(str(raw or "")).strip()
    if not text:
        raise ValueError("Tên thư mục batch không được để trống.")
    if "/" in text or "\\" in text or ".." in text:
        raise ValueError("Tên thư mục batch không được chứa '/', '\\' hoặc '..'.")
    ascii_text = text.translate(_VI_ASCII_MAP)
    clean = re.sub(r"[^0-9A-Za-z._-]+", "_", ascii_text)
    clean = re.sub(r"_+", "_", clean).strip("._-")[:80]
    return _validate_batch_id(clean)


def _extract_date_and_tag_from_batch_id(bid: str, *, fallback_date: str = "") -> tuple[str, str]:
    """Suy ra `(date, tag)` từ tên thư mục batch (vd `2026-12-10-120file_dot18` -> `('2026-12-10', 'dot18')`)."""
    m = _BATCH_DATE_TAG_RE.match(str(bid or "").strip())
    if m:
        return m.group(1), (m.group(2) or "")
    prefix = str(bid or "")[:10]
    if _DATE_RE.match(prefix):
        return prefix, ""
    fb = str(fallback_date or "").strip()
    if fb and _DATE_RE.match(fb):
        return fb, ""
    return datetime.now().strftime("%Y-%m-%d"), ""


def normalize_batch_id(
    batch_date: str | None = None,
    tag: str = "",
    *,
    file_count: int | None = None,
) -> str:
    """Chuẩn hóa mã thư mục batch theo dạng `YYYY-MM-DD-<N>file` hoặc `YYYY-MM-DD-<N>file_<nhãn>`."""
    date_part, clean_tag = _normalize_date_and_tag(batch_date=batch_date, tag=tag)
    base = f"{date_part}-{max(0, int(file_count))}file" if file_count is not None else date_part
    if not clean_tag:
        return base
    return f"{base}_{clean_tag}"


def _validate_batch_id(batch_id: str) -> str:
    bid = str(batch_id or "").strip()
    if not bid or ".." in bid or "/" in bid or "\\" in bid or not _SAFE_BATCH_ID_RE.match(bid):
        raise ValueError(f"Mã batch không hợp lệ: {batch_id!r}")
    return bid


def _compute_stem_fingerprint(
    inp_path: Path,
    out_path: Path,
    units_path: Path,
    state_path: Path,
) -> str:
    """Tính dấu vân tay SHA-256 nội dung cốt lõi của một bài (input, output, units, state) để nhận diện bản đã lưu kho."""
    h = hashlib.sha256()
    for role, p in (("input", inp_path), ("output", out_path), ("units", units_path)):
        h.update(role.encode("ascii"))
        if p.is_file():
            try:
                raw = p.read_bytes()
            except OSError:
                raw = b""
            h.update(f":{len(raw)}:".encode("ascii"))
            h.update(raw)
        else:
            h.update(b":MISSING:")

    h.update(b"state:")
    st = read_json(state_path) if state_path.is_file() else None
    if isinstance(st, dict):
        canonical_state = {
            "status": str(st.get("status") or ""),
            "style": str((st.get("label") or {}).get("value") or ""),
            "extract_text": str((st.get("extract") or {}).get("text") or ""),
            "extract_selections": (st.get("extract") or {}).get("selections") or {},
            "extract_excerpts": (st.get("extract") or {}).get("excerpts") or {},
            "abstract_text": str((st.get("abstract") or {}).get("text") or ""),
            "suspicious_decision": str(st.get("suspicious_decision") or ""),
            "suspicious_note": str(st.get("suspicious_note") or ""),
        }
        st_bytes = json.dumps(canonical_state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        h.update(f"{len(st_bytes)}:".encode("ascii"))
        h.update(st_bytes)
    else:
        h.update(b"MISSING")
    return h.hexdigest()[:32]


def _safe_git_commit(root: Path) -> str:
    if not (root / ".git").exists():
        return ""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _prompt_hashes(prompts_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not prompts_dir.is_dir():
        return out
    for p in sorted(prompts_dir.rglob("*.md")):
        if not p.is_file():
            continue
        rel = p.relative_to(prompts_dir).as_posix()
        try:
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
        except OSError:
            continue
    return out


def _sanitized_config_snapshot(cfg: Config) -> dict:
    """Chụp gọn các thông số quyết định chất lượng (tuyệt đối không lưu API key hay cookie)."""
    prov = get_llm_provider(cfg)
    oc = get_openai_compat_config(cfg)
    g = cfg.get("gemini") or {}
    snap = {
        "llm_provider": prov,
        "combine_label_extract": bool(cfg.get("combine_label_extract", True)),
        "extract": copy.deepcopy(cfg.get("extract") or {}),
        "abstract": copy.deepcopy(cfg.get("abstract") or {}),
        "grading": copy.deepcopy(cfg.get("grading") or {}),
        "judge": copy.deepcopy(cfg.get("judge") or {}),
    }
    if prov == "openai_compat":
        snap["model_primary"] = oc.get("model", "")
        snap["fallback_models"] = list(oc.get("fallback_models") or [])
        snap["model_by_step"] = copy.deepcopy(oc.get("model_by_step") or {})
        snap["reasoning_effort"] = copy.deepcopy(oc.get("reasoning_effort") or {})
        snap["endpoint_count"] = len(oc.get("base_urls") or [])
    else:
        snap["model_primary"] = g.get("model", "")
        snap["fallback_models"] = list(g.get("fallback_models") or [])
        snap["model_by_step"] = copy.deepcopy(g.get("model_by_step") or {})
        snap["thinking_level"] = copy.deepcopy(g.get("thinking_level") or {})
    return snap


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def _is_archivable_state(
    st: dict,
    *,
    include_drafts: bool = False,
    for_auto_delete: bool = False,
) -> bool:
    """Quyết định một file có đủ điều kiện đưa vào kho `archive/` hay không.

    - Luôn loại bỏ file đã đánh dấu hủy bài (`suspicious_decision == 'invalid'`).
    - File đã duyệt / đã xuất luôn đủ điều kiện.
    - File có nháp (extract hoặc abstract không trống) đủ điều kiện khi `include_drafts=True`
      hoặc khi tự động sao lưu trước lúc xóa (`for_auto_delete=True`).
    - File chưa xử lý (trống cả trích chọn lẫn biên soạn) không đưa vào kho.
    """
    if not isinstance(st, dict):
        return False
    if st.get("suspicious_decision") == SUSPICIOUS_DECISION_INVALID:
        return False
    status = str(st.get("status") or STATUS_PENDING)
    if status in (STATUS_APPROVED, STATUS_EXPORTED):
        return True
    if include_drafts or for_auto_delete:
        ext_txt = str((st.get("extract") or {}).get("text") or "").strip()
        ab_txt = str((st.get("abstract") or {}).get("text") or "").strip()
        return bool(ext_txt or ab_txt)
    return False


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
    out: list[str] = []
    for part in cleaned.split(","):
        tok = part.strip().strip("'\"").strip().lower()
        if tok:
            out.append(tok)
    return out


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


def parse_stems_text(raw: str | Iterable[str] | None) -> list[str]:
    """Tách danh sách stem sạch từ chuỗi nhập tay (xuống dòng, dấu phẩy, chấm phẩy, khoảng trắng)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        tokens = re.split(r"[\r\n,;\t ]+", raw)
    else:
        tokens = []
        for item in raw:
            tokens.extend(re.split(r"[\r\n,;\t ]+", str(item or "")))
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        st = _clean_stem(tok)
        if st and st not in seen:
            seen.add(st)
            out.append(st)
    return out


def _compress_bucket(val: float | None) -> str:
    if val is None:
        return "(không rõ)"
    if val < 0.20:
        return "<20%"
    if val < 0.25:
        return "20-25%"
    if val < 0.30:
        return "25-30%"
    if val < 0.35:
        return "30-35%"
    if val < 0.40:
        return "35-40%"
    if val < 0.45:
        return "40-45%"
    return ">=45%"


def _extract_words_bucket(val: int | None) -> str:
    if val is None or val <= 0:
        return "(không rõ)"
    if val < 250:
        return "<250 từ"
    if val < 350:
        return "250-349 từ"
    if val < 420:
        return "350-419 từ"
    if val < 500:
        return "420-499 từ"
    return ">=500 từ"


class ArchiveService:
    """Quản lý kho lưu trữ batch hằng ngày (`archive/`) và đối chiếu báo cáo chấm điểm."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    @property
    def archive_dir(self) -> Path:
        return self.cfg.archive_dir

    @property
    def index_path(self) -> Path:
        return self.archive_dir / ARCHIVE_INDEX_FILENAME

    def _default_index(self) -> dict:
        return {
            "schema_version": ARCHIVE_SCHEMA_VERSION,
            "updated_at": None,
            "batches": {},
            "stems": {},
        }

    def _load_index_unlocked(self) -> dict:
        raw = read_json(self.index_path)
        if isinstance(raw, dict) and isinstance(raw.get("batches"), dict) and isinstance(raw.get("stems"), dict):
            return raw
        return self._default_index()

    def _save_index_unlocked(self, index: dict) -> dict:
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        index["schema_version"] = ARCHIVE_SCHEMA_VERSION
        index["updated_at"] = now_iso()
        write_json_atomic(self.index_path, index)
        return index

    def _rebuild_index_from_disk_unlocked(self) -> dict:
        """Tái tạo sạch `archive/index.json` từ toàn bộ `archive/*/batch_meta.json`."""
        idx = self._default_index()
        if not self.archive_dir.is_dir():
            return idx

        batch_metas: list[tuple[str, dict]] = []
        for d in sorted(self.archive_dir.iterdir()):
            if not d.is_dir():
                continue
            meta = read_json(d / BATCH_META_FILENAME)
            if isinstance(meta, dict) and (meta.get("batch_id") or isinstance(meta.get("files"), dict)):
                batch_metas.append((d.name, meta))

        # Sắp xếp mới nhất trước theo (updated_at, batch_id)
        batch_metas.sort(
            key=lambda kv: (str(kv[1].get("updated_at") or ""), kv[0]),
            reverse=True,
        )

        for bid, meta in batch_metas:
            bdir = self.archive_dir / bid
            files_map = meta.get("files") if isinstance(meta.get("files"), dict) else {}
            styles_cnt = Counter(
                str(v.get("style") or "") for v in files_map.values() if isinstance(v, dict) and v.get("style")
            )
            models_cnt = Counter(
                str(v.get("model_used") or "")
                for v in files_map.values()
                if isinstance(v, dict) and v.get("model_used")
            )
            compress_vals = [
                float(v["compress"])
                for v in files_map.values()
                if isinstance(v, dict) and isinstance(v.get("compress"), (int, float))
            ]
            avg_comp = round(sum(compress_vals) / len(compress_vals), 4) if compress_vals else None
            idx["batches"][bid] = {
                "batch_id": bid,
                "date": meta.get("date") or bid[:10],
                "tag": meta.get("tag") or "",
                "note": meta.get("note") or "",
                "created_at": meta.get("created_at"),
                "updated_at": meta.get("updated_at"),
                "file_count": len(files_map),
                "approved_count": sum(
                    1
                    for v in files_map.values()
                    if isinstance(v, dict) and v.get("status") in (STATUS_APPROVED, STATUS_EXPORTED)
                ),
                "draft_count": sum(
                    1
                    for v in files_map.values()
                    if isinstance(v, dict) and v.get("status") not in (STATUS_APPROVED, STATUS_EXPORTED)
                ),
                "avg_compress": avg_comp,
                "styles": dict(styles_cnt),
                "models": dict(models_cnt),
                "git_commit": meta.get("git_commit") or "",
                "llm_provider": (meta.get("config_snapshot") or {}).get("llm_provider") or "",
                "model_primary": (meta.get("config_snapshot") or {}).get("model_primary") or "",
                "size_bytes": _dir_size_bytes(bdir),
            }
            for stem, finfo in files_map.items():
                if not isinstance(finfo, dict):
                    continue
                hist = idx["stems"].setdefault(stem, [])
                hist.append({
                    "batch_id": bid,
                    "archived_at": finfo.get("archived_at") or meta.get("updated_at"),
                    "status": finfo.get("status") or "",
                    "style": finfo.get("style") or "",
                    "compress": finfo.get("compress"),
                    "ratio_bt": finfo.get("ratio_bt"),
                    "extract_words": finfo.get("extract_words"),
                    "total_words": finfo.get("total_words"),
                    "model_used": finfo.get("model_used") or "",
                    "has_input": bool(finfo.get("has_input")),
                    "has_output": bool(finfo.get("has_output")),
                    "content_sha256": str(finfo.get("content_sha256") or ""),
                })

        for stem, entries in idx["stems"].items():
            entries.sort(
                key=lambda x: (str(x.get("archived_at") or ""), str(x.get("batch_id") or "")),
                reverse=True,
            )

        return self._save_index_unlocked(idx)

    def _copy_if_exists(self, src: Path, dst: Path) -> bool:
        if not src.is_file():
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        return True

    def _build_file_archive_summary(
        self,
        stem: str,
        st: dict,
        units_data: dict | None,
        *,
        has_input: bool,
        has_output: bool,
        has_units: bool,
        has_state: bool,
        source: str,
        archived_at: str,
        content_sha256: str = "",
    ) -> dict:
        ext_d = st.get("extract") or {}
        ab_d = st.get("abstract") or {}
        lb_d = st.get("label") or {}
        chk = st.get("checks") or {}
        metrics = chk.get("metrics") or {}
        judge = st.get("judge") or {}

        tot_w = int(
            (units_data.get("budget") or {}).get("total_words")
            if isinstance(units_data, dict)
            else (metrics.get("total_words") or 0)
        )
        ext_txt = str(ext_d.get("text") or "")
        ab_txt = str(ab_d.get("text") or "")
        ext_w = int(ext_d.get("words") or (count_words(ext_txt) if ext_txt else 0))
        ab_w = int(ab_d.get("words") or (count_words(ab_txt) if ab_txt else 0))
        comp = round(ext_w / tot_w, 4) if tot_w > 0 and ext_w > 0 else metrics.get("compress")
        ratio_bt = round(ab_w / ext_w, 4) if ext_w > 0 and ab_w > 0 else metrics.get("ratio")
        model_used = (
            str(ab_d.get("model_used") or "")
            or str(ext_d.get("model_used") or "")
            or str(st.get("model_used") or "")
        )
        return {
            "stem": stem,
            "file": f"{stem}.docx",
            "status": str(st.get("status") or STATUS_PENDING),
            "style": str(lb_d.get("value") or ""),
            "total_words": tot_w,
            "extract_words": ext_w,
            "abstract_words": ab_w,
            "compress": comp,
            "ratio_bt": ratio_bt,
            "rouge2_est": metrics.get("rouge2_est") if metrics.get("rouge2_est") is not None else ext_d.get("rouge2_est"),
            "bartscore_est": metrics.get("bartscore_est"),
            "geval_est": metrics.get("geval_est"),
            "judge_avg": judge.get("average") if isinstance(judge, dict) else None,
            "judge_cons": judge.get("consistency") if isinstance(judge, dict) else None,
            "n_errors": int(chk.get("n_errors") or 0),
            "n_warnings": int(chk.get("n_warnings") or 0),
            "model_used": model_used,
            "has_input": has_input,
            "has_output": has_output,
            "has_units": has_units,
            "has_state": has_state,
            "source": source,
            "archived_at": archived_at,
            "content_sha256": content_sha256,
        }

    def _find_existing_batch_dir_unlocked(
        self,
        date_part: str,
        clean_tag: str,
    ) -> tuple[Path, dict] | tuple[None, None]:
        """Tìm thư mục batch đã tồn tại cùng `(date_part, clean_tag)` để gộp cùng ngày và cập nhật lại số file."""
        if not self.archive_dir.is_dir():
            return None, None
        matches: list[tuple[str, Path, dict]] = []
        for d in sorted(self.archive_dir.iterdir()):
            if not d.is_dir():
                continue
            meta = read_json(d / BATCH_META_FILENAME)
            if not isinstance(meta, dict):
                continue
            m_date = str(meta.get("date") or d.name[:10]).strip()
            m_tag = str(meta.get("tag") or "").strip()
            if m_date == date_part and m_tag == clean_tag:
                matches.append((str(meta.get("updated_at") or ""), d, meta))
        if not matches:
            return None, None
        matches.sort(key=lambda x: (x[0], x[1].name), reverse=True)
        return matches[0][1], matches[0][2]

    def _find_unchanged_archive_batch_unlocked(
        self,
        stem: str,
        current_fp: str,
        idx: dict,
    ) -> str:
        """Trả về `batch_id` nếu bản lưu mới nhất của `stem` trong `archive/` khớp hệt dấu vân tay hiện tại (không cần sao lưu trùng)."""
        if not current_fp:
            return ""
        entries = (idx.get("stems") or {}).get(stem) or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            bid = str(entry.get("batch_id") or "").strip()
            if not bid:
                continue
            bdir = self.archive_dir / bid
            if not bdir.is_dir():
                continue
            stored_fp = str(entry.get("content_sha256") or "").strip()
            if not stored_fp:
                # Tương thích ngược với các batch đã lưu trước khi có trường content_sha256
                stored_fp = _compute_stem_fingerprint(
                    bdir / "input" / f"{stem}.docx",
                    bdir / "output" / f"{stem}.docx",
                    bdir / "work" / stem / "units.json",
                    bdir / "work" / stem / "state.json",
                )
            # Chỉ so với bản lưu mới nhất còn tồn tại của stem
            return bid if stored_fp == current_fp else ""
        return ""

    def archive_batch(
        self,
        *,
        stems: list[str] | None = None,
        mode: str = "approved",
        include_drafts: bool = False,
        batch_date: str | None = None,
        tag: str = "",
        custom_batch_id: str = "",
        note: str = "",
        clear_after: bool = False,
        source: str = "manual",
        for_auto_delete: bool = False,
        skip_if_unchanged: bool = False,
    ) -> dict:
        """Lưu kho batch hiện tại vào `archive/YYYY-MM-DD-<N>file[_tag]/` hoặc tên tùy chỉnh `custom_batch_id`.

        - `mode="approved"` (mặc định): lưu các file đã duyệt/đã xuất (`include_drafts=True` để lưu kèm nháp).
        - `mode="all"`: lưu mọi file đủ điều kiện (`include_drafts=True`).
        - `stems`: giới hạn theo danh sách stem cụ thể.
        - `custom_batch_id`: tùy chọn chỉ định trực tiếp tên thư mục batch (bỏ qua quy tắc tự đặt tên).
        - `skip_if_unchanged=True`: bỏ qua các bài đã có bản sao lưu mới nhất trùng khớp 100% nội dung trong `archive/` (dùng cho lưới an toàn trước khi xóa).
        - Lưu nhiều lần trong cùng ngày (và cùng nhãn) tự gộp vào 1 thư mục batch và cập nhật tên thành `<N>file` mới nhất.
        - `clear_after=True`: sau khi lưu thành công, chỉ dọn đúng những file đã lưu vào kho khỏi `input/`, `output/`, `work/`.
        """
        eff_include_drafts = bool(include_drafts or mode == "all" or for_auto_delete)
        raw_custom = str(custom_batch_id or "").strip()
        fixed_batch_id = _sanitize_custom_batch_id(raw_custom) if raw_custom else ""
        if fixed_batch_id:
            fb_date = ""
            if batch_date and str(batch_date).strip():
                fb_date, _ = _normalize_date_and_tag(batch_date=batch_date, tag="")
            date_part, clean_tag = _extract_date_and_tag_from_batch_id(fixed_batch_id, fallback_date=fb_date)
        else:
            date_part, clean_tag = _normalize_date_and_tag(batch_date=batch_date, tag=tag)
        clean_note = nfc(str(note or "")).strip()[:500]
        now_ts = now_iso()

        with _ARCHIVE_LOCK:
            files_map = resolve_files(self.cfg)
            if stems is not None:
                wanted = parse_stems_text(stems)
                candidates = wanted
            else:
                candidates = sorted(files_map.keys())

            current_idx: dict = {"batches": {}, "stems": {}}
            if skip_if_unchanged and self.archive_dir.is_dir():
                if not self.index_path.exists():
                    current_idx = self._rebuild_index_from_disk_unlocked()
                else:
                    current_idx = self._load_index_unlocked()
                    disk_bids = {
                        d.name
                        for d in self.archive_dir.iterdir()
                        if d.is_dir() and (d / BATCH_META_FILENAME).is_file()
                    }
                    if disk_bids != set((current_idx.get("batches") or {}).keys()):
                        current_idx = self._rebuild_index_from_disk_unlocked()

            eligible: list[tuple[str, Path, Path, FileWorkspace, dict, str]] = []
            skipped_stems: list[dict] = []
            already_archived_stems: list[dict] = []

            for stem in candidates:
                inp_path = files_map.get(stem) or (self.cfg.input_dir / f"{stem}.docx")
                out_path = self.cfg.output_dir / f"{stem}.docx"
                ws = FileWorkspace(self.cfg.work_dir, inp_path)
                st = ws.load_state() if ws.state_path.exists() else {}

                if not _is_archivable_state(
                    st,
                    include_drafts=eff_include_drafts,
                    for_auto_delete=for_auto_delete,
                ):
                    reason = (
                        "huy_bai"
                        if st.get("suspicious_decision") == SUSPICIOUS_DECISION_INVALID
                        else (str(st.get("status") or STATUS_PENDING))
                    )
                    skipped_stems.append({"stem": stem, "reason": reason})
                    continue

                if not (inp_path.is_file() or out_path.is_file() or ws.units_path.is_file() or ws.state_path.is_file()):
                    skipped_stems.append({"stem": stem, "reason": "missing_files"})
                    continue

                fp = _compute_stem_fingerprint(inp_path, out_path, ws.units_path, ws.state_path)
                if skip_if_unchanged:
                    matched_bid = self._find_unchanged_archive_batch_unlocked(stem, fp, current_idx)
                    if matched_bid:
                        already_archived_stems.append({"stem": stem, "batch_id": matched_bid})
                        continue

                eligible.append((stem, inp_path, out_path, ws, st, fp))

            already_archived_batches = sorted({x["batch_id"] for x in already_archived_stems})
            if fixed_batch_id:
                cand_dir = self.archive_dir / fixed_batch_id
                if cand_dir.is_dir():
                    existing_dir = cand_dir
                    raw_m = read_json(cand_dir / BATCH_META_FILENAME)
                    existing_meta = raw_m if isinstance(raw_m, dict) else None
                else:
                    existing_dir, existing_meta = None, None
            else:
                existing_dir, existing_meta = self._find_existing_batch_dir_unlocked(date_part, clean_tag)
            if not eligible:
                fallback_id = (
                    fixed_batch_id
                    if fixed_batch_id
                    else (
                        existing_dir.name
                        if existing_dir is not None
                        else normalize_batch_id(date_part, clean_tag, file_count=0)
                    )
                )
                fallback_dir = existing_dir if existing_dir is not None else (self.archive_dir / fallback_id)
                return {
                    "ok": True,
                    "batch_id": fallback_id,
                    "batch_dir": str(fallback_dir),
                    "archived_count": 0,
                    "archived_stems": [],
                    "already_archived_count": len(already_archived_stems),
                    "already_archived_stems": already_archived_stems,
                    "already_archived_batches": already_archived_batches,
                    "skipped_count": len(skipped_stems),
                    "skipped_stems": skipped_stems,
                    "cleared_count": 0,
                    "cleared_stems": [],
                    "size_bytes": _dir_size_bytes(fallback_dir) if fallback_dir.exists() else 0,
                }

            existing_files = dict((existing_meta or {}).get("files") or {})
            projected_total = len(set(existing_files.keys()) | {item[0] for item in eligible})
            target_batch_id = (
                fixed_batch_id
                if fixed_batch_id
                else normalize_batch_id(date_part, clean_tag, file_count=projected_total)
            )
            batch_dir = existing_dir if existing_dir is not None else (self.archive_dir / target_batch_id)

            archived_stems: list[str] = []
            new_file_entries: dict[str, dict] = {}
            for stem, inp_path, out_path, ws, st, fp in eligible:
                has_input = self._copy_if_exists(inp_path, batch_dir / "input" / f"{stem}.docx")
                has_output = self._copy_if_exists(out_path, batch_dir / "output" / f"{stem}.docx")
                has_units = self._copy_if_exists(ws.units_path, batch_dir / "work" / stem / "units.json")
                has_state = self._copy_if_exists(ws.state_path, batch_dir / "work" / stem / "state.json")

                if not (has_input or has_output or has_units or has_state):
                    skipped_stems.append({"stem": stem, "reason": "missing_files"})
                    continue

                units_data = read_json(ws.units_path) if ws.units_path.exists() else None
                new_file_entries[stem] = self._build_file_archive_summary(
                    stem,
                    st,
                    units_data,
                    has_input=has_input,
                    has_output=has_output,
                    has_units=has_units,
                    has_state=has_state,
                    source=source,
                    archived_at=now_ts,
                    content_sha256=fp,
                )
                archived_stems.append(stem)

            if not archived_stems:
                return {
                    "ok": True,
                    "batch_id": batch_dir.name,
                    "batch_dir": str(batch_dir),
                    "archived_count": 0,
                    "archived_stems": [],
                    "already_archived_count": len(already_archived_stems),
                    "already_archived_stems": already_archived_stems,
                    "already_archived_batches": already_archived_batches,
                    "skipped_count": len(skipped_stems),
                    "skipped_stems": skipped_stems,
                    "cleared_count": 0,
                    "cleared_stems": [],
                    "size_bytes": _dir_size_bytes(batch_dir) if batch_dir.exists() else 0,
                }

            files_dict = dict(existing_files)
            files_dict.update(new_file_entries)
            desired_batch_id = (
                fixed_batch_id
                if fixed_batch_id
                else normalize_batch_id(date_part, clean_tag, file_count=len(files_dict))
            )
            desired_dir = self.archive_dir / desired_batch_id

            # Nếu gộp thêm file trong cùng ngày làm đổi tổng số file, đổi tên thư mục sang yyyy-mm-dd-<N>file[_tag]
            if not fixed_batch_id and batch_dir.name != desired_batch_id and batch_dir.exists() and not desired_dir.exists():
                try:
                    batch_dir.rename(desired_dir)
                    batch_dir = desired_dir
                except OSError:
                    pass

            batch_id = batch_dir.name
            meta_path = batch_dir / BATCH_META_FILENAME
            if not isinstance(existing_meta, dict):
                existing_meta = {
                    "schema_version": ARCHIVE_SCHEMA_VERSION,
                    "batch_id": batch_id,
                    "date": date_part,
                    "tag": clean_tag,
                    "note": clean_note,
                    "created_at": now_ts,
                    "updated_at": now_ts,
                    "files": {},
                    "save_events": [],
                }

            existing_meta["batch_id"] = batch_id
            existing_meta["date"] = date_part
            existing_meta["tag"] = clean_tag
            existing_meta["files"] = files_dict
            existing_meta["updated_at"] = now_ts
            if clean_note:
                existing_meta["note"] = clean_note
            existing_meta["git_commit"] = _safe_git_commit(self.cfg.root)
            existing_meta["config_snapshot"] = _sanitized_config_snapshot(self.cfg)
            existing_meta["prompt_hashes"] = _prompt_hashes(self.cfg.prompts_dir)
            events = list(existing_meta.get("save_events") or [])
            events.append({
                "at": now_ts,
                "source": source,
                "count": len(archived_stems),
                "total_in_batch": len(files_dict),
                "clear_after": bool(clear_after),
                "note": clean_note,
            })
            existing_meta["save_events"] = events[-50:]
            write_json_atomic(meta_path, existing_meta)

            idx = self._rebuild_index_from_disk_unlocked()

            cleared_stems: list[str] = []
            if clear_after:
                for stem in archived_stems:
                    inp_file = self.cfg.input_dir / f"{stem}.docx"
                    out_file = self.cfg.output_dir / f"{stem}.docx"
                    work_sub = self.cfg.work_dir / stem
                    if inp_file.exists():
                        inp_file.unlink(missing_ok=True)
                    if out_file.exists():
                        out_file.unlink(missing_ok=True)
                    if work_sub.exists() and work_sub.is_dir():
                        shutil.rmtree(work_sub, ignore_errors=True)
                    cleared_stems.append(stem)

            batch_summary = (idx.get("batches") or {}).get(batch_id) or {}
            return {
                "ok": True,
                "batch_id": batch_id,
                "batch_dir": str(batch_dir),
                "archived_count": len(archived_stems),
                "archived_stems": archived_stems,
                "already_archived_count": len(already_archived_stems),
                "already_archived_stems": already_archived_stems,
                "already_archived_batches": already_archived_batches,
                "skipped_count": len(skipped_stems),
                "skipped_stems": skipped_stems,
                "cleared_count": len(cleared_stems),
                "cleared_stems": cleared_stems,
                "total_in_batch": int(batch_summary.get("file_count") or len(files_dict)),
                "size_bytes": int(batch_summary.get("size_bytes") or _dir_size_bytes(batch_dir)),
                "batch": batch_summary,
            }

    def archive_before_delete(
        self,
        target_stems: list[str],
        *,
        batch_date: str | None = None,
        tag: str = "",
    ) -> dict:
        """Lưới an toàn gọi tự động trước khi `FileService.delete_files` xóa file khỏi workspace (tự bỏ qua bài đã lưu bản trùng hệt)."""
        if not target_stems:
            return {
                "ok": True,
                "archived_count": 0,
                "archived_stems": [],
                "already_archived_count": 0,
                "already_archived_stems": [],
                "already_archived_batches": [],
                "batch_id": "",
            }
        return self.archive_batch(
            stems=target_stems,
            mode="all",
            include_drafts=True,
            batch_date=batch_date,
            tag=tag,
            clear_after=False,
            source="auto_before_delete",
            for_auto_delete=True,
            skip_if_unchanged=True,
        )

    def list_batches(self) -> dict:
        """Liệt kê toàn bộ các batch đã lưu trong `archive/` kèm thống kê tổng."""
        with _ARCHIVE_LOCK:
            if not self.archive_dir.is_dir():
                return {
                    "archive_dir": str(self.archive_dir),
                    "total_batches": 0,
                    "total_unique_stems": 0,
                    "total_size_bytes": 0,
                    "batches": [],
                }
            if not self.index_path.exists():
                idx = self._rebuild_index_from_disk_unlocked()
            else:
                idx = self._load_index_unlocked()
                # Tự làm mới nếu trên đĩa có thư mục batch mới/đã xóa khác với index
                disk_bids = {
                    d.name
                    for d in self.archive_dir.iterdir()
                    if d.is_dir() and (d / BATCH_META_FILENAME).is_file()
                }
                if disk_bids != set((idx.get("batches") or {}).keys()):
                    idx = self._rebuild_index_from_disk_unlocked()

            batches = sorted(
                (idx.get("batches") or {}).values(),
                key=lambda b: (str(b.get("date") or ""), str(b.get("updated_at") or ""), str(b.get("batch_id") or "")),
                reverse=True,
            )
            total_size = sum(int(b.get("size_bytes") or 0) for b in batches)
            return {
                "archive_dir": str(self.archive_dir),
                "total_batches": len(batches),
                "total_unique_stems": len(idx.get("stems") or {}),
                "total_size_bytes": total_size,
                "batches": batches,
            }

    def get_batch_detail(self, batch_id: str) -> dict:
        """Đọc chi tiết danh sách file và cấu hình snapshot của một batch cụ thể."""
        bid = _validate_batch_id(batch_id)
        with _ARCHIVE_LOCK:
            bdir = self.archive_dir / bid
            meta = read_json(bdir / BATCH_META_FILENAME)
            if not isinstance(meta, dict):
                raise FileNotFoundError(f"Không tìm thấy batch lưu trữ '{bid}'.")
            files_map = meta.get("files") if isinstance(meta.get("files"), dict) else {}
            files_list = sorted(files_map.values(), key=lambda x: str(x.get("stem") or ""))
            return {
                "batch_id": bid,
                "batch_dir": str(bdir),
                "date": meta.get("date") or bid[:10],
                "tag": meta.get("tag") or "",
                "note": meta.get("note") or "",
                "created_at": meta.get("created_at"),
                "updated_at": meta.get("updated_at"),
                "git_commit": meta.get("git_commit") or "",
                "config_snapshot": meta.get("config_snapshot") or {},
                "prompt_hashes": meta.get("prompt_hashes") or {},
                "save_events": meta.get("save_events") or [],
                "size_bytes": _dir_size_bytes(bdir),
                "file_count": len(files_list),
                "files": files_list,
            }

    def lookup_stem(self, query: str) -> dict:
        """Tra cứu nhanh một hoặc nhiều stem (hỗ trợ tìm substring) trong toàn bộ kho `archive/`."""
        q = nfc(str(query or "")).strip().lower()
        with _ARCHIVE_LOCK:
            idx = self._load_index_unlocked() if self.index_path.exists() else self._rebuild_index_from_disk_unlocked()
            stems_map = idx.get("stems") or {}
            matches: list[dict] = []
            for stem, entries in sorted(stems_map.items()):
                if not q or q in stem.lower():
                    matches.append({
                        "stem": stem,
                        "versions_count": len(entries),
                        "latest": entries[0] if entries else None,
                        "history": entries,
                    })
                    if len(matches) >= 200:
                        break
            return {
                "query": query,
                "count": len(matches),
                "matches": matches,
            }

    def rename_batch(
        self,
        batch_id: str,
        new_batch_id: str,
        *,
        new_note: str | None = None,
    ) -> dict:
        """Đổi tên thư mục batch đã lưu (vd sửa ngày 11/12 thành 10/12), tự cập nhật `batch_meta.json` và `archive/index.json`."""
        old_bid = _validate_batch_id(batch_id)
        new_bid = _sanitize_custom_batch_id(new_batch_id)
        now_ts = now_iso()

        with _ARCHIVE_LOCK:
            old_dir = self.archive_dir / old_bid
            if not old_dir.is_dir():
                raise FileNotFoundError(f"Không tìm thấy batch lưu trữ '{old_bid}'.")
            new_dir = self.archive_dir / new_bid

            if new_bid != old_bid:
                case_only = old_bid.lower() == new_bid.lower()
                if not case_only and new_dir.exists():
                    raise ValueError(f"Đã tồn tại batch '{new_bid}' trong kho lưu trữ.")
                if case_only:
                    tmp_dir = self.archive_dir / f".rename_tmp_{os.getpid()}_{new_bid}"
                    old_dir.rename(tmp_dir)
                    try:
                        tmp_dir.rename(new_dir)
                    except OSError:
                        if tmp_dir.exists() and not old_dir.exists():
                            tmp_dir.rename(old_dir)
                        raise
                else:
                    old_dir.rename(new_dir)

            meta_path = new_dir / BATCH_META_FILENAME
            meta = read_json(meta_path)
            if not isinstance(meta, dict):
                meta = {
                    "schema_version": ARCHIVE_SCHEMA_VERSION,
                    "created_at": now_ts,
                    "files": {},
                    "save_events": [],
                }
            parsed_date, parsed_tag = _extract_date_and_tag_from_batch_id(
                new_bid,
                fallback_date=str(meta.get("date") or ""),
            )
            meta["batch_id"] = new_bid
            meta["date"] = parsed_date
            meta["tag"] = parsed_tag
            if new_note is not None:
                meta["note"] = nfc(str(new_note)).strip()[:500]
            meta["updated_at"] = now_ts
            events = list(meta.get("save_events") or [])
            events.append({
                "at": now_ts,
                "source": "rename",
                "from_batch_id": old_bid,
                "to_batch_id": new_bid,
            })
            meta["save_events"] = events[-50:]
            write_json_atomic(meta_path, meta)

            idx = self._rebuild_index_from_disk_unlocked()
            return {
                "ok": True,
                "old_batch_id": old_bid,
                "batch_id": new_bid,
                "batch_dir": str(new_dir),
                "date": parsed_date,
                "tag": parsed_tag,
                "note": meta.get("note") or "",
                "batch": (idx.get("batches") or {}).get(new_bid),
            }

    def delete_batch(self, batch_id: str) -> dict:
        """Xóa thủ công một batch cũ khỏi `archive/` và cập nhật lại `archive/index.json`."""
        bid = _validate_batch_id(batch_id)
        with _ARCHIVE_LOCK:
            bdir = self.archive_dir / bid
            if not bdir.is_dir():
                raise FileNotFoundError(f"Không tìm thấy batch lưu trữ '{bid}'.")
            shutil.rmtree(bdir)
            idx = self._rebuild_index_from_disk_unlocked()
            return {
                "ok": True,
                "deleted_batch_id": bid,
                "remaining_batches": len(idx.get("batches") or {}),
            }

    def _resolve_archived_entry_unlocked(
        self,
        stem: str,
        *,
        batch_id: str | None = None,
        allowed_batch_ids: set[str] | None = None,
    ) -> tuple[str, dict] | tuple[None, None]:
        idx = self._load_index_unlocked() if self.index_path.exists() else self._rebuild_index_from_disk_unlocked()
        entries = (idx.get("stems") or {}).get(stem) or []
        if batch_id:
            bid = _validate_batch_id(batch_id)
            for e in entries:
                if e.get("batch_id") == bid:
                    return bid, e
            return None, None
        for e in entries:
            bid = str(e.get("batch_id") or "")
            if allowed_batch_ids and bid not in allowed_batch_ids:
                continue
            return bid, e
        return None, None

    def restore_files(
        self,
        stems: list[str] | str,
        *,
        batch_id: str | None = None,
        mode: str = "clean",
        overwrite: bool = False,
        eval_notes: dict[str, str] | None = None,
    ) -> dict:
        """Khôi phục danh sách file từ `archive/` về `input/` (và tùy chọn `work/`) để làm lại.

        - `mode="clean"` (mặc định): copy file gốc `input/<stem>.docx` sạch vào `input/` và xóa trạng thái cũ;
          nếu có `eval_notes[stem]` thì tạo `state.json` mới ở trạng thái `chua_xu_ly` kèm cờ `[Chấm điểm đợt trước]`
          để người dùng thấy lý do trượt đợt trước khi chạy AI lại từ đầu.
        - `mode="with_draft"`: copy cả `input/<stem>.docx` + `units.json` + `state.json`, đồng bộ lại `budget`,
          đặt về `da_co_nhap` (xóa điểm G-Eval cũ) kèm cờ lý do trượt và chạy lại `run_checks` theo cấu hình hiện hành.
        - Không ghi đè file đang có trong `input/` trừ khi `overwrite=True`.
        """
        eff_mode = str(mode or "clean").strip().lower()
        if eff_mode not in ("clean", "with_draft"):
            raise ValueError(f"Chế độ khôi phục không hợp lệ: {mode!r} (chỉ hỗ trợ 'clean' hoặc 'with_draft').")

        target_stems = parse_stems_text(stems)
        notes_map = {
            _clean_stem(k): nfc(str(v or "")).strip()
            for k, v in (eval_notes or {}).items()
            if _clean_stem(k) and str(v or "").strip()
        }

        restored: list[dict] = []
        skipped_existing: list[str] = []
        missing_in_archive: list[str] = []

        self.cfg.input_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)

        with _ARCHIVE_LOCK:
            for stem in target_stems:
                dst_inp = self.cfg.input_dir / f"{stem}.docx"
                if dst_inp.exists() and not overwrite:
                    skipped_existing.append(stem)
                    continue

                bid, _entry = self._resolve_archived_entry_unlocked(stem, batch_id=batch_id)
                if not bid:
                    missing_in_archive.append(stem)
                    continue

                bdir = self.archive_dir / bid
                src_inp = bdir / "input" / f"{stem}.docx"
                if not src_inp.is_file():
                    missing_in_archive.append(stem)
                    continue

                self._copy_if_exists(src_inp, dst_inp)
                work_sub = self.cfg.work_dir / stem
                eval_note = notes_map.get(stem, "")

                if eff_mode == "clean":
                    if work_sub.exists() and work_sub.is_dir():
                        shutil.rmtree(work_sub, ignore_errors=True)
                    if eval_note:
                        ws = FileWorkspace(self.cfg.work_dir, dst_inp)
                        st = ws.default_state()
                        st["status"] = STATUS_PENDING
                        st["eval_feedback"] = {
                            "from_batch": bid,
                            "note": eval_note,
                            "restored_at": now_iso(),
                        }
                        _add_flag(st, f"{PREV_EVAL_FLAG_PREFIX} {eval_note}")
                        ws.save_state(st)
                else:
                    src_units = bdir / "work" / stem / "units.json"
                    src_state = bdir / "work" / stem / "state.json"
                    if work_sub.exists() and work_sub.is_dir():
                        shutil.rmtree(work_sub, ignore_errors=True)
                    ws = FileWorkspace(self.cfg.work_dir, dst_inp)
                    ws.dir.mkdir(parents=True, exist_ok=True)
                    self._copy_if_exists(src_units, ws.units_path)
                    self._copy_if_exists(src_state, ws.state_path)
                    st = ws.load_state()
                    st["status"] = STATUS_DRAFT
                    st["output_path"] = None
                    st["judge"] = None
                    _strip_judge_flags(st)
                    st["flags"] = [
                        f for f in (st.get("flags") or [])
                        if not str(f).startswith(PREV_EVAL_FLAG_PREFIX)
                    ]
                    if eval_note:
                        st["eval_feedback"] = {
                            "from_batch": bid,
                            "note": eval_note,
                            "restored_at": now_iso(),
                        }
                        _add_flag(st, f"{PREV_EVAL_FLAG_PREFIX} {eval_note}")
                    u_data = ws.load_units()
                    if u_data and "total_words" in (u_data.get("budget") or {}):
                        u_data["budget"] = compute_budget(u_data["budget"]["total_words"], self.cfg)
                        ws.save_units(u_data)
                        chk = run_checks(
                            u_data,
                            (st.get("label") or {}).get("value", ""),
                            (st.get("extract") or {}).get("text", ""),
                            (st.get("abstract") or {}).get("text", ""),
                            self.cfg,
                            suspicious_decision=st.get("suspicious_decision"),
                            suspicious_note=st.get("suspicious_note"),
                            work_dir=self.cfg.work_dir,
                            exclude_stem=stem,
                            extract_selections=(st.get("extract") or {}).get("selections"),
                            extract_excerpts=(st.get("extract") or {}).get("excerpts"),
                        )
                        st["checks"] = chk.to_dict()
                    ws.save_state(st)

                restored.append({"stem": stem, "from_batch": bid, "mode": eff_mode})

        return {
            "ok": True,
            "mode": eff_mode,
            "restored_count": len(restored),
            "restored": restored,
            "skipped_existing_count": len(skipped_existing),
            "skipped_existing": skipped_existing,
            "missing_in_archive_count": len(missing_in_archive),
            "missing_in_archive": missing_in_archive,
        }

    def _read_excel_grading_workbook(self, excel_path: Path) -> tuple[dict[str, dict], dict[str, str], dict]:
        """Đọc file Excel báo cáo chấm điểm (hỗ trợ sheet `ĐƠN` + `LỖI`, tự dò cột linh hoạt)."""
        wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
        try:
            sheet_names = list(wb.sheetnames)
            don_name = next((n for n in sheet_names if nfc(n).strip().upper() == "ĐƠN"), None)
            if don_name is None:
                don_name = next((n for n in sheet_names if "LỖI" not in nfc(n).strip().upper()), sheet_names[0])
            loi_name = next((n for n in sheet_names if "LỖI" in nfc(n).strip().upper()), None)

            by_stem: dict[str, dict] = {}
            ws_don = wb[don_name]
            rows_iter = ws_don.iter_rows(values_only=True)
            raw_headers = next(rows_iter, None)
            if not raw_headers:
                return {}, {}, {"sheets": sheet_names, "don_sheet": don_name, "total_don_rows": 0}
            headers = [nfc(str(h or "")).strip().lower() for h in raw_headers]

            def _col(row: tuple, *names: str):
                for nm in names:
                    if nm in headers:
                        idx = headers.index(nm)
                        if idx < len(row):
                            return row[idx]
                return None

            total_don_rows = 0
            for row in rows_iter:
                if not row:
                    continue
                raw_stem = _col(row, "stem", "file", "filename", "ten_file")
                stem = _clean_stem(str(raw_stem or ""))
                if not stem:
                    continue
                total_don_rows += 1
                f_metrics = _parse_failed_metrics(_col(row, "failed_metrics", "failed_metric", "errors"))
                eval_raw = _col(row, "eval", "result", "status", "ket_qua")
                passed = _is_eval_passed(eval_raw, f_metrics)
                hints: dict[str, str] = {}
                for hk in ("bartscore_hint", "geval_bartscore_hint", "edit_bartscore_hint"):
                    hv = _col(row, hk)
                    if hv is not None and str(hv).strip():
                        hints[hk] = str(hv).strip()
                by_stem[stem] = {
                    "stem": stem,
                    "eval": nfc(str(eval_raw or "")).strip() or ("Đạt" if passed else "Không đạt"),
                    "passed": passed,
                    "p": _safe_float(_col(row, "p")),
                    "compress": _safe_float(_col(row, "compress")),
                    "rouge": _safe_float(_col(row, "rouge", "rouge2", "rouge_2")),
                    "edit": _safe_float(_col(row, "edit")),
                    "bartscore": _safe_float(_col(row, "bartscore")),
                    "geval": _safe_float(_col(row, "geval", "g_eval")),
                    "failed_metrics": f_metrics,
                    "hints": hints,
                }

            loi_by_stem: dict[str, str] = {}
            if loi_name:
                ws_loi = wb[loi_name]
                for row in ws_loi.iter_rows(values_only=True):
                    if not row or not row[0]:
                        continue
                    txt = nfc(str(row[0])).strip()
                    m = _LOI_STEM_RE.match(txt)
                    if m:
                        st_k = _clean_stem(m.group(1))
                        msg = m.group(2).strip() or txt
                        if st_k:
                            loi_by_stem[st_k] = msg
                    else:
                        first_tok = _clean_stem(txt.split()[0])
                        if first_tok:
                            loi_by_stem[first_tok] = txt

            wb_meta = {
                "sheets": sheet_names,
                "don_sheet": don_name,
                "loi_sheet": loi_name,
                "total_don_rows": total_don_rows,
                "total_loi_rows": len(loi_by_stem),
            }
            return by_stem, loi_by_stem, wb_meta
        finally:
            wb.close()

    def _build_markdown_report(self, report: dict) -> str:
        ov = report["overview"]
        lines = [
            f"# Báo cáo đối chiếu chấm điểm — {report['report_name']}",
            "",
            f"- **Thời điểm đối chiếu**: {report['created_at']}",
            f"- **File Excel nguồn**: `{report['excel_file']}` ({report['workbook'].get('total_don_rows', 0)} dòng `ĐƠN`, {report['workbook'].get('total_loi_rows', 0)} dòng `LỖI`)",
            f"- **Tổng số bài của bạn khớp được**: **{ov['matched_total']}** | Đạt: **{ov['passed_count']}** ({ov['pass_rate']:.1%}) | Không đạt: **{ov['failed_count']}** ({1 - ov['pass_rate']:.1%})",
            f"- **Có sẵn trong kho `archive/` (khôi phục được ngay)**: **{ov['archived_failed_count']}/{ov['failed_count']}** bài không đạt",
        ]
        if ov.get("unmatched_failed_count"):
            lines.append(
                f"- **Bài không đạt chưa có trong `archive/`**: {ov['unmatched_failed_count']} bài"
            )
        lines.append("")

        if report["by_metric"]:
            lines.append("## 1. Phân rã theo tiêu chí gây không đạt")
            lines.append("| Tiêu chí | Số bài trượt | Tỷ lệ trên tổng bài không đạt |")
            lines.append("|---|---:|---:|")
            tot_f = max(1, ov["failed_count"])
            for k, cnt in report["by_metric"].items():
                lines.append(f"| `{k}` | {cnt} | {cnt / tot_f:.1%} |")
            lines.append("")

        if report["by_batch"]:
            lines.append("## 2. Thống kê theo từng batch ngày (`archive/`)")
            lines.append("| Batch | Tổng khớp | Đạt | Không đạt | Tỷ lệ đạt | Trượt ROUGE | Trượt G-Eval | Trượt BARTScore |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
            for b in report["by_batch"]:
                lines.append(
                    f"| `{b['batch_id']}` | {b['total']} | {b['passed']} | {b['failed']} | "
                    f"{b['pass_rate']:.1%} | {b['rouge_fail']} | {b['geval_fail']} | {b['bartscore_fail']} |"
                )
            lines.append("")

        if report["by_style"]:
            lines.append("## 3. Thống kê theo phong cách chức năng")
            lines.append("| Phong cách | Tổng | Đạt | Không đạt | Tỷ lệ đạt | Trượt ROUGE | Trượt G-Eval |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|")
            for st_row in report["by_style"]:
                lines.append(
                    f"| {st_row['key']} | {st_row['total']} | {st_row['passed']} | {st_row['failed']} | "
                    f"{st_row['pass_rate']:.1%} | {st_row['rouge_fail']} | {st_row['geval_fail']} |"
                )
            lines.append("")

        if report["by_compress"]:
            lines.append("## 4. Tỷ lệ trượt ROUGE-2 theo mức nén (`compress`)")
            lines.append("| Khoảng compress | Tổng | Trượt ROUGE-2 | Tỷ lệ trượt ROUGE-2 |")
            lines.append("|---|---:|---:|---:|")
            for row in report["by_compress"]:
                rf_rate = (row["rouge_fail"] / row["total"]) if row["total"] else 0.0
                lines.append(f"| {row['key']} | {row['total']} | {row['rouge_fail']} | {rf_rate:.1%} |")
            lines.append("")

        if report["by_model"]:
            lines.append("## 5. Thống kê theo model AI đã dùng")
            lines.append("| Model | Tổng | Đạt | Không đạt | Tỷ lệ đạt | Trượt ROUGE | Trượt G-Eval |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|")
            for row in report["by_model"]:
                lines.append(
                    f"| `{row['key']}` | {row['total']} | {row['passed']} | {row['failed']} | "
                    f"{row['pass_rate']:.1%} | {row['rouge_fail']} | {row['geval_fail']} |"
                )
            lines.append("")

        if report["by_critical_framing"]:
            lines.append("## 6. Mật độ cụm phê phán ngoài bản gốc vs trượt G-Eval")
            lines.append("| Mức cụm phê phán thêm | Tổng | Trượt G-Eval | Tỷ lệ trượt G-Eval |")
            lines.append("|---|---:|---:|---:|")
            for row in report["by_critical_framing"]:
                gf_rate = (row["geval_fail"] / row["total"]) if row["total"] else 0.0
                lines.append(f"| {row['key']} | {row['total']} | {row['geval_fail']} | {gf_rate:.1%} |")
            lines.append("")

        if report["failed_details"]:
            lines.append("## 7. Danh sách chi tiết các bài không đạt")
            lines.append("| Stem | Batch | Phong cách | Nén / Từ trích | ROUGE-2 | G-Eval | BARTScore | Tiêu chí trượt | Lý do / Chẩn đoán |")
            lines.append("|---|---|---|---|---:|---:|---:|---|---|")
            for it in report["failed_details"][:300]:
                comp_s = f"{it['compress']:.1%}" if isinstance(it.get("compress"), (int, float)) else "-"
                ew_s = f"{it['extract_words']}w" if it.get("extract_words") else "-"
                r_s = f"{it['rouge']:.3f}" if isinstance(it.get("rouge"), (int, float)) else "-"
                g_s = f"{it['geval']:.2f}" if isinstance(it.get("geval"), (int, float)) else "-"
                b_s = f"{it['bartscore']:.2f}" if isinstance(it.get("bartscore"), (int, float)) else "-"
                fm_s = ", ".join(it.get("failed_metrics") or []) or "-"
                diag = it.get("summary_note") or "-"
                lines.append(
                    f"| `{it['stem']}` | `{it.get('batch_id') or '-'}` | {it.get('style') or '-'} | "
                    f"{comp_s} ({ew_s}) | {r_s} | {g_s} | {b_s} | {fm_s} | {diag} |"
                )
            lines.append("")

        return "\n".join(lines)

    def analyze_grading_report(
        self,
        excel_path: str | Path,
        *,
        failed_stems: list[str] | str | None = None,
        batch_ids: list[str] | None = None,
        report_name: str = "",
        save_report: bool = True,
        sync_memory: bool = False,
    ) -> dict:
        """Đối chiếu file Excel báo cáo chấm điểm với toàn bộ kho `archive/` và sinh phân tích chi tiết."""
        ep = Path(excel_path)
        if not ep.is_file():
            raise FileNotFoundError(f"Không tìm thấy file Excel báo cáo: {ep}")

        by_stem, loi_by_stem, wb_meta = self._read_excel_grading_workbook(ep)
        explicit_failed = parse_stems_text(failed_stems)
        explicit_failed_set = set(explicit_failed)
        allowed_bids = {_validate_batch_id(b) for b in (batch_ids or []) if str(b or "").strip()} or None

        with _ARCHIVE_LOCK:
            idx = self._load_index_unlocked() if self.index_path.exists() else self._rebuild_index_from_disk_unlocked()
            archive_stems_map = idx.get("stems") or {}

            # Tập stem của người dùng: mọi stem trong archive (lọc theo batch_ids nếu có) có mặt trong Excel
            # + bổ sung mọi stem trong danh sách failed_files.txt (kể cả chưa có trong archive)
            candidate_stems: list[str] = []
            seen_cand: set[str] = set()
            for st_name, entries in sorted(archive_stems_map.items()):
                if allowed_bids and not any(e.get("batch_id") in allowed_bids for e in entries):
                    continue
                if st_name in by_stem or st_name in loi_by_stem or st_name in explicit_failed_set:
                    candidate_stems.append(st_name)
                    seen_cand.add(st_name)
            for st_name in explicit_failed:
                if st_name not in seen_cand:
                    candidate_stems.append(st_name)
                    seen_cand.add(st_name)

            metric_counter: Counter[str] = Counter()
            combo_counter: Counter[str] = Counter()
            by_batch_acc: dict[str, dict] = {}
            by_style_acc: dict[str, dict] = {}
            by_comp_acc: dict[str, dict] = {}
            by_extw_acc: dict[str, dict] = {}
            by_model_acc: dict[str, dict] = {}
            by_crit_acc: dict[str, dict] = {}

            def _bump(bucket_map: dict[str, dict], key: str, passed: bool, fms: list[str]) -> None:
                row = bucket_map.setdefault(
                    key,
                    {
                        "key": key,
                        "total": 0,
                        "passed": 0,
                        "failed": 0,
                        "rouge_fail": 0,
                        "geval_fail": 0,
                        "bartscore_fail": 0,
                    },
                )
                row["total"] += 1
                if passed:
                    row["passed"] += 1
                else:
                    row["failed"] += 1
                if "rouge" in fms:
                    row["rouge_fail"] += 1
                if "geval" in fms:
                    row["geval_fail"] += 1
                if "bartscore" in fms:
                    row["bartscore_fail"] += 1

            passed_stems: list[str] = []
            failed_stems_all: list[str] = []
            archived_failed_stems: list[str] = []
            unmatched_failed_stems: list[str] = []
            failed_details: list[dict] = []

            for stem in candidate_stems:
                excel_row = by_stem.get(stem)
                loi_msg = loi_by_stem.get(stem, "")
                bid, arch_entry = self._resolve_archived_entry_unlocked(stem, allowed_batch_ids=allowed_bids)

                # Nếu có explicit_failed_set và bài nằm trong đó -> chắc chắn là không đạt
                fms: list[str] = list((excel_row or {}).get("failed_metrics") or [])
                if loi_msg and "loi_sheet" not in fms:
                    fms.append("loi_sheet")
                if excel_row is not None:
                    passed = bool(excel_row["passed"]) and (not loi_msg) and (stem not in explicit_failed_set)
                elif loi_msg or stem in explicit_failed_set:
                    passed = False
                else:
                    continue

                # Nạp dữ liệu lưu kho (nếu có) để phân tích sâu độ dài, phong cách, model, cụm phê phán, local checks
                style = str((arch_entry or {}).get("style") or "")
                model_used = str((arch_entry or {}).get("model_used") or "")
                total_words = (arch_entry or {}).get("total_words")
                extract_words = (arch_entry or {}).get("extract_words")
                abstract_words = None
                ratio_bt = (arch_entry or {}).get("ratio_bt")
                comp_val = (excel_row or {}).get("compress")
                if comp_val is None:
                    comp_val = (arch_entry or {}).get("compress")

                crit_added: int | None = None
                crit_title_hits: list[str] = []
                local_errors: list[str] = []
                can_restore = False

                if bid:
                    bdir = self.archive_dir / bid
                    can_restore = (bdir / "input" / f"{stem}.docx").is_file()
                    u_arch = read_json(bdir / "work" / stem / "units.json")
                    s_arch = read_json(bdir / "work" / stem / "state.json")
                    if isinstance(s_arch, dict):
                        style = style or str((s_arch.get("label") or {}).get("value") or "")
                        ext_t = str((s_arch.get("extract") or {}).get("text") or "")
                        ab_t = str((s_arch.get("abstract") or {}).get("text") or "")
                        if not extract_words and ext_t:
                            extract_words = count_words(ext_t)
                        if ab_t:
                            abstract_words = count_words(ab_t)
                        if extract_words and abstract_words and ratio_bt is None:
                            ratio_bt = round(abstract_words / extract_words, 4)
                        model_used = (
                            model_used
                            or str((s_arch.get("abstract") or {}).get("model_used") or "")
                            or str(s_arch.get("model_used") or "")
                        )
                        src_plain = ""
                        if isinstance(u_arch, dict):
                            total_words = int((u_arch.get("budget") or {}).get("total_words") or total_words or 0)
                            src_plain = nfc(
                                " ".join(
                                    str(u.get("text") or "")
                                    for d in (u_arch.get("docs") or [])
                                    for u in (d.get("units") or [])
                                )
                            )
                        if ab_t:
                            cf = find_excessive_critical_framing(ab_t, preserve_source=src_plain)
                            crit_added = int(cf["total_added"])
                            crit_title_hits = list(cf["title_hits"])
                        if not passed and isinstance(u_arch, dict):
                            u_eval = copy.deepcopy(u_arch)
                            if total_words:
                                u_eval["budget"] = compute_budget(total_words, self.cfg)
                            chk_cur = run_checks(
                                u_eval,
                                style,
                                ext_t,
                                ab_t,
                                self.cfg,
                                suspicious_decision=s_arch.get("suspicious_decision"),
                                suspicious_note=s_arch.get("suspicious_note"),
                                work_dir=self.cfg.work_dir,
                                exclude_stem=stem,
                                extract_selections=(s_arch.get("extract") or {}).get("selections"),
                                extract_excerpts=(s_arch.get("extract") or {}).get("excerpts"),
                            )
                            local_errors = [i.code for i in chk_cur.errors]

                if passed:
                    passed_stems.append(stem)
                else:
                    failed_stems_all.append(stem)
                    if bid:
                        archived_failed_stems.append(stem)
                    else:
                        unmatched_failed_stems.append(stem)
                    for fm in fms:
                        metric_counter[fm] += 1
                    combo_lbl = ", ".join(sorted(fms)) if fms else "(không rõ)"
                    combo_counter[combo_lbl] += 1

                    notes_parts: list[str] = []
                    if loi_msg:
                        notes_parts.append(f"LỖI: {loi_msg}")
                    if "rouge" in fms and excel_row and excel_row.get("rouge") is not None:
                        notes_parts.append(f"ROUGE-2={excel_row['rouge']:.3f}")
                    if "geval" in fms and excel_row and excel_row.get("geval") is not None:
                        notes_parts.append(f"G-Eval={excel_row['geval']:.2f}")
                    if "bartscore" in fms and excel_row and excel_row.get("bartscore") is not None:
                        notes_parts.append(f"BARTScore={excel_row['bartscore']:.2f}")
                    if crit_added is not None and (crit_added >= 3 or crit_title_hits):
                        notes_parts.append(f"nhồi {crit_added} cụm phê phán" + (" + tiêu đề" if crit_title_hits else ""))
                    if local_errors:
                        notes_parts.append("check mới bắt: " + ",".join(local_errors))
                    summary_note = "; ".join(notes_parts) or f"Trượt {', '.join(fms)}"

                    failed_details.append({
                        "stem": stem,
                        "batch_id": bid or "",
                        "can_restore": can_restore,
                        "style": style,
                        "model_used": model_used,
                        "total_words": total_words,
                        "extract_words": extract_words,
                        "abstract_words": abstract_words,
                        "compress": comp_val,
                        "ratio_bt": ratio_bt,
                        "p": (excel_row or {}).get("p"),
                        "rouge": (excel_row or {}).get("rouge"),
                        "edit": (excel_row or {}).get("edit"),
                        "bartscore": (excel_row or {}).get("bartscore"),
                        "geval": (excel_row or {}).get("geval"),
                        "failed_metrics": fms,
                        "hints": (excel_row or {}).get("hints") or {},
                        "loi_reason": loi_msg,
                        "critical_added": crit_added,
                        "critical_title_hits": crit_title_hits,
                        "current_local_errors": local_errors,
                        "summary_note": summary_note,
                    })

                _bump(by_batch_acc, bid or "(chưa lưu kho)", passed, fms)
                _bump(by_style_acc, style or "(chưa rõ)", passed, fms)
                _bump(by_comp_acc, _compress_bucket(comp_val), passed, fms)
                _bump(by_extw_acc, _extract_words_bucket(extract_words), passed, fms)
                _bump(by_model_acc, model_used or "(chưa rõ)", passed, fms)
                if crit_added is not None:
                    crit_key = (
                        ">=3 cụm hoặc ở tiêu đề"
                        if (crit_added >= 3 or crit_title_hits)
                        else ("1-2 cụm" if crit_added >= 1 else "0 cụm")
                    )
                    _bump(by_crit_acc, crit_key, passed, fms)

        def _finalize_group(acc: dict[str, dict], *, order: list[str] | None = None, sort_by_key: bool = False) -> list[dict]:
            rows = list(acc.values())
            for r in rows:
                r["pass_rate"] = round(r["passed"] / r["total"], 4) if r["total"] else 0.0
            if order is not None:
                rank = {k: i for i, k in enumerate(order)}
                rows.sort(key=lambda r: (rank.get(r["key"], 999), r["key"]))
            elif sort_by_key:
                rows.sort(key=lambda r: r["key"], reverse=True)
            else:
                rows.sort(key=lambda r: (-r["failed"], -r["total"], r["key"]))
            return rows

        by_batch_list = _finalize_group(by_batch_acc, sort_by_key=True)
        for b in by_batch_list:
            b["batch_id"] = b["key"]

        matched_total = len(passed_stems) + len(failed_stems_all)
        pass_rate = round(len(passed_stems) / matched_total, 4) if matched_total else 0.0
        clean_report_name = _SAFE_TAG_RE.sub(
            "_",
            (report_name or ep.stem or datetime.now().strftime("%Y%m%d_%H%M%S")).strip(),
        ).strip("_-")[:64] or datetime.now().strftime("%Y%m%d_%H%M%S")

        memory_sync = None
        if sync_memory and (failed_stems_all or passed_stems):
            memory_sync = sync_eval_failed_flags(
                self.cfg.work_dir,
                failed_stems=failed_stems_all,
                passed_stems=passed_stems,
            )

        report_obj = {
            "ok": True,
            "report_name": clean_report_name,
            "created_at": now_iso(),
            "excel_file": ep.name,
            "workbook": wb_meta,
            "overview": {
                "matched_total": matched_total,
                "passed_count": len(passed_stems),
                "failed_count": len(failed_stems_all),
                "pass_rate": pass_rate,
                "archived_failed_count": len(archived_failed_stems),
                "unmatched_failed_count": len(unmatched_failed_stems),
            },
            "by_metric": dict(metric_counter.most_common()),
            "by_metric_combo": dict(combo_counter.most_common()),
            "by_batch": by_batch_list,
            "by_style": _finalize_group(by_style_acc),
            "by_compress": _finalize_group(
                by_comp_acc,
                order=["<20%", "20-25%", "25-30%", "30-35%", "35-40%", "40-45%", ">=45%", "(không rõ)"],
            ),
            "by_extract_words": _finalize_group(
                by_extw_acc,
                order=["<250 từ", "250-349 từ", "350-419 từ", "420-499 từ", ">=500 từ", "(không rõ)"],
            ),
            "by_model": _finalize_group(by_model_acc),
            "by_critical_framing": _finalize_group(
                by_crit_acc,
                order=["0 cụm", "1-2 cụm", ">=3 cụm hoặc ở tiêu đề"],
            ),
            "passed_stems": passed_stems,
            "failed_stems": failed_stems_all,
            "archived_failed_stems": archived_failed_stems,
            "unmatched_failed_stems": unmatched_failed_stems,
            "failed_details": failed_details,
            "memory_sync": memory_sync,
            "saved_report_md": None,
            "saved_report_json": None,
        }

        if save_report:
            report_dir = getattr(self.cfg, "report_dir", self.cfg.root / "report")
            report_dir.mkdir(parents=True, exist_ok=True)
            ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
            md_path = report_dir / f"phan_tich_{clean_report_name}_{ts_tag}.md"
            json_path = report_dir / f"phan_tich_{clean_report_name}_{ts_tag}.json"
            report_obj["saved_report_md"] = str(md_path)
            report_obj["saved_report_json"] = str(json_path)
            md_path.write_text(self._build_markdown_report(report_obj), encoding="utf-8")
            write_json_atomic(json_path, report_obj)

        return report_obj
