"""Kiểm tra và phát hiện văn bản bất thường có dấu hiệu lỗi hoặc bị hủy (kèm tầng tự học cục bộ)."""
from __future__ import annotations

from collections import Counter
import hashlib
from pathlib import Path
import re
import threading

from ..textutil import count_words, nfc, norm

_SUSP_RULES_LOCK = threading.RLock()
_SUSP_RULES_CACHE: dict[bytes, tuple[dict, ...]] = {}
_SUSP_RULES_CACHE_MAX = 1024


def _units_content_digest(data: dict) -> bytes:
    """Băm nhanh nội dung `docs`/`units` để tái sử dụng kết quả luật cơ học khi nội dung không đổi."""
    parts: list[str] = []
    for d in data.get("docs") or ():
        parts.append("\x1e")
        for u in d.get("units") or ():
            parts.append(f"{u.get('words', 0)}\x1f{u.get('text', '')}")
    return hashlib.blake2b("\x1d".join(parts).encode("utf-8"), digest_size=16).digest()

SUSPICIOUS_DECISION_PENDING = ""
SUSPICIOUS_DECISION_VALID = "valid"
SUSPICIOUS_DECISION_INVALID = "invalid"
VALID_SUSPICIOUS_DECISIONS = {
    SUSPICIOUS_DECISION_PENDING,
    SUSPICIOUS_DECISION_VALID,
    SUSPICIOUS_DECISION_INVALID,
}


def normalize_suspicious_decision(decision: str | None) -> str:
    """Chuẩn hóa quyết định của người dùng đối với file nghi hủy ('', 'valid', 'invalid')."""
    val = nfc(str(decision or "")).strip().lower()
    if val in (SUSPICIOUS_DECISION_VALID, SUSPICIOUS_DECISION_INVALID):
        return val
    return SUSPICIOUS_DECISION_PENDING


# Từ khóa nhận diện nội dung chuyển tiền / biên lai giao dịch ngân hàng
BANK_KEYWORDS = {
    "chuyển khoản", "chuyển tiền", "số tài khoản", "stk", "ngân hàng", "mã giao dịch",
    "giao dịch thành công", "thụ hưởng", "người thụ hưởng", "tài khoản nguồn", "tài khoản nhận",
    "biên lai", "lệnh chuyển", "biến động số dư", "vietcombank", "techcombank", "vietinbank",
    "bidv", "mbbank", "acb", "tpbank", "vpbank", "agribank", "sacombank", "vnpay", "momo",
    "nội dung chuyển", "nội dung giao dịch", "số dư khả dụng", "ngày hạch toán"
}

VI_STOPWORDS = {
    "và", "của", "các", "có", "cho", "là", "trong", "để", "với", "những", "người", "được",
    "khi", "đã", "sẽ", "ở", "này", "đó", "ra", "vào", "về", "thì", "mà", "như", "theo",
    "tại", "một", "lại", "từ", "phải", "lên", "bị", "hay", "cũng", "đến", "trên", "rất",
    "nhiều", "nhưng", "bởi", "vì", "do", "tự", "nào", "cả", "nữa", "qua", "sau", "trước"
}


