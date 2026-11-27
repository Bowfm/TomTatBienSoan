"""Bộ nhớ tự học tích lũy (Dynamic Few-Shot, Adaptive Suspicious Learning & Distilled Rules).

Toàn bộ dữ liệu tự học được lưu tập trung tại `work/learned_memory.json` (Schema v2, tương thích ngược
hoàn toàn với v1, không bị xóa khi dọn batch cuối ngày và được bảo vệ bởi `updater.py` / `push_helper.py`):
1. Phương án 1: Lưu toàn bộ lịch sử bài đã duyệt (`approved_history`, tối đa 2.000 bài) và lịch sử sửa nhãn
   (`label_corrections`, tối đa 300 ca), dùng TF-IDF unigram+bigram tiếng Việt (thuần Python, 0 API) để
   truy xuất đúng các bài tương đồng nhất đưa vào prompt Gán nhãn & Biên soạn.
2. Phương án 2: Lưu lịch sử quyết định file nghi hủy & file đánh dấu hủy thủ công (`suspicious_history`),
   tự động hiệu chỉnh luật mềm báo nhầm nhiều (`suspicious_rule_stats`) và cảnh báo file tương đồng với
   các bài đã hủy theo cơ chế đối chiếu (contrastive similarity, 0 API).
3. Phương án 3: Lưu và áp dụng Sổ tay quy tắc đúc kết (`distilled_rules`) được tổng hợp riêng trên
   `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite` (0 RPD model chính) theo yêu cầu người dùng.
"""
from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import math
import os
from pathlib import Path
import re
import threading

from . import STYLES
from .state import read_json, write_json_atomic
from .textutil import (
    count_words,
    find_foreign_latin_words,
    find_foreign_script_chars,
    find_improper_abbreviations,
    nfc,
)

MEMORY_SCHEMA_VERSION = 2
MAX_LABEL_CORRECTIONS = 300       # Giữ lịch sử sửa nhãn khó dài hạn (trước đây chỉ giữ 15)
MAX_STYLE_EXAMPLES_PER_STYLE = 2  # Giữ tương thích ngược bucket cũ (2 mẫu mới nhất/phong cách)
MAX_APPROVED_HISTORY = 2000       # Kho bài đã duyệt dùng cho truy xuất tương đồng (Dynamic Few-Shot)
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


@dataclass(frozen=True)
class _IndexedSuspDoc:
    stem: str
    item: dict
    tf_w: dict[str, float]
    base_d_sq_full: float


@dataclass
class _SuspiciousCorpusIndex:
    suppressed_rules: frozenset[str]
    invalid_entries: tuple[_IndexedSuspDoc, ...]
    valid_entries: tuple[_IndexedSuspDoc, ...]
    all_entries: tuple[_IndexedSuspDoc, ...]
    base_df: dict[str, int]
    base_idf_full: dict[str, float]
    indices_by_stem: dict[str, tuple[int, ...]]
    n_total: int
    result_cache: dict[tuple[str, bytes], dict] = field(default_factory=dict)


def _units_content_digest(units_data: dict) -> bytes:
    """Băm nội dung docs/units để nhận diện thay đổi mà không bị stale cache khi dict bị sửa."""
    parts: list[str] = []
    for d in units_data.get("docs") or ():
        parts.append("\x1e")
        for u in d.get("units") or ():
            parts.append(f"{u.get('words', 0)}\x1f{u.get('text', '')}")
    return hashlib.blake2b("\x1d".join(parts).encode("utf-8"), digest_size=16).digest()


def memory_path(work_dir: Path) -> Path:
    return Path(work_dir) / "learned_memory.json"


