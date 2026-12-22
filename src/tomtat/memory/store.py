"""Lưu trữ, schema, cache an toàn luồng và sổ tay quy tắc cho `work/learned_memory.json`."""
from __future__ import annotations

import copy
from datetime import datetime
import os
from pathlib import Path
import re
import threading

from .. import STYLES
from ..state import read_json, write_json_atomic
from ..textutil import nfc


MEMORY_SCHEMA_VERSION = 2
MAX_LABEL_CORRECTIONS = 300       # Giữ lịch sử sửa nhãn khó dài hạn (trước đây chỉ giữ 15)
MAX_STYLE_EXAMPLES_PER_STYLE = 2  # Giữ tương thích ngược bucket cũ (2 mẫu mới nhất/phong cách)
MAX_APPROVED_HISTORY = 3500       # Kho bài đã duyệt + mẫu Đạt xác thực dùng cho truy xuất tương đồng (Dynamic Few-Shot)
MAX_SUSPICIOUS_HISTORY = 1000     # Kho quyết định file nghi hủy / hủy thủ công

TOP_K_LABEL_EXAMPLES = 6          # Số ví dụ đưa vào prompt Gán nhãn mỗi lần gọi
TOP_K_STYLE_EXAMPLES = 2          # Số bài mẫu đưa vào prompt Biên soạn mỗi lần gọi

# Ngưỡng hiệu chỉnh luật mềm nghi hủy (Phương án 2A)
CALIBRATION_MIN_SAMPLES = 6       # Cần tối thiểu 6 lần người duyệt đánh giá mới tự hiệu chỉnh
CALIBRATION_MAX_PRECISION = 0.25  # Tỉ lệ báo đúng <= 25% (báo nhầm >= 75%) -> tự hạ luật mềm
HARD_SUSPICIOUS_RULES = frozenset({"empty_doc", "too_short"})

# Ngưỡng so khớp đối chiếu cảnh báo file hủy mới (Phương án 2B)
LEARNED_SUSP_MIN_TEXT_SIM = 0.28
LEARNED_SUSP_SINGLE_THRESHOLD = 0.48
LEARNED_SUSP_CLUSTER_AVG_THRESHOLD = 0.36
LEARNED_SUSP_CLUSTER_SECOND_MIN = 0.30
LEARNED_SUSP_VALID_MARGIN = 0.08

SUSPICIOUS_RULE_LABELS_VI: dict[str, str] = {
    "empty_doc": "File rỗng không có nội dung (luật cứng)",
    "too_short": "File quá ngắn < 35 từ (luật cứng)",
    "bank_receipt": "Biên lai / tin nhắn chuyển tiền ngân hàng",
    "url_dump": "Danh sách đường link / URL liên kết",
    "address_semicolons": "Danh bạ địa chỉ / chấm phẩy dày đặc",
    "han_radicals": "Từ điển / bộ thủ chữ Hán tra cứu",
    "vocab_list": "Danh sách từ vựng / giải nghĩa cơ học",
    "province_table": "Bảng số liệu / lịch trình 63 tỉnh thành",
    "word_repetition": "Lặp một từ bất thường",
    "low_vocab_diversity": "Độ đa dạng từ vựng quá thấp",
    "consecutive_dup_units": "Lặp câu / đoạn nguyên văn liên tiếp",
    "fragmented_units": "Cắt đoạn vụn vặt (< 2,5 từ/đoạn)",
    "high_noise_chars": "Chứa quá nhiều ký tự lạ / ký hiệu rác",
}