def _evaluate_suspicious_rules_uncached(data: dict) -> list[dict]:
    """Đánh giá chi tiết từng luật kiểm tra file nghi hủy, trả về danh sách `{rule_id, message, severity}`."""
    hits: list[dict] = []
    docs = data.get("docs") or []
    if not docs:
        return [{
            "rule_id": "empty_doc",
            "message": "File không có nội dung văn bản nào.",
            "severity": "hard",
        }]

    all_units = [u for d in docs for u in d.get("units") or []]
    all_text = nfc(" ".join(u.get("text", "") for u in all_units)).strip()
    total_w = sum(u.get("words", 0) for u in all_units) or count_words(all_text)
    text_lower = all_text.lower()

    # 1. File quá ngắn / không có nội dung chính (luật cứng)
    if total_w < 35:
        hits.append({
            "rule_id": "too_short",
            "message": f"File quá ngắn (chỉ có {total_w} từ < 35 từ), không đủ nội dung chính để tóm tắt và biên soạn.",
            "severity": "hard",
        })

    # 2. File chỉ có nội dung chuyển tiền / biên lai ngân hàng thực sự
    if total_w <= 350:
        has_transfer_term = any(t in text_lower for t in [
            "chuyển khoản", "chuyển tiền", "lệnh chuyển", "ủy nhiệm chi",
            "biên lai chuyển", "biến động số dư", "chuyển thành công"
        ])
        has_account_pattern = bool(re.search(r"(?:stk|số tài khoản|tài khoản nguồn|tài khoản nhận|tài khoản thụ hưởng|tk nhận)\s*[:.]?\s*[\d\w]{6,}", text_lower))
        has_money_pattern = bool(re.search(r"(?:số tiền|biến động|số dư|giao dịch)\s*[:.]?\s*[-+]?\d+[\d.,]*\s*(?:vnd|vnđ|đ|đồng)", text_lower))
        has_ref_code = bool(re.search(r"(?:mã giao dịch|mã gd|số tham chiếu|ft\d{8,}|\bref\b)\s*[:.]?\s*[\w\d]+", text_lower))
        ev_cnt = sum([has_transfer_term, has_account_pattern, has_money_pattern, has_ref_code])
        if (ev_cnt >= 2 and total_w <= 200) or ev_cnt >= 3:
            hits.append({
                "rule_id": "bank_receipt",
                "message": "File chỉ là tin nhắn/biên lai chuyển tiền ngân hàng (chứa STK, số tiền, mã giao dịch thô).",
                "severity": "soft",
            })

    # 3. Danh sách link / URL dump
    urls = re.findall(r"https?://[^\s]+", all_text)
    if len(urls) >= 5 or (urls and sum(len(u) for u in urls) / max(1, len(all_text)) > 0.15):
        hits.append({
            "rule_id": "url_dump",
            "message": f"File chỉ là danh sách đường link/URL liên kết ({len(urls)} link), không có bài viết chính.",
            "severity": "soft",
        })

    # 4. Danh bạ địa chỉ / quán xá liệt kê bằng dấu chấm phẩy dày đặc
    semis = all_text.count(";")
    if semis >= 25 or (semis >= 15 and semis / max(1, total_w / 20) > 1.2):
        hits.append({
            "rule_id": "address_semicolons",
            "message": f"File chỉ là danh bạ/danh sách địa chỉ quán xá liệt kê thô ({semis} dấu chấm phẩy).",
            "severity": "soft",
        })

    # 5. Từ điển tra cứu bộ thủ / ghép từ vựng lặp cấu trúc
    radicals = len(re.findall(r"\bbộ\s+[A-ZĐÀ-Ỹa-zđà-ỹ]+(?:\s*\([^)]*\))?\s*[:–-]", all_text))
    vocab_rhyme = len(re.findall(r"\b(?:có nghĩa là|tạm dịch|nghĩa gốc là|dùng để chỉ|tên gọi|chữ|là con|là cái|là người|thì là|gọi là|dịch là|nghĩa là)\b", text_lower))
    if radicals >= 10:
        hits.append({
            "rule_id": "han_radicals",
            "message": f"File là danh mục từ điển/bộ thủ chữ Hán tra cứu ({radicals} mục bộ thủ), không có bài viết chính.",
            "severity": "soft",
        })
    elif vocab_rhyme >= 25 and total_w >= 100:
        hits.append({
            "rule_id": "vocab_list",
            "message": f"File là danh sách từ vựng/bài ghép từ tra cứu cơ học ({vocab_rhyme} cụm giải nghĩa từ), không có bài viết chính.",
            "severity": "soft",
        })

    # 6. Bảng số liệu / lịch trình thô số thứ tự 63 tỉnh thành
    provs = len(re.findall(r"\b\d{1,2}\s+(?:An Giang|Bà Rịa|Bạc Liêu|Bắc Giang|Bắc Kạn|Bắc Ninh|Bến Tre|Bình Dương|Bình Định|Bình Phước|Bình Thuận|Cà Mau|Cần Thơ|Cao Bằng|Đà Nẵng|Đắk Lắk|Đắk Nông|Điện Biên|Đồng Nai|Đồng Tháp|Gia Lai|Hà Giang|Hà Nam|Hà Nội|Hà Tĩnh|Hải Dương|Hải Phòng|Hậu Giang|Hòa Bình|Hưng Yên|Khánh Hòa|Kiên Giang|Kon Tum|Lai Châu|Lâm Đồng|Lạng Sơn|Lào Cai|Long An|Nam Định|Nghệ An|Ninh Bình|Ninh Thuận|Phú Thọ|Phú Yên|Quảng Bình|Quảng Nam|Quảng Ngãi|Quảng Ninh|Quảng Trị|Sóc Trăng|Sơn La|Tây Ninh|Thái Bình|Thái Nguyên|Thanh Hóa|Thừa Thiên Huế|Tiền Giang|TP\.?HCM|Trà Vinh|Tuyên Quang|Vĩnh Long|Vĩnh Phúc|Yên Bái)\b", all_text, re.IGNORECASE))
    if provs >= 15:
        hits.append({
            "rule_id": "province_table",
            "message": f"File là bảng dữ liệu/lịch trình thô liệt kê theo số thứ tự tỉnh thành ({provs} tỉnh thành), không có bài viết chính.",
            "severity": "soft",
        })

    # 7. File lặp từ bất thường
    tokens = re.findall(r"\b\w+\b", text_lower)
    if len(tokens) >= 30:
        content_tokens = [t for t in tokens if len(t) >= 2 and t not in VI_STOPWORDS and not t.isdigit()]
        if content_tokens:
            counts = Counter(content_tokens)
            top_word, top_cnt = counts.most_common(1)[0]
            pct_content = top_cnt / len(content_tokens)
            pct_total = top_cnt / len(tokens)
            if (pct_content > 0.18 and top_cnt >= 8) or (pct_total > 0.14 and top_cnt >= 10):
                hits.append({
                    "rule_id": "word_repetition",
                    "message": f"File lặp từ bất thường: từ “{top_word}” lặp lại {top_cnt} lần (chiếm {pct_total:.1%} văn bản).",
                    "severity": "soft",
                })

        if len(tokens) >= 60:
            vocab_div = len(set(tokens)) / len(tokens)
            if vocab_div < 0.20:
                hits.append({
                    "rule_id": "low_vocab_diversity",
                    "message": f"File có độ đa dạng từ vựng quá thấp ({vocab_div:.1%}), nghi lỗi lặp từ/lặp đoạn.",
                    "severity": "soft",
                })

    # Lặp lại các câu/unit nguyên văn liên tiếp
    found_consec = False
    for d in docs:
        units = d.get("units") or []
        consec = 0
        for i in range(1, len(units)):
            u_prev = norm(units[i - 1].get("text", ""))
            u_curr = norm(units[i].get("text", ""))
            if len(u_curr) > 12 and u_curr == u_prev:
                consec += 1
                if consec >= 2:
                    found_consec = True
                    break
            else:
                consec = 0
        if found_consec:
            break
    if found_consec:
        hits.append({
            "rule_id": "consecutive_dup_units",
            "message": "File có các đoạn/câu lặp lại nguyên văn liên tiếp.",
            "severity": "soft",
        })

    # 8. File cách đoạn không có nghĩa / phân mảnh vụn vặt / ký tự lạ
    if len(all_units) >= 8:
        avg_w = sum(u.get("words", 0) for u in all_units) / len(all_units)
        if avg_w < 2.5:
            hits.append({
                "rule_id": "fragmented_units",
                "message": f"File cách đoạn không có nghĩa: văn bản bị cắt vụn quá mức (trung bình {avg_w:.1f} từ/đoạn).",
                "severity": "soft",
            })

    if len(all_text) >= 40:
        std_chars = len(re.findall(r"[\w\s.,;:!?\"'()–—\-/]", all_text))
        noise_ratio = (len(all_text) - std_chars) / len(all_text)
        if noise_ratio > 0.15:
            hits.append({
                "rule_id": "high_noise_chars",
                "message": f"File chứa quá nhiều ký tự lạ/ký hiệu bất thường ({noise_ratio:.1%}).",
                "severity": "soft",
            })

    return hits


