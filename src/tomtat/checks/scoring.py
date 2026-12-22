"""Heuristic scoring estimates (ROUGE-2, BARTScore, G-Eval) for checks."""
from __future__ import annotations

from collections import Counter
import math
import re

from ..textutil import bigrams, count_words
from .core import ERROR, WARNING, CheckResult, _tokens_lower

# Từ hư/đại từ/từ đệm hội thoại tiếng Việt để giảm méo khi tính pseudo-reference đa chủ đề (BUG-153).
_ROUGE2_STOP_TOKENS = frozenset({
    "và", "của", "là", "có", "các", "những", "một", "được", "trong", "cho", "với", "để",
    "khi", "đã", "sẽ", "đang", "từ", "đến", "về", "như", "này", "đó", "nên", "mà", "thì",
    "hay", "hoặc", "nhưng", "vì", "do", "tại", "ở", "theo", "sau", "trước", "cũng", "rất",
    "nhiều", "hơn", "nhất", "không", "ko", "k", "chưa", "bị", "bởi", "cần", "phải", "lại",
    "ra", "vào", "lên", "xuống", "đi", "làm", "thế", "nào", "sao", "gì", "ai", "bạn", "mình",
    "ta", "chúng", "tôi", "họ", "nó", "nhé", "nha", "ạ", "ơi", "đấy", "đây", "kia", "luôn",
    "cứ", "hãy", "vậy", "rồi", "quá", "lắm", "chỉ", "còn", "cả", "mọi", "từng", "chút",
})

# Từ chỉ dẫn cấu trúc phổ biến trong câu truy vấn (không mang nghĩa chủ đề đặc thù — BUG-154).
_QUERY_META_TOKENS = frozenset({
    "liệt", "kê", "nêu", "tóm", "tắt", "trình", "bày", "phân", "tích", "chỉ",
    "rõ", "bỏ", "thông", "tin", "phụ", "điểm", "chính", "nội", "dung", "gồm",
    "bao", "nào", "kèm", "ngắn", "gọn", "hiệu", "quả",
})


def extract_query_signals(query: str) -> tuple[set[str], set[tuple[str, str]]]:
    """Trích xuất tập từ khóa nội dung và bigram nội dung từ câu truy vấn (lọc từ hư & từ chỉ dẫn khung — BUG-154)."""
    q = (query or "").strip()
    if not q:
        return set(), set()
    skip = _ROUGE2_STOP_TOKENS | _QUERY_META_TOKENS
    q_terms = {
        t for t in _tokens_lower(q)
        if t not in skip and (len(t) >= 2 or t.isdigit())
    }
    q_bigrams = {
        b for b in bigrams(q)
        if not (b[0] in skip and b[1] in skip)
    }
    return q_terms, q_bigrams


# Câu xã giao, chúc tụng, dẫn nguồn/liên kết mạng xã hội không nên chiếm chỗ trong pseudo-reference.
_ROUGE2_SOCIAL_NOISE_RE = re.compile(
    r"^\s*(?:chúc\s+(?:các|bạn|mọi)|cố\s+gắng\b|nguồn\s*:|link\s+|http[s]?://|"
    r"\(\s*còn\s+tiếp|\bcopy\b|theo\s+dõi\s+|chia\s+sẻ\s+|like\s+|comment\s+)",
    re.IGNORECASE,
)

# Dòng tiêu đề mục / mục đánh số / nhãn cấu trúc (định nghĩa, nguyên nhân, tác hại, cách xử lý...).
_ROUGE2_STRUCT_HEADING_RE = re.compile(
    r"^\s*(?:[\U0001F300-\U0001FAFF\u2600-\u27BF+\-•\*]+\s*)?"
    r"(?:phần|chương|mục|điều|\d+[\.\):]|[a-z]\)|biểu hiện|nguyên nhân|cơ chế|"
    r"tác hại|triệu chứng|cách xử lý|tóm lại)\b",
    re.IGNORECASE,
)