_MEM_STOPWORDS = frozenset({
    "và", "của", "các", "có", "cho", "là", "trong", "để", "với", "những", "người", "được",
    "khi", "đã", "sẽ", "ở", "này", "đó", "ra", "vào", "về", "thì", "mà", "như", "theo",
    "tại", "một", "lại", "từ", "phải", "lên", "bị", "hay", "cũng", "đến", "trên", "rất",
    "nhiều", "nhưng", "bởi", "vì", "do", "tự", "nào", "cả", "nữa", "qua", "sau", "trước",
    "không", "nhưng", "hoặc", "nếu", "còn", "đang", "rồi", "nên", "cùng", "hơn", "nhất",
    "vẫn", "chỉ", "mới", "đều", "đây", "kia", "ấy", "họ", "nó", "ta", "chúng", "việc",
})

_TOKEN_RE = re.compile(r"[0-9a-zà-ỹđ_]+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

_MEMORY_LOCK = threading.RLock()
_MEMORY_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_MEMORY_SAVE_GEN: dict[str, int] = {}
_TOKEN_TF_CACHE: dict[str, tuple[int, dict[str, float]]] = {}
_SUSP_CORPUS_INDEX_CACHE: dict[str, tuple[tuple[str, int, int, int], "_SuspiciousCorpusIndex"]] = {}
_TOKEN_TF_CACHE_MAX = 4096
_LEARNED_SUSP_RESULT_CACHE_MAX = 1024


def memory_path(work_dir: Path) -> Path:
    return Path(work_dir) / "learned_memory.json"

def _default_distilled_rules() -> dict:
    return {
        "enabled": True,
        "label_rules": [],
        "extract_rules": [],
        "abstract_rules": [],
        "style_rules": {s: [] for s in STYLES},
        "judge_calibration_notes": [],
        "summary": "",
        "model_used": "",
        "source_approved_count": 0,
        "source_corrections_count": 0,
        "updated_at": None,
    }

def _default_memory() -> dict:
    return {
        "schema_version": MEMORY_SCHEMA_VERSION,
        "total_approved_learned": 0,
        "updated_at": None,
        "label_corrections": [],
        "style_examples": {s: [] for s in STYLES},
        "approved_history": [],
        "suspicious_history": [],
        "suspicious_rule_stats": {},
        "suspicious_calibration_disabled": False,
        "distilled_rules": _default_distilled_rules(),
    }

def _normalize_str_list(items: object, *, limit: int = 20) -> list[str]:
    if not isinstance(items, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = nfc(str(raw or "")).strip()
        s = re.sub(r"^[-•*]+\s*", "", s).strip()
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= limit:
            break
    return out

def recompute_suspicious_rule_stats(suspicious_history: list[dict]) -> dict[str, dict]:
    """Tính lại bảng thống kê đúng/nhầm (`tp`/`fp`/`suppressed`) theo từng luật nghi hủy."""
    counts: dict[str, list[int]] = {}  # rule_id -> [tp, fp]
    for item in suspicious_history or []:
        if not isinstance(item, dict):
            continue
        dec = str(item.get("decision") or "").strip().lower()
        if dec not in ("invalid", "valid"):
            continue
        rules = item.get("triggered_rules") or []
        for rid in set(str(r).strip() for r in rules if r):
            if rid == "learned_similar_invalid":
                continue
            pair = counts.setdefault(rid, [0, 0])
            if dec == "invalid":
                pair[0] += 1
            else:
                pair[1] += 1

    stats: dict[str, dict] = {}
    for rid, (tp, fp) in sorted(counts.items()):
        total = tp + fp
        precision = round(tp / total, 3) if total else 0.0
        suppressed = bool(
            rid not in HARD_SUSPICIOUS_RULES
            and total >= CALIBRATION_MIN_SAMPLES
            and (tp / total) <= CALIBRATION_MAX_PRECISION
        )
        stats[rid] = {
            "rule_id": rid,
            "label_vi": SUSPICIOUS_RULE_LABELS_VI.get(rid, rid),
            "hard": rid in HARD_SUSPICIOUS_RULES,
            "tp": tp,
            "fp": fp,
            "total": total,
            "precision": precision,
            "suppressed": suppressed,
        }
    return stats

def _ensure_memory_schema(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return _default_memory()
    data.setdefault("schema_version", MEMORY_SCHEMA_VERSION)
    data.setdefault("total_approved_learned", 0)
    data.setdefault("updated_at", None)
    data.setdefault("label_corrections", [])
    se = data.setdefault("style_examples", {})
    if not isinstance(se, dict):
        se = {}
        data["style_examples"] = se
    for s in STYLES:
        se.setdefault(s, [])

    # Di trú dữ liệu v1 -> v2: seed `approved_history` từ `style_examples` & `label_corrections` cũ nếu trống
    if "approved_history" not in data or not isinstance(data.get("approved_history"), list):
        seeded: list[dict] = []
        seen_stems: set[str] = set()
        for style_name in STYLES:
            for ex in se.get(style_name) or []:
                if not isinstance(ex, dict):
                    continue
                st_name = str(ex.get("stem") or "").strip()
                if not st_name or st_name in seen_stems:
                    continue
                seen_stems.add(st_name)
                seeded.append({
                    "stem": st_name,
                    "n_docs": int(ex.get("n_docs") or 1),
                    "ai_guessed": style_name,
                    "ai_confidence": "",
                    "human_approved": style_name,
                    "label_corrected": False,
                    "snippet": str(ex.get("extract_sample") or "")[:550],
                    "compress": float(ex.get("compress") or 0.3),
                    "ratio_bt": float(ex.get("ratio_bt") or 0.6),
                    "extract_sample": str(ex.get("extract_sample") or "")[:700],
                    "abstract_sample": str(ex.get("abstract_sample") or "")[:900],
                    "abstract_edited": bool(ex.get("edits_note")),
                    "edits_note": str(ex.get("edits_note") or ""),
                    "learned_at": ex.get("learned_at"),
                })
        for corr in data.get("label_corrections") or []:
            if not isinstance(corr, dict):
                continue
            st_name = str(corr.get("stem") or "").strip()
            h_style = str(corr.get("human_approved") or "").strip()
            ai_g = str(corr.get("ai_guessed") or "").strip()
            if not st_name:
                continue
            if st_name in seen_stems:
                for row in seeded:
                    if row["stem"] == st_name:
                        row["ai_guessed"] = ai_g or row["ai_guessed"]
                        row["label_corrected"] = bool(ai_g and ai_g != h_style)
                        if corr.get("snippet"):
                            row["snippet"] = str(corr["snippet"])[:550]
                        break
                continue
            seen_stems.add(st_name)
            seeded.append({
                "stem": st_name,
                "n_docs": 1,
                "ai_guessed": ai_g,
                "ai_confidence": "",
                "human_approved": h_style,
                "label_corrected": bool(ai_g and ai_g != h_style),
                "snippet": str(corr.get("snippet") or "")[:550],
                "compress": 0.3,
                "ratio_bt": 0.6,
                "extract_sample": "",
                "abstract_sample": "",
                "abstract_edited": False,
                "edits_note": "",
                "learned_at": corr.get("learned_at"),
            })
        data["approved_history"] = seeded[:MAX_APPROVED_HISTORY]

    if "suspicious_history" not in data or not isinstance(data.get("suspicious_history"), list):
        data["suspicious_history"] = []
    data.setdefault("suspicious_calibration_disabled", False)
    data["suspicious_rule_stats"] = recompute_suspicious_rule_stats(data["suspicious_history"])

    dr = data.get("distilled_rules")
    base_dr = _default_distilled_rules()
    if isinstance(dr, dict):
        base_dr["enabled"] = bool(dr.get("enabled", True))
        base_dr["label_rules"] = _normalize_str_list(dr.get("label_rules"), limit=15)
        base_dr["extract_rules"] = _normalize_str_list(dr.get("extract_rules"), limit=10)
        base_dr["abstract_rules"] = _normalize_str_list(dr.get("abstract_rules"), limit=12)
        sr = dr.get("style_rules") if isinstance(dr.get("style_rules"), dict) else {}
        base_dr["style_rules"] = {
            s: _normalize_str_list(sr.get(s), limit=5) for s in STYLES
        }
        base_dr["judge_calibration_notes"] = _normalize_str_list(dr.get("judge_calibration_notes"), limit=8)
        base_dr["summary"] = nfc(str(dr.get("summary") or "")).strip()
        base_dr["model_used"] = str(dr.get("model_used") or "").strip()
        base_dr["source_approved_count"] = int(dr.get("source_approved_count") or 0)
        base_dr["source_corrections_count"] = int(dr.get("source_corrections_count") or 0)
        base_dr["updated_at"] = dr.get("updated_at")
    data["distilled_rules"] = base_dr
    data["schema_version"] = MEMORY_SCHEMA_VERSION
    return data

def _memory_cache_key(p: Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))

def _load_memory_snapshot_unlocked(work_dir: Path) -> tuple[tuple[str, int, int, int], dict]:
    """Đọc bộ nhớ cùng chữ ký phiên bản `(cache_key, mtime_ns, size, gen)` từ cache RAM."""
    p = memory_path(work_dir)
    cache_key = _memory_cache_key(p)
    try:
        st_stat = os.stat(p)
        sig = (st_stat.st_mtime_ns, st_stat.st_size)
    except OSError:
        if cache_key in _MEMORY_CACHE or cache_key in _SUSP_CORPUS_INDEX_CACHE:
            _MEMORY_CACHE.pop(cache_key, None)
            _SUSP_CORPUS_INDEX_CACHE.pop(cache_key, None)
            _MEMORY_SAVE_GEN[cache_key] = _MEMORY_SAVE_GEN.get(cache_key, 0) + 1
        return (cache_key, 0, 0, _MEMORY_SAVE_GEN.get(cache_key, 0)), _default_memory()

    cached = _MEMORY_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        gen = _MEMORY_SAVE_GEN.get(cache_key, 0)
        return (cache_key, sig[0], sig[1], gen), cached[1]

    raw = read_json(p)
    mem = _ensure_memory_schema(raw)
    gen = _MEMORY_SAVE_GEN.get(cache_key, 0) + 1
    _MEMORY_SAVE_GEN[cache_key] = gen
    _MEMORY_CACHE[cache_key] = (sig, mem)
    _SUSP_CORPUS_INDEX_CACHE.pop(cache_key, None)
    return (cache_key, sig[0], sig[1], gen), mem

def _load_memory_cached_unlocked(work_dir: Path) -> dict:
    """Đọc bộ nhớ từ cache RAM theo `(mtime_ns, size)` — caller không được đột biến dict trả về."""
    return _load_memory_snapshot_unlocked(work_dir)[1]

def _save_memory_unlocked(work_dir: Path, mem: dict) -> dict:
    p = memory_path(work_dir)
    mem["schema_version"] = MEMORY_SCHEMA_VERSION
    mem["updated_at"] = datetime.now().isoformat(timespec="seconds")
    write_json_atomic(p, mem)
    cache_key = _memory_cache_key(p)
    _MEMORY_SAVE_GEN[cache_key] = _MEMORY_SAVE_GEN.get(cache_key, 0) + 1
    _SUSP_CORPUS_INDEX_CACHE.pop(cache_key, None)
    try:
        st_stat = os.stat(p)
        _MEMORY_CACHE[cache_key] = ((st_stat.st_mtime_ns, st_stat.st_size), copy.deepcopy(mem))
    except OSError:
        _MEMORY_CACHE.pop(cache_key, None)
    return mem

def load_memory(work_dir: Path) -> dict:
    with _MEMORY_LOCK:
        return copy.deepcopy(_load_memory_cached_unlocked(work_dir))

def _prune_approved_history(history: list[dict], max_items: int = MAX_APPROVED_HISTORY) -> list[dict]:
    """Giữ tối đa `max_items`, ưu tiên bảo toàn tuyệt đối mẫu Đạt xác thực (`verified_pass`) và ca sửa nhãn/biên soạn."""
    if len(history) <= max_items:
        return history
    tier1 = [
        h for h in history
        if h.get("eval_status") == "verified_pass" and not h.get("eval_failed")
    ]
    tier1_ids = {id(x) for x in tier1}
    tier2 = [
        h for h in history
        if id(h) not in tier1_ids and (h.get("label_corrected") or h.get("abstract_edited"))
    ]
    tier2_ids = {id(x) for x in tier2}
    tier3 = [h for h in history if id(h) not in tier1_ids and id(h) not in tier2_ids]
    kept: list[dict] = []
    for bucket in (tier1, tier2, tier3):
        rem = max_items - len(kept)
        if rem <= 0:
            break
        kept.extend(bucket[:rem])
    kept_set = {id(x) for x in kept}
    return [h for h in history if id(h) in kept_set][:max_items]

def update_distilled_rules(
    work_dir: Path,
    *,
    enabled: bool | None = None,
    label_rules: list[str] | None = None,
    extract_rules: list[str] | None = None,
    abstract_rules: list[str] | None = None,
    style_rules: dict[str, list[str]] | None = None,
    judge_calibration_notes: list[str] | None = None,
    summary: str | None = None,
    model_used: str | None = None,
    source_approved_count: int | None = None,
    source_corrections_count: int | None = None,
) -> dict:
    """Cập nhật Sổ tay quy tắc (do AI Flash-Lite đúc kết hoặc người dùng chỉnh tay)."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        dr = mem.setdefault("distilled_rules", _default_distilled_rules())
        if enabled is not None:
            dr["enabled"] = bool(enabled)
        if label_rules is not None:
            dr["label_rules"] = _normalize_str_list(label_rules, limit=15)
        if extract_rules is not None:
            dr["extract_rules"] = _normalize_str_list(extract_rules, limit=10)
        if abstract_rules is not None:
            dr["abstract_rules"] = _normalize_str_list(abstract_rules, limit=12)
        if style_rules is not None and isinstance(style_rules, dict):
            cur_sr = dr.setdefault("style_rules", {s: [] for s in STYLES})
            for s in STYLES:
                if s in style_rules:
                    cur_sr[s] = _normalize_str_list(style_rules[s], limit=5)
        if judge_calibration_notes is not None:
            dr["judge_calibration_notes"] = _normalize_str_list(judge_calibration_notes, limit=8)
        if summary is not None:
            dr["summary"] = nfc(str(summary)).strip()
        if model_used is not None:
            dr["model_used"] = str(model_used).strip()
        if source_approved_count is not None:
            dr["source_approved_count"] = int(source_approved_count)
        if source_corrections_count is not None:
            dr["source_corrections_count"] = int(source_corrections_count)
        dr["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_memory_unlocked(work_dir, mem)
    return get_memory_summary(work_dir)

def get_memory_summary(work_dir: Path) -> dict:
    """Trả về thông tin tổng quan đầy đủ cho giao diện hộp thoại '🧠 Bộ nhớ học'."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))

    hist = mem.get("approved_history") or []
    by_style = {s: 0 for s in STYLES}
    verified_pass_cnt = 0
    verified_fail_cnt = 0
    for h in hist:
        st_name = h.get("human_approved")
        if st_name in by_style:
            by_style[st_name] += 1
        if h.get("eval_failed") or h.get("eval_status") == "verified_fail":
            verified_fail_cnt += 1
        elif h.get("eval_status") == "verified_pass":
            verified_pass_cnt += 1

    susp_hist = mem.get("suspicious_history") or []
    inv_cnt = sum(1 for x in susp_hist if x.get("decision") == "invalid")
    val_cnt = sum(1 for x in susp_hist if x.get("decision") == "valid")
    dr = mem.get("distilled_rules") or _default_distilled_rules()
    total_rules = (
        len(dr.get("label_rules") or [])
        + len(dr.get("extract_rules") or [])
        + len(dr.get("abstract_rules") or [])
        + sum(len(v or []) for v in (dr.get("style_rules") or {}).values())
        + len(dr.get("judge_calibration_notes") or [])
    )

    rule_stats_list = sorted(
        (mem.get("suspicious_rule_stats") or {}).values(),
        key=lambda r: (-int(r.get("total") or 0), str(r.get("rule_id") or "")),
    )
    recent_susp = [
        {
            "stem": x.get("stem", ""),
            "decision": x.get("decision", ""),
            "source": x.get("source", ""),
            "user_reason": x.get("user_reason", ""),
            "triggered_rules": x.get("triggered_rules") or [],
            "snippet": str(x.get("snippet") or "")[:180],
            "decided_at": x.get("decided_at") or "",
        }
        for x in susp_hist[:30]
    ]

    return {
        "schema_version": mem.get("schema_version", MEMORY_SCHEMA_VERSION),
        "total_approved_learned": int(mem.get("total_approved_learned") or 0),
        "updated_at": mem.get("updated_at"),
        "history_count": len(hist),
        "history_by_style": by_style,
        "verified_pass_count": verified_pass_cnt,
        "verified_fail_count": verified_fail_cnt,
        "corrections_count": len(mem.get("label_corrections") or []),
        "suspicious_total_count": len(susp_hist),
        "suspicious_invalid_count": inv_cnt,
        "suspicious_valid_count": val_cnt,
        "calibration_enabled": not bool(mem.get("suspicious_calibration_disabled", False)),
        "calibration_min_samples": CALIBRATION_MIN_SAMPLES,
        "calibration_max_precision": CALIBRATION_MAX_PRECISION,
        "suspicious_rule_stats": rule_stats_list,
        "suspicious_recent": recent_susp,
        "distilled_rules": dr,
        "distilled_rules_count": total_rules,
    }

def get_memory_compact_stats(work_dir: Path) -> dict:
    """Bản tóm tắt siêu nhẹ (đọc từ cache RAM) để trả kèm trong `/api/files`."""
    with _MEMORY_LOCK:
        mem = _load_memory_cached_unlocked(work_dir)
        dr = mem.get("distilled_rules") or {}
        total_rules = (
            len(dr.get("label_rules") or [])
            + len(dr.get("abstract_rules") or [])
            + sum(len(v or []) for v in (dr.get("style_rules") or {}).values())
        )
        susp_hist = mem.get("suspicious_history") or []
        hist = mem.get("approved_history") or []
        verified_pass_cnt = sum(
            1 for h in hist
            if isinstance(h, dict) and h.get("eval_status") == "verified_pass" and not h.get("eval_failed")
        )
        verified_fail_cnt = sum(
            1 for h in hist
            if isinstance(h, dict) and (h.get("eval_failed") or h.get("eval_status") == "verified_fail")
        )
        return {
            "total_approved_learned": int(mem.get("total_approved_learned") or 0),
            "history_count": len(hist),
            "verified_pass_count": verified_pass_cnt,
            "verified_fail_count": verified_fail_cnt,
            "corrections_count": len(mem.get("label_corrections") or []),
            "suspicious_invalid_count": sum(1 for x in susp_hist if x.get("decision") == "invalid"),
            "suspicious_valid_count": sum(1 for x in susp_hist if x.get("decision") == "valid"),
            "distilled_rules_count": total_rules,
            "distilled_rules_enabled": bool(dr.get("enabled", True)),
        }


def sync_eval_failed_flags(
    work_dir: Path,
    *,
    failed_stems: object = (),
    passed_stems: object = (),
) -> dict:
    """Đồng bộ cờ `eval_failed` trong `approved_history` (work/learned_memory.json) theo kết quả chấm điểm.

    - Gắn `eval_failed = True` cho các bài không đạt để lọc sạch khỏi Dynamic Few-Shot và Sổ tay quy tắc.
    - Gỡ cờ `eval_failed` nếu bài đã đạt ở đợt chấm mới nhất.
    """
    fail_set = {
        Path(str(s)).stem.strip()
        for s in (failed_stems or ())
        if str(s or "").strip()
    }
    pass_set = {
        Path(str(s)).stem.strip()
        for s in (passed_stems or ())
        if str(s or "").strip()
    } - fail_set

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        hist = mem.get("approved_history") or []
        marked_failed = 0
        cleared_passed = 0
        changed = False
        for item in hist:
            if not isinstance(item, dict):
                continue
            stem = str(item.get("stem") or "").strip()
            if not stem:
                continue
            if stem in fail_set:
                if not item.get("eval_failed") or item.get("eval_status") != "verified_fail":
                    item["eval_failed"] = True
                    item["eval_status"] = "verified_fail"
                    changed = True
                marked_failed += 1
            elif stem in pass_set:
                if item.get("eval_failed"):
                    item.pop("eval_failed", None)
                    cleared_passed += 1
                    changed = True
                if item.get("eval_status") != "verified_pass":
                    item["eval_status"] = "verified_pass"
                    changed = True
        if changed:
            _save_memory_unlocked(work_dir, mem)
        total_eval_failed = sum(1 for x in hist if isinstance(x, dict) and x.get("eval_failed"))
        total_verified_pass = sum(
            1 for x in hist
            if isinstance(x, dict) and x.get("eval_status") == "verified_pass" and not x.get("eval_failed")
        )
        return {
            "marked_failed": marked_failed,
            "cleared_passed": cleared_passed,
            "changed": changed,
            "total_eval_failed": total_eval_failed,
            "total_verified_pass": total_verified_pass,
        }


def sync_verified_eval_samples(work_dir: Path, records: list[dict]) -> dict:
    """Hợp nhất các mẫu đã chấm thật (`verified_pass` / `verified_fail`) từ `eval_corpus` vào `learned_memory.json`.

    - Cập nhật `eval_status`, `eval_failed`, `total_words`, `length_bucket`, `has_query`, `extract_words`, `abstract_words`.
    - Nâng cấp `snippet`/`extract_sample`/`abstract_sample` sang bản sạch cắt theo ranh giới câu nếu bản mới đầy đủ hơn.
    - Bảo toàn `ai_guessed`, `ai_confidence`, `label_corrected`, `abstract_edited`, `edits_note` đã học trước đó.
    - Dọn sạch bài `verified_fail` khỏi `style_examples` cũ.
    """
    if not records:
        return {
            "inserted": 0,
            "updated": 0,
            "verified_pass_total": 0,
            "verified_fail_total": 0,
            "changed": False,
        }

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        hist: list[dict] = mem.setdefault("approved_history", [])
        by_stem: dict[str, dict] = {}
        for item in hist:
            if isinstance(item, dict):
                st_name = str(item.get("stem") or "").strip()
                if st_name and st_name not in by_stem:
                    by_stem[st_name] = item

        inserted = 0
        updated = 0
        fail_stems_seen: set[str] = set()
        now_str = datetime.now().isoformat(timespec="seconds")

        for rec in records:
            if not isinstance(rec, dict):
                continue
            stem = str(rec.get("stem") or "").strip()
            h_style = nfc(str(rec.get("human_approved") or "")).strip()
            eval_status = str(rec.get("eval_status") or "").strip()
            if not stem or h_style not in STYLES or eval_status not in ("verified_pass", "verified_fail"):
                continue
            is_fail = eval_status == "verified_fail" or bool(rec.get("eval_failed"))
            if is_fail:
                fail_stems_seen.add(stem)

            existing = by_stem.get(stem)
            if existing is not None:
                existing["human_approved"] = h_style
                existing["eval_status"] = "verified_fail" if is_fail else "verified_pass"
                if is_fail:
                    existing["eval_failed"] = True
                else:
                    existing.pop("eval_failed", None)
                if rec.get("eval_report_id"):
                    existing["eval_report_id"] = str(rec["eval_report_id"])
                for k in ("n_docs", "total_words", "length_bucket", "extract_words", "abstract_words", "compress", "ratio_bt"):
                    if rec.get(k) is not None and rec.get(k) != "":
                        existing[k] = rec[k]
                if "has_query" in rec:
                    existing["has_query"] = bool(rec["has_query"])
                if rec.get("features") and not existing.get("features"):
                    existing["features"] = rec["features"]
                # Nâng cấp text nếu bản mới sạch và đầy đủ hơn bản bị cắt cụt 700/900 ký tự trước đây
                for tk in ("snippet", "extract_sample", "abstract_sample"):
                    new_t = str(rec.get(tk) or "").strip()
                    old_t = str(existing.get(tk) or "").strip()
                    if new_t and (not old_t or len(new_t) > len(old_t)):
                        existing[tk] = new_t
                if rec.get("failed_metrics") is not None:
                    existing["failed_metrics"] = list(rec["failed_metrics"])
                updated += 1
            else:
                new_entry = {
                    "stem": stem,
                    "n_docs": int(rec.get("n_docs") or 1),
                    "has_query": bool(rec.get("has_query", False)),
                    "total_words": int(rec.get("total_words") or 0),
                    "length_bucket": str(rec.get("length_bucket") or ""),
                    "extract_words": int(rec.get("extract_words") or 0),
                    "abstract_words": int(rec.get("abstract_words") or 0),
                    "ai_guessed": h_style,
                    "ai_confidence": "",
                    "human_approved": h_style,
                    "label_corrected": False,
                    "eval_status": "verified_fail" if is_fail else "verified_pass",
                    "eval_report_id": str(rec.get("eval_report_id") or ""),
                    "snippet": str(rec.get("snippet") or ""),
                    "features": rec.get("features") or {},
                    "compress": float(rec.get("compress") or 0.3),
                    "ratio_bt": float(rec.get("ratio_bt") or 0.6),
                    "extract_sample": str(rec.get("extract_sample") or ""),
                    "abstract_sample": str(rec.get("abstract_sample") or ""),
                    "abstract_edited": False,
                    "edits_note": "",
                    "learned_at": str(rec.get("learned_at") or now_str),
                }
                if is_fail:
                    new_entry["eval_failed"] = True
                    new_entry["failed_metrics"] = list(rec.get("failed_metrics") or [])
                hist.append(new_entry)
                by_stem[stem] = new_entry
                inserted += 1

        # Dọn bucket style_examples cũ khỏi mọi stem đã trượt
        se = mem.setdefault("style_examples", {s: [] for s in STYLES})
        for s_name in STYLES:
            bucket = [x for x in (se.get(s_name) or []) if str(x.get("stem") or "") not in fail_stems_seen]
            se[s_name] = bucket[:MAX_STYLE_EXAMPLES_PER_STYLE]

        mem["approved_history"] = _prune_approved_history(hist, MAX_APPROVED_HISTORY)
        mem["total_approved_learned"] = max(
            int(mem.get("total_approved_learned") or 0),
            len(mem["approved_history"]),
        )
        _save_memory_unlocked(work_dir, mem)

        vp_total = sum(
            1 for x in mem["approved_history"]
            if isinstance(x, dict) and x.get("eval_status") == "verified_pass" and not x.get("eval_failed")
        )
        vf_total = sum(
            1 for x in mem["approved_history"]
            if isinstance(x, dict) and (x.get("eval_failed") or x.get("eval_status") == "verified_fail")
        )
        return {
            "inserted": inserted,
            "updated": updated,
            "verified_pass_total": vp_total,
            "verified_fail_total": vf_total,
            "history_total": len(mem["approved_history"]),
            "changed": bool(inserted or updated),
        }