def _evaluate_suspicious_rules_cached(data: dict, digest: bytes | None = None) -> list[dict]:
    key = digest if digest is not None else _units_content_digest(data)
    with _SUSP_RULES_LOCK:
        cached = _SUSP_RULES_CACHE.get(key)
    if cached is not None:
        return [dict(h) for h in cached]
    hits = _evaluate_suspicious_rules_uncached(data)
    frozen = tuple(dict(h) for h in hits)
    with _SUSP_RULES_LOCK:
        if len(_SUSP_RULES_CACHE) >= _SUSP_RULES_CACHE_MAX:
            _SUSP_RULES_CACHE.clear()
        _SUSP_RULES_CACHE[key] = frozen
    return hits


def evaluate_suspicious_rules(data: dict) -> list[dict]:
    """Đánh giá chi tiết từng luật kiểm tra file nghi hủy (có cache theo digest nội dung)."""
    return _evaluate_suspicious_rules_cached(data)


def _evaluate_suspicious_with_learning(
    data: dict,
    *,
    work_dir: Path | None = None,
    exclude_stem: str = "",
) -> tuple[list[str], list[str]]:
    """Chạy luật cơ bản và (nếu truyền `work_dir`) kết hợp hiệu chỉnh luật + cảnh báo tự học."""
    digest = _units_content_digest(data)
    rule_hits = _evaluate_suspicious_rules_cached(data, digest=digest)
    if work_dir is None:
        return [h["message"] for h in rule_hits], [h["rule_id"] for h in rule_hits]

    from ..memory import evaluate_learned_suspicious

    learned = evaluate_learned_suspicious(
        work_dir, data, exclude_stem=exclude_stem, _units_digest=digest
    )
    suppressed = set(learned.get("suppressed_rules") or ())
    learned_reasons = list(learned.get("learned_reasons") or ())

    non_suppressed_hits = [
        h for h in rule_hits
        if h["severity"] == "hard" or h["rule_id"] not in suppressed
    ]
    # Nếu chỉ dính toàn luật mềm đã bị hiệu chỉnh tắt do báo nhầm nhiều (và không có cảnh báo học máy),
    # thì bỏ qua để ngừng báo oan cho người dùng.
    active_hits = rule_hits if (non_suppressed_hits or learned_reasons) else []
    reasons = [h["message"] for h in active_hits]
    rule_ids = [h["rule_id"] for h in active_hits]
    if learned_reasons:
        reasons.extend(learned_reasons)
        rule_ids.append("learned_similar_invalid")
    return reasons, rule_ids