def has_sane_ai_extract(data: dict) -> bool:
    """Trả True nếu `data['ai_extract']` có sẵn là gợi ý tham chiếu hợp lệ (10%–50% và không phình quá trần thích ứng)."""
    budget_d = data.get("budget") or {}
    total_words = int(budget_d.get("total_words") or 0)
    b_high = int(budget_d.get("extract_target_high") or 0)
    ai_words_cap = max(
        650,
        round(b_high * 1.25) if b_high > 0 else round(total_words * 0.20),
    )
    ai_ext = (data.get("ai_extract") or "").strip()
    ai_w = count_words(ai_ext) if ai_ext else 0
    return bool(
        ai_ext
        and ai_w >= 15
        and (not total_words or (0.10 <= (ai_w / total_words) <= 0.50 and ai_w <= ai_words_cap))
    )


def _content_bigram_weight(bi: tuple[str, str], freq: Counter[tuple[str, str]]) -> float:
    a, b = bi
    if a in _ROUGE2_STOP_TOKENS and b in _ROUGE2_STOP_TOKENS:
        return 0.0
    capped = float(min(freq[bi], 6))
    if a in _ROUGE2_STOP_TOKENS or b in _ROUGE2_STOP_TOKENS:
        return 0.35 * capped
    return capped


def _build_submodular_pseudo_bigrams(
    units_flat: list[tuple[int, dict, list[tuple[str, str]]]],
    freq: Counter[tuple[str, str]],
    q_toks: set[str],
    target_w: int,
) -> list[tuple[str, str]]:
    """Sinh tập bigram pseudo-reference theo bao phủ giảm dần (submodular) có cân bằng đoạn/mục.

    Khắc phục hiện tượng pseudo-reference thuần tần suất bị dồn hết vào 1 mục duy nhất hoặc
    câu cảm thán/xã giao lặp từ (`BUG-153`), đồng thời vẫn giữ nguyên ngân sách `target_w`
    để F1 chuẩn tiếp tục phạt mạnh các bản trích chọn phình dài (`BUG-151`).
    """
    bi_w = {
        b: w
        for b in freq
        if freq[b] >= 2 and (w := _content_bigram_weight(b, freq)) > 0.0
    }
    if not bi_w or not units_flat:
        return []

    n_sents = len(units_flat)
    bucket_cands: list[list[tuple[float, int, list[tuple[str, str]], list[tuple[tuple[str, str], float]], float, int]]] = [
        [] for _ in range(4)
    ]
    for pos, (_, u, u_bi) in enumerate(units_flat):
        txt = u["text"]
        w = max(1, int(u.get("words") or count_words(txt) or 1))
        uniq_weighted = [(b, bi_w[b]) for b in set(u_bi) if b in bi_w]
        if not uniq_weighted:
            continue
        mult = 1.0
        if _ROUGE2_SOCIAL_NOISE_RE.search(txt) or "http://" in txt or "https://" in txt:
            mult *= 0.15
        elif txt.rstrip().endswith(("!", "?")) and w <= 15:
            mult *= 0.45
        if _ROUGE2_STRUCT_HEADING_RE.search(txt):
            mult *= 1.25
        if q_toks and (q_toks & set(_tokens_lower(txt))):
            mult *= 1.35
        denom = max(len(u_bi), 4) ** 0.75
        init_sc = (sum(bw for _, bw in uniq_weighted) / denom) * mult
        sb = min(3, (pos * 4) // n_sents)
        bucket_cands[sb].append((init_sc, w, u_bi, uniq_weighted, mult / denom, sb))

    # Giới hạn tối đa 60 câu ứng viên sáng nhất mỗi phần tư văn bản để bảo đảm O(nhanh) trên tài liệu rất dài
    cands: list[tuple[int, list[tuple[str, str]], list[tuple[tuple[str, str], float]], float, int]] = []
    for bc in bucket_cands:
        if len(bc) > 60:
            bc.sort(key=lambda x: x[0], reverse=True)
            bc = bc[:60]
        for _, w, u_bi, uniq_weighted, scale, sb in bc:
            cands.append((w, u_bi, uniq_weighted, scale, sb))

    if not cands:
        return []

    covered: Counter[tuple[str, str]] = Counter()
    bucket_w: Counter[int] = Counter()
    picked_bi: list[tuple[str, str]] = []
    used: set[int] = set()
    acc_w = 0
    bucket_norm = max(40.0, target_w / 3.0)

    while acc_w < target_w and len(used) < len(cands):
        best_i = -1
        best_sc = -1.0
        for ci, (_, _, uniq_weighted, scale, sb) in enumerate(cands):
            if ci in used:
                continue
            raw_gain = sum(bw / (1.0 + 1.5 * covered[b]) for b, bw in uniq_weighted)
            if raw_gain <= 0.0:
                continue
            b_pen = 1.0 / (1.0 + bucket_w[sb] / bucket_norm)
            sc = raw_gain * scale * b_pen
            if sc > best_sc:
                best_sc = sc
                best_i = ci
        if best_i < 0 or best_sc <= 0.0:
            break
        used.add(best_i)
        w, u_bi, uniq_weighted, _, sb = cands[best_i]
        picked_bi.extend(u_bi)
        for b, _ in uniq_weighted:
            covered[b] += 1
        bucket_w[sb] += w
        acc_w += w

    return picked_bi


def _build_query_focused_pseudo_bigrams(
    units_with_doc: list[tuple[int, int, dict, list[tuple[str, str]]]],
    q_terms: set[str],
    q_bigrams: set[tuple[str, str]],
    target_w: int,
) -> list[tuple[str, str]]:
    """Sinh tập bigram pseudo-reference bám sát câu truy vấn (`query`) theo bao phủ giảm dần (`BUG-154`).

    Khắc phục hiện tượng bài có phần nội dung ngoài truy vấn chiếm đa số (vd. `S110514`: ~73% là bài phụ
    đu đủ bị câu truy vấn yêu cầu loại trừ `"bỏ thông tin phụ"`) khiến pseudo-reference toàn cục/4-phần-tư
    bỏ qua vùng trả lời truy vấn và phạt oan bản trích chọn đúng truy vấn xuống `ERROR rouge2_low`.
    Vẫn giữ nguyên ngân sách `target_w` và chấm bằng F1 chuẩn để không phá vỡ `BUG-151` / `BUG-153`.
    """
    if len(q_terms) < 2 or len(units_with_doc) <= 1:
        return []

    n = len(units_with_doc)
    u_toks_list: list[set[str]] = []
    df: Counter[str] = Counter()
    for _, _, u, _ in units_with_doc:
        ut = set(_tokens_lower(u["text"]))
        u_toks_list.append(ut)
        for t in (ut & q_terms):
            df[t] += 1
    idf = {t: math.log((1.0 + n) / (1.0 + df[t])) + 1.0 for t in q_terms}

    q_raw: list[float] = []
    q_hits: list[tuple[set[str], set[tuple[str, str]]]] = []
    for pos, (_, _, u, u_bi) in enumerate(units_with_doc):
        txt = u["text"]
        w = max(1, int(u.get("words") or count_words(txt) or 1))
        matched_t = u_toks_list[pos] & q_terms
        matched_bi = set(u_bi) & q_bigrams
        raw = sum(idf[t] for t in matched_t) + 2.5 * len(matched_bi)
        sc = (raw / (max(w, 6) ** 0.45)) if raw > 0.0 else 0.0
        if _ROUGE2_SOCIAL_NOISE_RE.search(txt) or "http://" in txt or "https://" in txt:
            sc *= 0.15
        q_raw.append(sc)
        q_hits.append((matched_t, matched_bi))

    if max(q_raw) <= 0.0:
        return []

    # Lan truyền ngữ cảnh cục bộ trong cùng văn bản (giữ các câu trả lời nằm ngay dưới tiêu đề/câu dẫn khớp query)
    q_ctx: list[float] = [0.0] * n
    for i in range(n):
        dn_i = units_with_doc[i][0]
        neigh_sum = 0.0
        neigh_w = 0.0
        for d in range(-4, 5):
            j = i + d
            if d == 0 or j < 0 or j >= n or units_with_doc[j][0] != dn_i:
                continue
            decay = 1.0 / (1.0 + abs(d))
            neigh_sum += decay * q_raw[j]
            neigh_w += decay
        neigh_avg = (neigh_sum / neigh_w) if neigh_w > 0.0 else 0.0
        q_ctx[i] = 0.65 * q_raw[i] + 0.35 * neigh_avg

    max_q_ctx = max(q_ctx) or 1.0
    q_bi_freq: Counter[tuple[str, str]] = Counter()
    for i, (_, _, _, u_bi) in enumerate(units_with_doc):
        if q_ctx[i] <= 0.0:
            continue
        for b in u_bi:
            q_bi_freq[b] += q_ctx[i]

    # Chỉ chọn các câu nằm trong vùng liên quan câu truy vấn (giới hạn 240 ứng viên mạnh nhất để đảm bảo O(nhanh))
    raw_cands: list[tuple[float, int, list[tuple[str, str]], set[str], set[tuple[str, str]], list[tuple[tuple[str, str], float]], float, float]] = []
    for i, (_, idx, u, u_bi) in enumerate(units_with_doc):
        if q_ctx[i] <= 0.08 * max_q_ctx:
            continue
        txt = u["text"]
        w = max(1, int(u.get("words") or count_words(txt) or 1))
        matched_t, matched_bi = q_hits[i]
        uniq_bi: list[tuple[tuple[str, str], float]] = []
        for b in set(u_bi):
            if b[0] in _ROUGE2_STOP_TOKENS and b[1] in _ROUGE2_STOP_TOKENS:
                continue
            bw = min(q_bi_freq[b], 6.0 * max_q_ctx)
            if b[0] in _ROUGE2_STOP_TOKENS or b[1] in _ROUGE2_STOP_TOKENS:
                bw *= 0.35
            if bw > 0.0:
                uniq_bi.append((b, bw))
        mult = 1.0
        if _ROUGE2_SOCIAL_NOISE_RE.search(txt) or "http://" in txt or "https://" in txt:
            mult *= 0.15
        elif txt.rstrip().endswith(("!", "?")) and w <= 15:
            mult *= 0.45
        if _ROUGE2_STRUCT_HEADING_RE.search(txt):
            mult *= 1.25
        if idx < 2 and q_ctx[i] >= 0.25 * max_q_ctx:
            mult *= 1.15
        denom = max(len(u_bi), 4) ** 0.72
        scale = mult / denom
        init_sc = (2.2 * (sum(idf[t] for t in matched_t) + 2.5 * len(matched_bi)) + 1.5 * (q_ctx[i] / max_q_ctx)) * scale
        raw_cands.append((init_sc, w, u_bi, matched_t, matched_bi, uniq_bi, q_ctx[i] / max_q_ctx, scale))

    if not raw_cands:
        return []
    if len(raw_cands) > 240:
        raw_cands.sort(key=lambda x: x[0], reverse=True)
        raw_cands = raw_cands[:240]

    cov_t: Counter[str] = Counter()
    cov_bi: Counter[tuple[str, str]] = Counter()
    used: set[int] = set()
    picked_bi: list[tuple[str, str]] = []
    acc_w = 0
    while acc_w < target_w and len(used) < len(raw_cands):
        best_i = -1
        best_sc = -1.0
        for ci, (_, _, _, mt, mbi, ubi, q_norm, scale) in enumerate(raw_cands):
            if ci in used:
                continue
            q_gain = sum(idf[t] / (1.0 + 1.5 * cov_t[t]) for t in mt)
            q_gain += sum(2.5 / (1.0 + 1.5 * cov_bi[b]) for b in mbi)
            bi_gain = sum(bw / (1.0 + 1.5 * cov_bi[b]) for b, bw in ubi) / max_q_ctx
            sc = (2.2 * q_gain + 0.8 * bi_gain + 1.5 * q_norm) * scale
            if sc > best_sc:
                best_sc = sc
                best_i = ci
        if best_i < 0 or best_sc <= 0.0:
            break
        used.add(best_i)
        _, w, u_bi, mt, mbi, ubi, _, _ = raw_cands[best_i]
        picked_bi.extend(u_bi)
        for t in mt:
            cov_t[t] += 1
        for b in mbi:
            cov_bi[b] += 1
        for b, _ in ubi:
            cov_bi[b] += 1
        acc_w += w

    return picked_bi


def estimate_rouge2(data: dict, extract: str) -> float:
    """Ước lượng điểm ROUGE-2 F1 (%) của bản trích chọn (ngưỡng chuẩn > 33.00%).

    Dùng F1 chuẩn (thay vì `max(recall, f1)`) để phản ánh đúng cả Recall lẫn Precision:
    bản trích chọn quá dài (38%–50% ở bài dài) sẽ làm loãng Precision và kéo tụt ROUGE-2 F1.
    Chỉ đối chiếu `ai_extract` khi gợi ý đó tự thân hợp lệ (10%–50% và không vượt trần thích ứng
    `max(650, round(1.25 * extract_target_high))`, dự phòng `20%` số từ gốc), đồng thời đối chiếu
    các pseudo-reference cùng độ dài `extract_target_mid` (dự phòng ~25% số từ, kẹp trần 360 từ
    khi không có ngân sách): tập câu trọng tâm tần suất toàn cục, tập câu bao phủ đa chủ đề
    giảm nhiễu xã giao/cảm thán (`BUG-153`), và tập câu bám sát câu truy vấn `query` (`BUG-154`).
    """
    ext_bi = bigrams(extract)
    if not ext_bi:
        return 0.0
    ext_counts = Counter(ext_bi)
    budget_d = data.get("budget") or {}
    total_words = int(budget_d.get("total_words") or 0)
    scores: list[float] = []

    def _f1_against(ref_bi: list[tuple[str, str]]) -> float:
        if not ref_bi:
            return 0.0
        ref_counts = Counter(ref_bi)
        overlap = sum(min(ext_counts[b], ref_counts[b]) for b in ext_counts)
        recall = overlap / len(ref_bi)
        prec = overlap / len(ext_bi)
        return (2 * prec * recall / (prec + recall)) if (prec + recall) else 0.0

    # 1. So với gợi ý trích chọn tham chiếu trong file (ai_extract) nếu gợi ý đó hợp lệ (10%–50% và không phình bất thường)
    if has_sane_ai_extract(data):
        ai_ext = (data.get("ai_extract") or "").strip()
        ref_bi = bigrams(ai_ext)
        if ref_bi:
            scores.append(_f1_against(ref_bi))

    # 2. So với tập câu trọng tâm (pseudo-reference theo `extract_target_mid`; dự phòng ~25% số từ, kẹp trần 360 từ)
    all_src_bi: list[tuple[str, str]] = []
    units_flat: list[tuple[int, dict, list[tuple[str, str]]]] = []
    units_with_doc: list[tuple[int, int, dict, list[tuple[str, str]]]] = []
    for d in data.get("docs") or []:
        dn = int(d.get("n") or 1)
        for idx, u in enumerate(d.get("units") or []):
            u_bi = bigrams(u["text"])
            all_src_bi.extend(u_bi)
            if u_bi:
                units_flat.append((idx, u, u_bi))
                units_with_doc.append((dn, idx, u, u_bi))
    if all_src_bi:
        freq = Counter(all_src_bi)
        q_toks, q_bigrams = extract_query_signals(data.get("query") or "")
        b_mid = int(budget_d.get("extract_target_mid") or 0)
        b_min = int(budget_d.get("extract_min") or 0)
        if b_mid > 0:
            target_w = max(40, b_mid)
        elif total_words > 0:
            target_w = max(40, b_min, min(int(total_words * 0.25), 360))
        else:
            target_w = 180

        # 2a. Pseudo-reference tần suất toàn cục (tốt cho văn bản tập trung 1 trục chủ đề chính)
        scored_units = []
        for idx, u, u_bi in units_flat:
            centrality = sum(freq[b] for b in u_bi) / (len(u_bi) ** 0.85)
            if idx < 3:
                centrality *= 1.25
            if q_toks and (q_toks & set(_tokens_lower(u["text"]))):
                centrality *= 1.35
            scored_units.append((centrality, u["words"], u_bi))
        scored_units.sort(key=lambda x: x[0], reverse=True)
        salient_bi: list[tuple[str, str]] = []
        acc_w = 0
        for _, w, u_bi in scored_units:
            salient_bi.extend(u_bi)
            acc_w += w
            if acc_w >= target_w:
                break
        if salient_bi:
            scores.append(_f1_against(salient_bi))

        # 2b. Pseudo-reference bao phủ đa chủ đề (submodular) có lọc từ hư & câu xã giao/cảm thán (BUG-153)
        sub_bi = _build_submodular_pseudo_bigrams(units_flat, freq, q_toks, target_w)
        if sub_bi:
            scores.append(_f1_against(sub_bi))

        # 2c. Pseudo-reference bám sát câu truy vấn (query) có IDF + lan truyền ngữ cảnh cục bộ (BUG-154)
        if len(q_toks) >= 2:
            q_bi_ref = _build_query_focused_pseudo_bigrams(units_with_doc, q_toks, q_bigrams, target_w)
            if q_bi_ref:
                scores.append(_f1_against(q_bi_ref))

    raw = max(scores) if scores else 0.0
    return round(min(1.0, raw) * 100.0, 2)


def estimate_bartscore(src_plain: str, extract: str, abstract: str, missing_nums: int = 0) -> float:
    """Ước lượng BARTScore (log-likelihood sinh bản biên soạn từ văn bản gốc; ngưỡng >= -2.56)."""
    abs_toks = _tokens_lower(abstract)
    if not abs_toks:
        return -5.00
    src_tok_set = set(_tokens_lower(src_plain))
    ext_tok_set = set(_tokens_lower(extract))
    src_bi_set = set(bigrams(src_plain))
    ext_bi_set = set(bigrams(extract))
    abs_bi = bigrams(abstract)

    uni_src = sum(1 for t in abs_toks if t in src_tok_set) / len(abs_toks)
    uni_ext = sum(1 for t in abs_toks if t in ext_tok_set) / len(abs_toks) if ext_tok_set else uni_src
    bi_src = (sum(1 for b in abs_bi if b in src_bi_set) / len(abs_bi)) if abs_bi else uni_src
    bi_ext = (sum(1 for b in abs_bi if b in ext_bi_set) / len(abs_bi)) if (abs_bi and ext_bi_set) else bi_src

    p_gen = 0.35 * uni_src + 0.15 * uni_ext + 0.35 * bi_src + 0.15 * bi_ext
    p_eff = max(0.015, min(0.85, (p_gen ** 1.85) * 0.52))
    score = math.log(p_eff) - (0.18 * missing_nums)
    return round(score, 2)


def estimate_geval_heuristic(res: CheckResult, bart_est: float, rouge2_est: float = 40.0) -> float:
    """Ước lượng nhanh điểm G-Eval (thang 1.00 - 5.00, ngưỡng >= 4.25) khi chưa có điểm chấm từ LLM.

    Chỉ trừ điểm theo các lỗi/cảnh báo thuộc chính bản biên soạn (`target == "abstract"`) và BARTScore,
    tuyệt đối không để lỗi ở bước trích chọn (`compress_high`, `rouge2_low`, `suspicious_file`...)
    kéo tụt `geval_est` và ép bước biên soạn phải chạy lại vô ích.
    """
    if not res.metrics.get("abstract_words"):
        return 0.0
    score = 4.65
    for iss in res.issues:
        if iss.code in ("rouge2_low", "bartscore_low", "geval_low"):
            continue
        if iss.target != "abstract":
            continue
        if iss.level == ERROR:
            score -= 0.45
        elif iss.level == WARNING:
            score -= 0.15
    if bart_est < -2.56:
        score -= min(0.8, (-2.56 - bart_est) * 0.6)
    return round(max(1.0, min(5.0, score)), 2)