def _default_distilled_rules() -> dict:
    return {
        "enabled": True,
        "label_rules": [],
        "abstract_rules": [],
        "style_rules": {s: [] for s in STYLES},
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
        base_dr["abstract_rules"] = _normalize_str_list(dr.get("abstract_rules"), limit=12)
        sr = dr.get("style_rules") if isinstance(dr.get("style_rules"), dict) else {}
        base_dr["style_rules"] = {
            s: _normalize_str_list(sr.get(s), limit=5) for s in STYLES
        }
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


# ------------------------------------------------------------------ Text & Feature Similarity (Pure Python)

def _tokenize_vi(text: str | None) -> list[str]:
    """Tách từ tiếng Việt thành danh sách unigram + bigram (NFC, viết thường, lọc stopword)."""
    raw = nfc(str(text or "")).lower()
    if not raw:
        return []
    words = [
        tok for tok in _TOKEN_RE.findall(raw)
        if (len(tok) >= 2 or tok.isdigit()) and tok not in _MEM_STOPWORDS
    ]
    if not words:
        return []
    # Giới hạn độ dài token để tính toán luôn < 5ms trên văn bản rất dài
    words = words[:320]
    tokens = list(words)
    for i in range(len(words) - 1):
        tokens.append(f"{words[i]}_{words[i + 1]}")
    return tokens


def _compute_tfidf_cosine_batch(
    query_tokens: list[str],
    corpus_tokens_list: list[list[str]],
) -> list[float]:
    """Tính TF-IDF cosine similarity giữa `query_tokens` và từng tài liệu trong `corpus_tokens_list`."""
    if not query_tokens or not corpus_tokens_list:
        return [0.0] * len(corpus_tokens_list)

    n_docs = len(corpus_tokens_list) + 1
    df: Counter[str] = Counter()
    q_tf = Counter(query_tokens)
    for term in q_tf:
        df[term] += 1

    doc_tfs: list[Counter[str]] = []
    for toks in corpus_tokens_list:
        tf = Counter(toks)
        doc_tfs.append(tf)
        for term in tf:
            df[term] += 1

    # IDF mượt: log((N + 1) / (df + 1)) + 1.0
    idf = {term: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for term, cnt in df.items()}

    q_vec = {term: (1.0 + math.log(cnt)) * idf[term] for term, cnt in q_tf.items()}
    q_norm = math.sqrt(sum(v * v for v in q_vec.values()))
    if q_norm <= 0.0:
        return [0.0] * len(corpus_tokens_list)

    scores: list[float] = []
    for tf in doc_tfs:
        if not tf:
            scores.append(0.0)
            continue
        dot = 0.0
        d_sq = 0.0
        for term, cnt in tf.items():
            w = (1.0 + math.log(cnt)) * idf[term]
            d_sq += w * w
            qv = q_vec.get(term)
            if qv is not None:
                dot += qv * w
        d_norm = math.sqrt(d_sq)
        scores.append(dot / (q_norm * d_norm) if d_norm > 0.0 else 0.0)
    return scores


def _build_representative_snippet(units_data: dict, max_chars: int = 550) -> str:
    """Trích đoạn đại diện của văn bản gốc (kết hợp phần đầu và phần giữa/cuối nếu bài dài)."""
    docs = units_data.get("docs") or []
    parts: list[str] = []
    for d in docs[:2]:
        units = d.get("units") or []
        if not units:
            continue
        head = [str(u.get("text") or "") for u in units[:3]]
        seg = f"[VB{d.get('n', 1)}] " + " ".join(head)
        if len(units) >= 10:
            mid = units[len(units) // 2]
            seg += " … " + str(mid.get("text") or "")
        parts.append(seg)
    full = nfc(" ".join(parts)).strip()
    return full[:max_chars]


def _full_text_from_units(units_data: dict, max_chars: int = 1800) -> str:
    docs = units_data.get("docs") or []
    all_units = [u for d in docs for u in (d.get("units") or [])]
    all_text = nfc(" ".join(str(u.get("text") or "") for u in all_units)).strip()
    if len(all_text) <= max_chars:
        return all_text
    head_len = int(max_chars * 0.65)
    tail_len = max_chars - head_len - 3
    return all_text[:head_len] + " … " + all_text[-tail_len:]


def extract_document_features(units_data: dict) -> dict:
    """Trích xuất vector đặc trưng cấu trúc phục vụ tự học phân biệt file nghi hủy."""
    docs = units_data.get("docs") or []
    all_units = [u for d in docs for u in (d.get("units") or [])]
    all_text = nfc(" ".join(str(u.get("text") or "") for u in all_units)).strip()
    total_w = sum(int(u.get("words") or 0) for u in all_units) or count_words(all_text)
    n_units = len(all_units)
    avg_w = (total_w / n_units) if n_units else 0.0
    short_units = sum(1 for u in all_units if int(u.get("words") or 0) <= 4)
    short_unit_ratio = (short_units / n_units) if n_units else 0.0

    urls = _URL_RE.findall(all_text)
    url_count = len(urls)
    url_density = min(1.0, sum(len(u) for u in urls) / max(1, len(all_text)))

    semis = all_text.count(";")
    semi_density = min(1.0, semis / max(1, total_w / 15.0))

    n_chars = max(1, len(all_text))
    digits = sum(1 for ch in all_text if ch.isdigit())
    digit_ratio = digits / n_chars

    alpha_chars = [ch for ch in all_text if ch.isalpha()]
    upper_ratio = (sum(1 for ch in alpha_chars if ch.isupper()) / len(alpha_chars)) if alpha_chars else 0.0

    std_chars = len(re.findall(r"[\w\s.,;:!?\"'()–—\-/]", all_text))
    noise_ratio = max(0.0, (len(all_text) - std_chars) / n_chars)

    tokens = re.findall(r"\b\w+\b", all_text.lower())
    vocab_div = (len(set(tokens)) / len(tokens)) if tokens else 0.0

    return {
        "total_words": int(total_w),
        "n_docs": len(docs),
        "n_units": n_units,
        "avg_words_per_unit": round(avg_w, 2),
        "short_unit_ratio": round(short_unit_ratio, 3),
        "url_count": url_count,
        "url_density": round(url_density, 3),
        "semicolon_count": semis,
        "semicolon_density": round(semi_density, 3),
        "digit_ratio": round(digit_ratio, 3),
        "noise_ratio": round(noise_ratio, 3),
        "vocab_div": round(vocab_div, 3),
        "upper_ratio": round(upper_ratio, 3),
    }


def _structural_similarity(f1: dict | None, f2: dict | None) -> float:
    """Độ tương đồng cấu trúc trong [0, 1] dựa trên các đặc trưng đã chuẩn hóa."""
    if not isinstance(f1, dict) or not isinstance(f2, dict):
        return 0.0
    specs = (
        ("avg_words_per_unit", 25.0),
        ("short_unit_ratio", 1.0),
        ("url_density", 0.4),
        ("semicolon_density", 1.0),
        ("digit_ratio", 0.3),
        ("noise_ratio", 0.25),
        ("vocab_div", 1.0),
        ("upper_ratio", 0.5),
    )
    diffs: list[float] = []
    for key, scale in specs:
        v1 = float(f1.get(key) or 0.0)
        v2 = float(f2.get(key) or 0.0)
        diffs.append(min(1.0, abs(v1 - v2) / scale))
    if not diffs:
        return 0.0
    return max(0.0, 1.0 - (sum(diffs) / len(diffs)))


def _prune_approved_history(history: list[dict], max_items: int = MAX_APPROVED_HISTORY) -> list[dict]:
    """Giữ tối đa `max_items`, ưu tiên bảo toàn các ca có sửa nhãn hoặc chỉnh sửa biên soạn."""
    if len(history) <= max_items:
        return history
    important = [h for h in history if h.get("label_corrected") or h.get("abstract_edited")]
    regular = [h for h in history if not (h.get("label_corrected") or h.get("abstract_edited"))]
    if len(important) >= max_items:
        return important[:max_items]
    keep_reg = max_items - len(important)
    kept_set = {id(x) for x in important} | {id(x) for x in regular[:keep_reg]}
    return [h for h in history if id(h) in kept_set][:max_items]


# ------------------------------------------------------------------ Ghi nhận kinh nghiệm bài duyệt (Phương án 1)

def record_approved_sample(
    work_dir: Path,
    units_data: dict,
    st: dict,
    final_style: str,
    final_extract: str,
    final_abstract: str,
) -> dict:
    """Ghi nhận kinh nghiệm mỗi khi người dùng bấm 'Duyệt & Ghi .docx'."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        stem = str(st.get("stem") or units_data.get("file") or "").replace(".docx", "").strip()
        lb = st.get("label") or {}
        ai_label = nfc(str(lb.get("model_label") or lb.get("ai_value") or lb.get("value") or "")).strip()
        ai_conf = str(lb.get("ai_confidence") or lb.get("confidence") or "").strip()
        final_style = nfc(str(final_style or "")).strip()

        snippet = _build_representative_snippet(units_data, max_chars=550)
        full_snippet = _full_text_from_units(units_data, max_chars=900)
        features = extract_document_features(units_data)
        now_str = datetime.now().isoformat(timespec="seconds")

        label_corrected = bool(final_style in STYLES and ai_label and ai_label != final_style)
        is_borderline = bool(final_style in STYLES and ai_conf in ("thap", "trung_binh"))

        # 1. Lưu lịch sử sửa nhãn (mở rộng lên MAX_LABEL_CORRECTIONS = 300)
        if label_corrected or is_borderline:
            corrs = [c for c in mem["label_corrections"] if c.get("stem") != stem]
            corrs.insert(0, {
                "stem": stem,
                "ai_guessed": ai_label or "(không rõ)",
                "ai_confidence": ai_conf,
                "human_approved": final_style,
                "label_corrected": label_corrected,
                "snippet": snippet,
                "learned_at": now_str,
            })
            mem["label_corrections"] = corrs[:MAX_LABEL_CORRECTIONS]

        # 2. Tính thông số nén / chỉnh sửa biên soạn
        total_w = int((units_data.get("budget") or {}).get("total_words") or 0)
        n_ext = count_words(final_extract)
        n_abs = count_words(final_abstract)
        compress = round(n_ext / total_w, 3) if total_w else 0.3
        ratio_bt = round(n_abs / n_ext, 3) if n_ext else 0.6

        edits_note = ""
        abstract_edited = False
        ai_orig_abs = (st.get("abstract") or {}).get("text", "").strip()
        if ai_orig_abs and final_abstract.strip() and nfc(ai_orig_abs) != nfc(final_abstract.strip()):
            abstract_edited = True
            diff_w = n_abs - count_words(ai_orig_abs)
            if abs(diff_w) >= 5:
                edits_note = (
                    f"Người duyệt đã {'rút ngắn bớt ' + str(-diff_w) if diff_w < 0 else 'bổ sung thêm ' + str(diff_w)} từ "
                    f"để đạt tỉ lệ B/T = {ratio_bt:.0%}."
                )
            else:
                edits_note = "Người duyệt đã tinh chỉnh câu chữ và dấu câu chuẩn xác hơn."

        # Cập nhật bucket style_examples (tương thích ngược)
        if final_style in STYLES and final_abstract.strip() and final_extract.strip():
            bucket = [ex for ex in mem["style_examples"].get(final_style, []) if ex.get("stem") != stem]
            bucket.insert(0, {
                "stem": stem,
                "style": final_style,
                "n_docs": len(units_data.get("docs") or []),
                "compress": compress,
                "ratio_bt": ratio_bt,
                "extract_sample": final_extract.strip()[:700],
                "abstract_sample": final_abstract.strip()[:900],
                "edits_note": edits_note,
                "learned_at": now_str,
            })
            mem["style_examples"][final_style] = bucket[:MAX_STYLE_EXAMPLES_PER_STYLE]

        # 3. Lưu vào kho lịch sử đầy đủ `approved_history` (Phương án 1 + đối chiếu bài hợp lệ cho Phương án 2)
        if final_style in STYLES:
            hist = [h for h in mem["approved_history"] if h.get("stem") != stem]
            hist.insert(0, {
                "stem": stem,
                "n_docs": len(units_data.get("docs") or []),
                "ai_guessed": ai_label or final_style,
                "ai_confidence": ai_conf,
                "human_approved": final_style,
                "label_corrected": label_corrected,
                "snippet": full_snippet,
                "features": features,
                "compress": compress,
                "ratio_bt": ratio_bt,
                "extract_sample": final_extract.strip()[:700],
                "abstract_sample": final_abstract.strip()[:900],
                "abstract_edited": abstract_edited,
                "edits_note": edits_note,
                "learned_at": now_str,
            })
            mem["approved_history"] = _prune_approved_history(hist, MAX_APPROVED_HISTORY)

        mem["total_approved_learned"] = int(mem.get("total_approved_learned", 0)) + 1
        return _save_memory_unlocked(work_dir, mem)


# ------------------------------------------------------------------ Truy xuất động cho Prompt (Phương án 1 & 3)

def format_label_memory(
    work_dir: Path,
    query_text: str = "",
    *,
    exclude_stem: str = "",
) -> str:
    """Tạo khối kinh nghiệm phân loại nhãn cho bước `label`:
    - Sổ tay quy tắc đúc kết (nếu bật và có quy tắc)
    - Top 6 ví dụ giống văn bản đang xét nhất (hoặc 6 ca gần nhất khi không có `query_text`).
    """
    with _MEMORY_LOCK:
        mem = _load_memory_cached_unlocked(work_dir)
        dr = mem.get("distilled_rules") or {}
        label_rules = list(dr.get("label_rules") or []) if dr.get("enabled", True) else []
        corrs = list(mem.get("label_corrections") or [])
        history = list(mem.get("approved_history") or [])

    sections: list[str] = []
    if label_rules:
        rule_lines = [f"- {r}" for r in label_rules[:10]]
        sections.append(
            "## QUY TẮC PHÂN LOẠI ĐÚC KẾT TỪ KINH NGHIỆM DUYỆT BÀI (ưu tiên tuân thủ):\n"
            + "\n".join(rule_lines)
        )

    # Hợp nhất kho ứng viên (khử trùng theo stem, loại trừ chính bài đang chạy)
    excl = str(exclude_stem or "").replace(".docx", "").strip()
    candidates: list[dict] = []
    seen_stems: set[str] = set()
    for c in corrs:
        st_name = str(c.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        h_style = str(c.get("human_approved") or "").strip()
        if h_style not in STYLES:
            continue
        seen_stems.add(st_name)
        ai_g = str(c.get("ai_guessed") or "").strip()
        is_corr = bool(c.get("label_corrected", bool(ai_g and ai_g != "(không rõ)" and ai_g != h_style)))
        candidates.append({
            "stem": st_name,
            "ai_guessed": ai_g or "(không rõ)",
            "ai_confidence": str(c.get("ai_confidence") or ""),
            "human_approved": h_style,
            "label_corrected": is_corr,
            "is_from_corrections": True,
            "snippet": str(c.get("snippet") or ""),
        })

    for h in history:
        st_name = str(h.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        h_style = str(h.get("human_approved") or "").strip()
        if h_style not in STYLES:
            continue
        snip = str(h.get("snippet") or "")
        if not snip:
            continue
        seen_stems.add(st_name)
        candidates.append({
            "stem": st_name,
            "ai_guessed": str(h.get("ai_guessed") or h_style),
            "ai_confidence": str(h.get("ai_confidence") or ""),
            "human_approved": h_style,
            "label_corrected": bool(h.get("label_corrected")),
            "is_from_corrections": False,
            "snippet": snip,
        })

    selected: list[dict] = []
    if candidates:
        q_tokens = _tokenize_vi(query_text) if query_text else []
        if q_tokens:
            corpus_toks = [_tokenize_vi(c["snippet"]) for c in candidates]
            sims = _compute_tfidf_cosine_batch(q_tokens, corpus_toks)
            scored: list[tuple[float, float, int, dict]] = []
            for idx, (cand, sim) in enumerate(zip(candidates, sims)):
                boost = 1.6 if cand["label_corrected"] else (
                    1.25 if cand["is_from_corrections"] or cand["ai_confidence"] in ("thap", "trung_binh") else 0.9
                )
                recency_tie = max(0.0, 0.005 * (1.0 - idx / max(1, len(candidates))))
                scored.append((sim * boost + recency_tie, sim, idx, cand))
            scored.sort(key=lambda x: (-x[0], x[2]))

            per_style_cnt: dict[str, int] = {}
            chosen_stems: set[str] = set()
            # Ưu tiên các bài có tương đồng thực sự (> 0.035), giới hạn <= 3 bài cùng 1 phong cách
            for _, sim, _, cand in scored:
                if len(selected) >= TOP_K_LABEL_EXAMPLES:
                    break
                if sim < 0.035:
                    continue
                st_lbl = cand["human_approved"]
                if per_style_cnt.get(st_lbl, 0) >= 3:
                    continue
                selected.append(cand)
                chosen_stems.add(cand["stem"])
                per_style_cnt[st_lbl] = per_style_cnt.get(st_lbl, 0) + 1

            # Nếu số bài tương đồng ít (< 4), bổ sung từ các ca sửa nhãn gần nhất (ưu tiên đa dạng phong cách)
            if len(selected) < TOP_K_LABEL_EXAMPLES:
                for cand in candidates:
                    if len(selected) >= TOP_K_LABEL_EXAMPLES:
                        break
                    if not cand["is_from_corrections"] or cand["stem"] in chosen_stems:
                        continue
                    st_lbl = cand["human_approved"]
                    if per_style_cnt.get(st_lbl, 0) >= 3:
                        continue
                    selected.append(cand)
                    chosen_stems.add(cand["stem"])
                    per_style_cnt[st_lbl] = per_style_cnt.get(st_lbl, 0) + 1
        else:
            # Tương thích ngược khi không truyền query_text: ưu tiên danh sách label_corrections
            corr_only = [c for c in candidates if c["is_from_corrections"]]
            selected = (corr_only or candidates)[:TOP_K_LABEL_EXAMPLES]

    if selected:
        lines: list[str] = []
        for c in selected:
            snip_short = c["snippet"][:260]
            if c["label_corrected"]:
                lines.append(
                    f"- Bài `{c['stem']}` (AI từng đoán `{c['ai_guessed']}` -> Người duyệt chốt chuẩn là **`{c['human_approved']}`**): "
                    f"“{snip_short}...”"
                )
            else:
                lines.append(
                    f"- Bài `{c['stem']}` (Người duyệt chốt chuẩn là **`{c['human_approved']}`**): "
                    f"“{snip_short}...”"
                )
        sections.append(
            "## KINH NGHIỆM RÚT RA TỪ CÁC BÀI TƯƠNG ĐỒNG NGƯỜI DUYỆT ĐÃ CHỐT TRƯỚC ĐÂY (hãy học theo chuẩn này):\n"
            + "\n".join(lines)
        )

    return "\n\n".join(sections)


def format_style_memory(
    work_dir: Path,
    style: str,
    query_text: str = "",
    *,
    exclude_stem: str = "",
    n_docs: int = 1,
) -> str:
    """Tạo khối kinh nghiệm biên soạn cho bước `abstract`:
    - Sổ tay quy tắc biên soạn chung + riêng cho phong cách `style` (nếu bật)
    - Top 2 bài mẫu chuẩn giống bài hiện tại nhất thuộc đúng phong cách `style`.
    """
    style = nfc(str(style or "")).strip()
    with _MEMORY_LOCK:
        mem = _load_memory_cached_unlocked(work_dir)
        dr = mem.get("distilled_rules") or {}
        if dr.get("enabled", True):
            abs_rules = list(dr.get("abstract_rules") or [])
            st_rules = list((dr.get("style_rules") or {}).get(style) or [])
        else:
            abs_rules = []
            st_rules = []
        history = list(mem.get("approved_history") or [])
        legacy_bucket = list((mem.get("style_examples") or {}).get(style) or [])

    blocks: list[str] = []
    combined_rules = _normalize_str_list([*abs_rules[:6], *st_rules[:4]], limit=10)
    if combined_rules:
        blocks.append(
            f"## QUY TẮC BIÊN SOẠN ĐÚC KẾT TỪ KINH NGHIỆM DUYỆT BÀI (phong cách `{style.upper()}`):\n"
            + "\n".join(f"- {r}" for r in combined_rules)
        )

    def _is_clean_style_sample(sample: dict) -> bool:
        ab_txt = str(sample.get("abstract_sample") or "")
        ref_txt = f"{sample.get('extract_sample') or ''}\n{sample.get('snippet') or ''}"
        if find_foreign_script_chars(ab_txt, preserve_source=ref_txt, max_items=1):
            return False
        latin_hits = find_foreign_latin_words(ab_txt, preserve_source=ref_txt, max_items=4)
        for h_msg in latin_hits:
            if "song ngữ" in h_msg or "'brain'" in h_msg.lower() or "'brains'" in h_msg.lower():
                return False
        if find_improper_abbreviations(ab_txt, preserve_source=ref_txt, max_items=1):
            return False
        return True

    excl = str(exclude_stem or "").replace(".docx", "").strip()
    candidates: list[dict] = []
    seen_stems: set[str] = set()
    for h in history:
        if h.get("human_approved") != style:
            continue
        st_name = str(h.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        if not str(h.get("extract_sample") or "").strip() or not str(h.get("abstract_sample") or "").strip():
            continue
        if not _is_clean_style_sample(h):
            continue
        seen_stems.add(st_name)
        candidates.append(h)

    for ex in legacy_bucket:
        st_name = str(ex.get("stem") or "").strip()
        if not st_name or st_name == excl or st_name in seen_stems:
            continue
        if not str(ex.get("extract_sample") or "").strip() or not str(ex.get("abstract_sample") or "").strip():
            continue
        if not _is_clean_style_sample(ex):
            continue
        seen_stems.add(st_name)
        candidates.append(ex)

    chosen: list[dict] = []
    if candidates:
        q_tokens = _tokenize_vi(query_text) if query_text else []
        if q_tokens and len(candidates) > TOP_K_STYLE_EXAMPLES:
            corpus_toks = [
                _tokenize_vi(f"{c.get('extract_sample', '')} {c.get('snippet', '')}")
                for c in candidates
            ]
            sims = _compute_tfidf_cosine_batch(q_tokens, corpus_toks)
            want_multi = n_docs > 1
            scored: list[tuple[float, int, dict]] = []
            for idx, (cand, sim) in enumerate(zip(candidates, sims)):
                cand_multi = int(cand.get("n_docs") or 1) > 1
                bonus = (0.12 if cand_multi == want_multi else 0.0) + (
                    0.08 if cand.get("abstract_edited") or cand.get("edits_note") else 0.0
                )
                scored.append((sim + bonus, idx, cand))
            scored.sort(key=lambda x: (-x[0], x[1]))
            chosen = [c for _, _, c in scored[:TOP_K_STYLE_EXAMPLES]]
        else:
            chosen = candidates[:TOP_K_STYLE_EXAMPLES]

    if chosen:
        blocks.append(
            f"## BÀI MẪU CHUẨN ĐÃ ĐƯỢC NGƯỜI DUYỆT PHÊ DUYỆT CHO PHONG CÁCH `{style.upper()}`\n"
            "Hãy học theo cách hành văn, cách ngắt đoạn, độ súc tích và tỷ lệ độ dài của (các) bài mẫu đã đạt chuẩn dưới đây:"
        )
        for i, ex in enumerate(chosen, start=1):
            note_line = f"\n- Lưu ý khi người duyệt chỉnh sửa: {ex['edits_note']}" if ex.get("edits_note") else ""
            compress_v = float(ex.get("compress") or 0.3)
            ratio_v = float(ex.get("ratio_bt") or 0.6)
            blocks.append(
                f"### Mẫu chuẩn #{i} (Bài `{ex['stem']}`, Compress={compress_v:.0%}, B/T={ratio_v:.0%}){note_line}\n"
                f"**Trích chọn mẫu (trích đoạn):**\n\"\"\"\n{ex['extract_sample']}\n\"\"\"\n"
                f"**Bản biên soạn chuẩn đã duyệt:**\n\"\"\"\n{ex['abstract_sample']}\n\"\"\""
            )

    return "\n\n".join(blocks)


# ------------------------------------------------------------------ Tự học cảnh báo File nghi hủy (Phương án 2)

def record_suspicious_feedback(
    work_dir: Path,
    units_data: dict | None,
    st: dict,
    decision: str,
    *,
    user_reason: str = "",
    triggered_rules: list[str] | None = None,
) -> dict:
    """Lưu hoặc cập nhật phản hồi của người duyệt cho file nghi hủy / hủy thủ công.

    - `decision == "invalid"` hoặc `"valid"`: lưu/cập nhật bản ghi vào `suspicious_history` và tính lại thống kê luật.
    - `decision == ""` (hoàn tác / bỏ đánh dấu hủy): xóa bản ghi của `stem` khỏi `suspicious_history` để tránh làm bẩn bộ nhớ.
    """
    dec = nfc(str(decision or "")).strip().lower()
    stem = str(st.get("stem") or (units_data or {}).get("file") or "").replace(".docx", "").strip()
    if not stem:
        return load_memory(work_dir)

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        hist = [h for h in mem.get("suspicious_history") or [] if h.get("stem") != stem]

        if dec in ("invalid", "valid") and units_data:
            raw_rules = (
                list(triggered_rules)
                if triggered_rules is not None
                else list(st.get("suspicious_rule_ids") or [])
            )
            clean_rules = [
                str(r).strip() for r in raw_rules
                if str(r).strip() and str(r).strip() != "learned_similar_invalid"
            ]
            source = "auto_flagged" if clean_rules else ("learned" if st.get("is_suspicious") else "manual")
            clean_reason = nfc(str(user_reason or st.get("suspicious_note") or "")).strip()[:240]
            hist.insert(0, {
                "stem": stem,
                "decision": dec,
                "source": source,
                "user_reason": clean_reason,
                "triggered_rules": sorted(set(clean_rules)),
                "features": extract_document_features(units_data),
                "snippet": _full_text_from_units(units_data, max_chars=900),
                "decided_at": datetime.now().isoformat(timespec="seconds"),
            })
            hist = hist[:MAX_SUSPICIOUS_HISTORY]

        mem["suspicious_history"] = hist
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(hist)
        return _save_memory_unlocked(work_dir, mem)


def _tokenize_vi_weights(text: str | None) -> tuple[int, dict[str, float]]:
    """Tách từ & tính trọng số `1 + log(tf)` có đệm RAM (giữ chính xác kết quả như `_tokenize_vi`)."""
    key = str(text or "")
    if not key:
        return 0, {}
    cached = _TOKEN_TF_CACHE.get(key)
    if cached is not None:
        return cached
    toks = _tokenize_vi(key)
    if not toks:
        res = (0, {})
    else:
        tf = Counter(toks)
        res = (len(toks), {term: 1.0 + math.log(cnt) for term, cnt in tf.items()})
    with _MEMORY_LOCK:
        if len(_TOKEN_TF_CACHE) >= _TOKEN_TF_CACHE_MAX:
            _TOKEN_TF_CACHE.clear()
        _TOKEN_TF_CACHE[key] = res
    return res


def _build_suspicious_corpus_index(mem: dict) -> _SuspiciousCorpusIndex:
    """Lập chỉ mục sẵn (pre-tokenized TF, DF, IDF, norm^2) cho tập đối chiếu nghi hủy của một snapshot bộ nhớ."""
    cal_disabled = bool(mem.get("suspicious_calibration_disabled", False))
    rule_stats = mem.get("suspicious_rule_stats") or {}
    suppressed_rules = (
        frozenset()
        if cal_disabled
        else frozenset(
            rid for rid, info in rule_stats.items()
            if isinstance(info, dict) and info.get("suppressed") and rid not in HARD_SUSPICIOUS_RULES
        )
    )
    susp_hist = mem.get("suspicious_history") or []
    app_hist = mem.get("approved_history") or []

    raw_invalid: list[tuple[str, dict, dict[str, float]]] = []
    for h in susp_hist:
        if isinstance(h, dict) and h.get("decision") == "invalid" and h.get("snippet"):
            sn = str(h.get("stem") or "")
            _, tf_w = _tokenize_vi_weights(h.get("snippet"))
            raw_invalid.append((sn, h, tf_w))

    if not raw_invalid:
        return _SuspiciousCorpusIndex(
            suppressed_rules=suppressed_rules,
            invalid_entries=(),
            valid_entries=(),
            all_entries=(),
            base_df={},
            base_idf_full={},
            indices_by_stem={},
            n_total=0,
        )

    raw_valid: list[tuple[str, dict, dict[str, float]]] = []
    seen_valid: set[str] = set()
    for h in susp_hist:
        if not isinstance(h, dict) or h.get("decision") != "valid":
            continue
        sn = str(h.get("stem") or "")
        if not sn or sn in seen_valid or not h.get("snippet"):
            continue
        seen_valid.add(sn)
        _, tf_w = _tokenize_vi_weights(h.get("snippet"))
        raw_valid.append((sn, h, tf_w))
    for h in app_hist[:300]:
        if not isinstance(h, dict):
            continue
        sn = str(h.get("stem") or "")
        if not sn or sn in seen_valid or not h.get("snippet"):
            continue
        seen_valid.add(sn)
        _, tf_w = _tokenize_vi_weights(h.get("snippet"))
        raw_valid.append((sn, h, tf_w))

    all_raw = raw_invalid + raw_valid
    n_total = len(all_raw)
    base_df: Counter[str] = Counter()
    for _, _, tf_w in all_raw:
        for term in tf_w:
            base_df[term] += 1

    # Với truy vấn không trùng stem trong corpus: n_docs = n_total + 1 => log_num = n_docs + 1 = n_total + 2
    full_log_num = float(n_total + 2)
    base_idf_full = {term: math.log(full_log_num / (cnt + 1.0)) + 1.0 for term, cnt in base_df.items()}

    def _pack(entries_raw: list[tuple[str, dict, dict[str, float]]]) -> tuple[_IndexedSuspDoc, ...]:
        packed: list[_IndexedSuspDoc] = []
        for sn, item, tf_w in entries_raw:
            d_sq = 0.0
            for term, tw in tf_w.items():
                w = tw * base_idf_full[term]
                d_sq += w * w
            packed.append(_IndexedSuspDoc(stem=sn, item=item, tf_w=tf_w, base_d_sq_full=d_sq))
        return tuple(packed)

    invalid_entries = _pack(raw_invalid)
    valid_entries = _pack(raw_valid)
    all_entries = invalid_entries + valid_entries
    idx_map: dict[str, list[int]] = {}
    for pos, entry in enumerate(all_entries):
        idx_map.setdefault(entry.stem, []).append(pos)
    indices_by_stem = {k: tuple(v) for k, v in idx_map.items()}

    return _SuspiciousCorpusIndex(
        suppressed_rules=suppressed_rules,
        invalid_entries=invalid_entries,
        valid_entries=valid_entries,
        all_entries=all_entries,
        base_df=dict(base_df),
        base_idf_full=base_idf_full,
        indices_by_stem=indices_by_stem,
        n_total=n_total,
    )


def _get_suspicious_corpus_index_unlocked(work_dir: Path) -> _SuspiciousCorpusIndex:
    mem_sig, mem = _load_memory_snapshot_unlocked(work_dir)
    cache_key = mem_sig[0]
    cached = _SUSP_CORPUS_INDEX_CACHE.get(cache_key)
    if cached is not None and cached[0] == mem_sig:
        return cached[1]
    idx_obj = _build_suspicious_corpus_index(mem)
    _SUSP_CORPUS_INDEX_CACHE[cache_key] = (mem_sig, idx_obj)
    return idx_obj


def _copy_learned_suspicious_result(res: dict) -> dict:
    bm = res.get("best_invalid_match")
    return {
        "suppressed_rules": set(res.get("suppressed_rules") or ()),
        "learned_reasons": list(res.get("learned_reasons") or ()),
        "best_invalid_match": dict(bm) if isinstance(bm, dict) else None,
    }


def evaluate_learned_suspicious(
    work_dir: Path,
    units_data: dict,
    *,
    exclude_stem: str = "",
    _units_digest: bytes | None = None,
) -> dict:
    """Đánh giá tầng tự học nghi hủy (chạy 100% offline, 0 API):
    1. `suppressed_rules`: tập các luật mềm đã bị người dùng đánh dấu báo nhầm >= 75% (trên >= 6 mẫu).
    2. `learned_reasons`: danh sách cảnh báo `[Học từ bài đã hủy]` khi bài mới giống rõ rệt các bài đã hủy
       và vượt trội so với bài hợp lệ/đã duyệt (`margin >= +0.08`).

    Dùng chỉ mục TF-IDF dựng sẵn theo snapshot của `learned_memory.json` và đối chiếu nhóm bài đã hủy trước
    để cho kết quả toán học giống hệt bản toàn bộ nhưng chạy trong <1ms thay vì duyệt lại toàn bộ corpus.
    """
    excl = str(exclude_stem or (units_data.get("file") if isinstance(units_data, dict) else "") or "")
    excl = excl.replace(".docx", "").strip()

    with _MEMORY_LOCK:
        idx = _get_suspicious_corpus_index_unlocked(work_dir)

    if not idx.invalid_entries:
        return {"suppressed_rules": set(idx.suppressed_rules), "learned_reasons": [], "best_invalid_match": None}

    excl_indices = idx.indices_by_stem.get(excl, ())
    n_inv_all = len(idx.invalid_entries)
    if excl_indices:
        excl_set = set(excl_indices)
        active_inv_count = n_inv_all - sum(1 for pos in excl_set if pos < n_inv_all)
        if active_inv_count <= 0:
            return {"suppressed_rules": set(idx.suppressed_rules), "learned_reasons": [], "best_invalid_match": None}
    else:
        excl_set = set()

    digest = _units_digest if _units_digest is not None else _units_content_digest(units_data)
    res_key = (excl, digest)
    with _MEMORY_LOCK:
        cached_res = idx.result_cache.get(res_key)
    if cached_res is not None:
        return _copy_learned_suspicious_result(cached_res)

    def _store_and_return(result: dict) -> dict:
        with _MEMORY_LOCK:
            if len(idx.result_cache) >= _LEARNED_SUSP_RESULT_CACHE_MAX:
                idx.result_cache.clear()
            idx.result_cache[res_key] = result
        return _copy_learned_suspicious_result(result)

    query_text = _full_text_from_units(units_data, max_chars=1200)
    q_tok_len, q_tf_w = _tokenize_vi_weights(query_text)
    if q_tok_len < 6:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    base_df = idx.base_df
    excl_df: dict[str, int] = {}
    if excl_set:
        for pos in excl_set:
            for term in idx.all_entries[pos].tf_w:
                excl_df[term] = excl_df.get(term, 0) + 1

    n_docs = (idx.n_total - len(excl_set)) + 1
    log_num = float(n_docs + 1)

    q_idf: dict[str, float] = {}
    q_wi: dict[str, float] = {}
    q_sq = 0.0
    for term, q_tw in q_tf_w.items():
        df_t = base_df.get(term, 0) - (excl_df.get(term, 0) if excl_df else 0) + 1
        idf_t = math.log(log_num / (df_t + 1.0)) + 1.0
        qv = q_tw * idf_t
        q_idf[term] = idf_t
        q_wi[term] = qv * idf_t
        q_sq += qv * qv

    q_norm = math.sqrt(q_sq)
    if q_norm <= 0.0:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    base_idf_full = idx.base_idf_full
    use_fast_norm = not excl_set

    def _doc_cosine(entry: _IndexedSuspDoc) -> float:
        e_tf = entry.tf_w
        if not e_tf:
            return 0.0
        dot = 0.0
        if use_fast_norm:
            d_sq_delta = 0.0
            if len(e_tf) < len(q_wi):
                for term, tw in e_tf.items():
                    qval = q_wi.get(term)
                    if qval is not None:
                        dot += qval * tw
                        qi = q_idf[term]
                        bi = base_idf_full[term]
                        d_sq_delta += (tw * tw) * (qi * qi - bi * bi)
            else:
                for term, qval in q_wi.items():
                    tw = e_tf.get(term)
                    if tw is not None:
                        dot += qval * tw
                        qi = q_idf[term]
                        bi = base_idf_full[term]
                        d_sq_delta += (tw * tw) * (qi * qi - bi * bi)
            if dot <= 0.0:
                return 0.0
            d_sq = entry.base_d_sq_full + d_sq_delta
            if d_sq <= 1e-12:
                d_sq = 0.0
                for term, tw in e_tf.items():
                    idf_t = q_idf.get(term, base_idf_full[term])
                    w = tw * idf_t
                    d_sq += w * w
        else:
            if len(e_tf) < len(q_wi):
                for term, tw in e_tf.items():
                    qval = q_wi.get(term)
                    if qval is not None:
                        dot += qval * tw
            else:
                for term, qval in q_wi.items():
                    tw = e_tf.get(term)
                    if tw is not None:
                        dot += qval * tw
            if dot <= 0.0:
                return 0.0
            d_sq = 0.0
            for term, tw in e_tf.items():
                idf_t = q_idf.get(term)
                if idf_t is None:
                    df_t = base_df.get(term, 0) - excl_df.get(term, 0)
                    idf_t = math.log(log_num / (df_t + 1.0)) + 1.0
                w = tw * idf_t
                d_sq += w * w
        d_norm = math.sqrt(d_sq)
        return (dot / (q_norm * d_norm)) if d_norm > 0.0 else 0.0

    # Bước 1: Chỉ tính cosine trên nhóm bài đã hủy trước (thường rất nhỏ); đa số bài hợp lệ thoát ngay tại đây
    inv_text_hits: list[tuple[float, dict]] = []
    for pos, entry in enumerate(idx.invalid_entries):
        if excl_set and pos in excl_set:
            continue
        t_sim = _doc_cosine(entry)
        if t_sim >= LEARNED_SUSP_MIN_TEXT_SIM:
            inv_text_hits.append((t_sim, entry.item))

    if not inv_text_hits:
        return _store_and_return(
            {"suppressed_rules": idx.suppressed_rules, "learned_reasons": [], "best_invalid_match": None}
        )

    # Bước 2: Chỉ khi có ít nhất 1 bài hủy tương đồng mới trích đặc trưng cấu trúc và đối chiếu nhóm bài hợp lệ
    query_features = extract_document_features(units_data)
    inv_matches: list[tuple[float, float, dict]] = []
    for t_sim, item in inv_text_hits:
        s_sim = _structural_similarity(query_features, item.get("features"))
        combined = 0.75 * t_sim + 0.25 * s_sim
        inv_matches.append((combined, t_sim, item))

    best_valid_sim = 0.0
    for v_idx, entry in enumerate(idx.valid_entries):
        if excl_set and (n_inv_all + v_idx) in excl_set:
            continue
        t_sim = _doc_cosine(entry)
        if t_sim <= 0.0:
            continue
        s_sim = _structural_similarity(query_features, entry.item.get("features"))
        cand_sim = 0.75 * t_sim + 0.25 * s_sim
        if cand_sim > best_valid_sim:
            best_valid_sim = cand_sim

    inv_matches.sort(key=lambda x: (-x[0], -x[1]))
    top_comb, top_tsim, top_item = inv_matches[0]
    triggered = False
    match_score = top_comb
    if top_comb >= LEARNED_SUSP_SINGLE_THRESHOLD and top_comb >= best_valid_sim + LEARNED_SUSP_VALID_MARGIN:
        triggered = True
    elif len(inv_matches) >= 2:
        sec_comb = inv_matches[1][0]
        avg_top2 = (top_comb + sec_comb) / 2.0
        if (
            sec_comb >= LEARNED_SUSP_CLUSTER_SECOND_MIN
            and avg_top2 >= LEARNED_SUSP_CLUSTER_AVG_THRESHOLD
            and avg_top2 >= best_valid_sim + LEARNED_SUSP_VALID_MARGIN
        ):
            triggered = True
            match_score = avg_top2

    learned_reasons: list[str] = []
    best_match_info: dict | None = None
    if triggered:
        ref_stem = str(top_item.get("stem") or "")
        ref_reason = str(top_item.get("user_reason") or "").strip()
        reason_suffix = f", lý do trước đó: {ref_reason}" if ref_reason else ""
        pct = int(round(match_score * 100))
        msg = (
            f"[Học từ bài đã hủy] Nội dung & cấu trúc rất giống bài đã hủy `{ref_stem}` "
            f"(độ tương đồng {pct}%{reason_suffix})."
        )
        learned_reasons.append(msg)
        best_match_info = {
            "ref_stem": ref_stem,
            "score": round(match_score, 3),
            "text_sim": round(top_tsim, 3),
            "best_valid_sim": round(best_valid_sim, 3),
            "user_reason": ref_reason,
        }

    return _store_and_return({
        "suppressed_rules": idx.suppressed_rules,
        "learned_reasons": learned_reasons,
        "best_invalid_match": best_match_info,
    })


def delete_suspicious_history_item(work_dir: Path, stem: str) -> dict:
    """Xóa một mẫu học nghi hủy khỏi `suspicious_history` và tính lại thống kê hiệu chỉnh."""
    clean_stem = str(stem or "").replace(".docx", "").strip()
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        before = len(mem["suspicious_history"])
        mem["suspicious_history"] = [
            h for h in mem["suspicious_history"] if str(h.get("stem") or "") != clean_stem
        ]
        removed = before - len(mem["suspicious_history"])
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "removed": removed, "summary": get_memory_summary(work_dir)}


def set_suspicious_calibration_enabled(work_dir: Path, enabled: bool) -> dict:
    """Bật/tắt chế độ tự động hạ luật mềm báo nhầm nhiều."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        mem["suspicious_calibration_disabled"] = not bool(enabled)
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "calibration_enabled": bool(enabled), "summary": get_memory_summary(work_dir)}


def reset_suspicious_calibration(work_dir: Path) -> dict:
    """Đặt lại thống kê `triggered_rules` để bật lại toàn bộ luật mềm (vẫn giữ các mẫu hủy thủ công)."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        for item in mem.get("suspicious_history") or []:
            if isinstance(item, dict) and item.get("decision") == "valid":
                item["triggered_rules"] = []
        mem["suspicious_calibration_disabled"] = False
        mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
        _save_memory_unlocked(work_dir, mem)
    return {"ok": True, "summary": get_memory_summary(work_dir)}


# ------------------------------------------------------------------ Sổ tay quy tắc đúc kết (Phương án 3)

def update_distilled_rules(
    work_dir: Path,
    *,
    enabled: bool | None = None,
    label_rules: list[str] | None = None,
    abstract_rules: list[str] | None = None,
    style_rules: dict[str, list[str]] | None = None,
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
        if abstract_rules is not None:
            dr["abstract_rules"] = _normalize_str_list(abstract_rules, limit=12)
        if style_rules is not None and isinstance(style_rules, dict):
            cur_sr = dr.setdefault("style_rules", {s: [] for s in STYLES})
            for s in STYLES:
                if s in style_rules:
                    cur_sr[s] = _normalize_str_list(style_rules[s], limit=5)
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


# ------------------------------------------------------------------ Nạp ngược từ work/ & Tóm tắt UI

def backfill_memory_from_workspace(work_dir: Path) -> dict:
    """Quét các thư mục `work/<stem>/` hiện có để nạp bài đã duyệt & quyết định nghi hủy vào kho tìm kiếm."""
    from .checks.suspicious import evaluate_suspicious_rules

    work_path = Path(work_dir)
    if not work_path.exists():
        return {"imported_approved": 0, "imported_suspicious": 0, "summary": get_memory_summary(work_dir)}

    imported_app = 0
    imported_susp = 0
    now_str = datetime.now().isoformat(timespec="seconds")

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        existing_app_stems = {str(h.get("stem") or "") for h in mem["approved_history"]}
        existing_corr_stems = {str(c.get("stem") or "") for c in mem["label_corrections"]}
        existing_susp_stems = {str(h.get("stem") or "") for h in mem["suspicious_history"]}

        for sub in sorted(work_path.iterdir()):
            if not sub.is_dir():
                continue
            st_path = sub / "state.json"
            u_path = sub / "units.json"
            if not st_path.exists() or not u_path.exists():
                continue
            st = read_json(st_path)
            units = read_json(u_path)
            if not isinstance(st, dict) or not isinstance(units, dict):
                continue
            stem = str(st.get("stem") or sub.name).replace(".docx", "").strip()
            if not stem:
                continue

            status = str(st.get("status") or "")
            if status in ("da_duyet", "da_xuat") and stem not in existing_app_stems:
                lb = st.get("label") or {}
                final_style = nfc(str(lb.get("value") or "")).strip()
                final_ext = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
                final_abs = nfc(str((st.get("abstract") or {}).get("text") or "")).strip()
                if final_style in STYLES and final_ext and final_abs:
                    ai_label = nfc(str(lb.get("model_label") or lb.get("ai_value") or final_style)).strip()
                    ai_conf = str(lb.get("ai_confidence") or lb.get("confidence") or "").strip()
                    label_corrected = bool(ai_label and ai_label != final_style)
                    total_w = int((units.get("budget") or {}).get("total_words") or 0)
                    n_ext = count_words(final_ext)
                    n_abs = count_words(final_abs)
                    compress = round(n_ext / total_w, 3) if total_w else 0.3
                    ratio_bt = round(n_abs / n_ext, 3) if n_ext else 0.6
                    snippet = _build_representative_snippet(units, max_chars=550)
                    full_snip = _full_text_from_units(units, max_chars=900)

                    mem["approved_history"].append({
                        "stem": stem,
                        "n_docs": len(units.get("docs") or []),
                        "ai_guessed": ai_label or final_style,
                        "ai_confidence": ai_conf,
                        "human_approved": final_style,
                        "label_corrected": label_corrected,
                        "snippet": full_snip,
                        "features": extract_document_features(units),
                        "compress": compress,
                        "ratio_bt": ratio_bt,
                        "extract_sample": final_ext[:700],
                        "abstract_sample": final_abs[:900],
                        "abstract_edited": False,
                        "edits_note": "",
                        "learned_at": st.get("updated_at") or now_str,
                    })
                    existing_app_stems.add(stem)
                    imported_app += 1

                    if (label_corrected or ai_conf in ("thap", "trung_binh")) and stem not in existing_corr_stems:
                        mem["label_corrections"].append({
                            "stem": stem,
                            "ai_guessed": ai_label or "(không rõ)",
                            "ai_confidence": ai_conf,
                            "human_approved": final_style,
                            "label_corrected": label_corrected,
                            "snippet": snippet,
                            "learned_at": st.get("updated_at") or now_str,
                        })
                        existing_corr_stems.add(stem)

                    bucket = mem["style_examples"].setdefault(final_style, [])
                    if len(bucket) < MAX_STYLE_EXAMPLES_PER_STYLE and not any(x.get("stem") == stem for x in bucket):
                        bucket.append({
                            "stem": stem,
                            "style": final_style,
                            "n_docs": len(units.get("docs") or []),
                            "compress": compress,
                            "ratio_bt": ratio_bt,
                            "extract_sample": final_ext[:700],
                            "abstract_sample": final_abs[:900],
                            "edits_note": "",
                            "learned_at": st.get("updated_at") or now_str,
                        })

            susp_dec = str(st.get("suspicious_decision") or "").strip().lower()
            if susp_dec in ("invalid", "valid") and stem not in existing_susp_stems:
                rule_hits = [h["rule_id"] for h in evaluate_suspicious_rules(units)]
                source = "auto_flagged" if rule_hits else "manual"
                mem["suspicious_history"].append({
                    "stem": stem,
                    "decision": susp_dec,
                    "source": source,
                    "user_reason": nfc(str(st.get("suspicious_note") or "")).strip()[:240],
                    "triggered_rules": sorted(set(rule_hits)),
                    "features": extract_document_features(units),
                    "snippet": _full_text_from_units(units, max_chars=900),
                    "decided_at": st.get("suspicious_decided_at") or st.get("updated_at") or now_str,
                })
                existing_susp_stems.add(stem)
                imported_susp += 1

        if imported_app or imported_susp:
            mem["approved_history"] = _prune_approved_history(mem["approved_history"], MAX_APPROVED_HISTORY)
            mem["label_corrections"] = mem["label_corrections"][:MAX_LABEL_CORRECTIONS]
            mem["suspicious_history"] = mem["suspicious_history"][:MAX_SUSPICIOUS_HISTORY]
            mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
            mem["total_approved_learned"] = max(
                int(mem.get("total_approved_learned") or 0),
                len(mem["approved_history"]),
            )
            _save_memory_unlocked(work_dir, mem)

    return {
        "ok": True,
        "imported_approved": imported_app,
        "imported_suspicious": imported_susp,
        "summary": get_memory_summary(work_dir),
    }


def get_memory_summary(work_dir: Path) -> dict:
    """Trả về thông tin tổng quan đầy đủ cho giao diện hộp thoại '🧠 Bộ nhớ học'."""
    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))

    hist = mem.get("approved_history") or []
    by_style = {s: 0 for s in STYLES}
    for h in hist:
        st_name = h.get("human_approved")
        if st_name in by_style:
            by_style[st_name] += 1

    susp_hist = mem.get("suspicious_history") or []
    inv_cnt = sum(1 for x in susp_hist if x.get("decision") == "invalid")
    val_cnt = sum(1 for x in susp_hist if x.get("decision") == "valid")
    dr = mem.get("distilled_rules") or _default_distilled_rules()
    total_rules = (
        len(dr.get("label_rules") or [])
        + len(dr.get("abstract_rules") or [])
        + sum(len(v or []) for v in (dr.get("style_rules") or {}).values())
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
        return {
            "total_approved_learned": int(mem.get("total_approved_learned") or 0),
            "history_count": len(mem.get("approved_history") or []),
            "corrections_count": len(mem.get("label_corrections") or []),
            "suspicious_invalid_count": sum(1 for x in susp_hist if x.get("decision") == "invalid"),
            "suspicious_valid_count": sum(1 for x in susp_hist if x.get("decision") == "valid"),
            "distilled_rules_count": total_rules,
            "distilled_rules_enabled": bool(dr.get("enabled", True)),
        }