def check_suspicious_document(
    data: dict,
    *,
    work_dir: Path | None = None,
    exclude_stem: str = "",
) -> list[str]:
    """Phát hiện các file có dấu hiệu lỗi bất thường có thể bị hủy (kèm tầng tự học nếu truyền `work_dir`)."""
    reasons, _ = _evaluate_suspicious_with_learning(
        data, work_dir=work_dir, exclude_stem=exclude_stem
    )
    return reasons


def resolve_suspicious_status(
    st: dict | None,
    units_data: dict | None = None,
    *,
    work_dir: Path | None = None,
) -> dict:
    """Xác định trạng thái nghi hủy / hủy thủ công và quyền chạy AI tự động của một hồ sơ.

    - File có dấu hiệu nghi hủy (`is_suspicious=True`) chỉ được phép chạy AI khi
      người dùng đã xem nội dung và xác nhận `suspicious_decision == "valid"`.
    - File thường được người dùng đánh dấu hủy thủ công (`suspicious_decision == "invalid"`)
      luôn bị chặn chạy AI (`blocked_auto=True`) và chặn duyệt xuất cho tới khi bỏ đánh dấu hủy.
    """
    st_dict = st if isinstance(st, dict) else {}
    excl_stem = str(st_dict.get("stem") or (units_data.get("file") if isinstance(units_data, dict) else "") or "")
    excl_stem = excl_stem.replace(".docx", "").strip()

    rule_ids: list[str] = []
    if units_data:
        reasons, rule_ids = _evaluate_suspicious_with_learning(
            units_data, work_dir=work_dir, exclude_stem=excl_stem
        )
        is_susp = bool(reasons)
    else:
        chk = st_dict.get("checks") or {}
        metrics = chk.get("metrics") if isinstance(chk, dict) else {}
        if isinstance(metrics, dict) and metrics.get("suspicious_reasons") is not None:
            reasons = list(metrics.get("suspicious_reasons") or [])
            is_susp = bool(metrics.get("is_suspicious") or reasons)
        else:
            reasons = list(st_dict.get("suspicious_reasons") or [])
            is_susp = bool(st_dict.get("is_suspicious") or reasons)
        rule_ids = list(st_dict.get("suspicious_rule_ids") or [])

    decision = normalize_suspicious_decision(st_dict.get("suspicious_decision"))
    susp_note = nfc(str(st_dict.get("suspicious_note") or "")).strip()
    manual_discard = bool(decision == SUSPICIOUS_DECISION_INVALID and not is_susp)
    return {
        "is_suspicious": is_susp,
        "suspicious_reasons": reasons,
        "suspicious_rule_ids": rule_ids,
        "suspicious_decision": decision,
        "suspicious_note": susp_note,
        "manual_discard": manual_discard,
        "needs_review": bool(is_susp and decision == SUSPICIOUS_DECISION_PENDING),
        "blocked_auto": bool((is_susp and decision != SUSPICIOUS_DECISION_VALID) or decision == SUSPICIOUS_DECISION_INVALID),
    }


def sync_suspicious_state(
    st: dict,
    units_data: dict | None = None,
    *,
    work_dir: Path | None = None,
) -> dict:
    """Đồng bộ thông tin nghi hủy từ `units_data` (nếu có) vào `state`.

    Bảo toàn quyết định hủy thủ công (`suspicious_decision == "invalid"`) ngay cả trên file thường.
    """
    info = resolve_suspicious_status(st, units_data, work_dir=work_dir)
    st["is_suspicious"] = info["is_suspicious"]
    st["suspicious_reasons"] = list(info["suspicious_reasons"])
    st["suspicious_rule_ids"] = list(info["suspicious_rule_ids"])
    if units_data and not info["is_suspicious"] and info["suspicious_decision"] not in (
        SUSPICIOUS_DECISION_INVALID,
        SUSPICIOUS_DECISION_VALID,
    ):
        st["suspicious_decision"] = SUSPICIOUS_DECISION_PENDING
        st["suspicious_decided_at"] = None
        st["suspicious_note"] = ""
        info["suspicious_decision"] = SUSPICIOUS_DECISION_PENDING
        info["suspicious_note"] = ""
        info["manual_discard"] = False
        info["needs_review"] = False
        info["blocked_auto"] = False
    else:
        st["suspicious_decision"] = info["suspicious_decision"]
        st["suspicious_note"] = info["suspicious_note"]
    return info
