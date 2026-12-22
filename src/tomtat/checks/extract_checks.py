"""Kiểm tra cơ học bản trích chọn: nén, nguyên văn, đúng thứ tự, ROUGE-2."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import heapq
import re

from ..textutil import (
    _no_split_after_dot,
    count_words,
    find_ocr_glued_noise,
    index_subtokens,
    is_word_boundary_at,
    is_word_boundary_match,
    lines_of,
    norm,
    split_sentences,
)
from ..units import (
    assemble_extract,
    detect_doc_section_headings,
    find_extract_numbered_sequence_gaps,
    normalize_excerpts,
    normalize_selections,
)
from .core import ERROR, WARNING, CheckResult
from .scoring import estimate_rouge2, has_sane_ai_extract

_ROUGE2_PSEUDO_HARD_FLOOR = 18.0

_SENT_END_RE = re.compile(r'[.!?…]+["”’\')\]]*$')
_INLINE_SENT_END_RE = re.compile(r'[.!?…]+["”’\')\]]*(?=\s|$)')
_EDGE_PUNCT = '.,;:!?…"\'“”‘’()[]{}<>«»-–—/\\|'
_ATTACH_PUNCT_HEAD = frozenset(".,;:!?)]}”’")
_MIN_GLUED_PARTIAL_WORDS = 3
_MAX_PARTIAL_STEPBACK = 4
_SHORT_MARKER_RE = re.compile(
    r"^(?:(?:\d{1,3}|[IVXLCDM]{1,5}|[a-zA-Z])\s*\.|(?:\(\d{1,3}\)|\([a-zA-Z]\)|\d{1,3}\)|[a-zA-Z]\)))$"
)
_LEADING_GLUED_MARKER_RE = re.compile(
    r"^(?:(?:\d{1,3}|[IVXLCDM]{1,5})\s*\.|(?:\(\d{1,3}\)|\d{1,3}\)))"
)
_TRAILING_GLUED_MARKER_RE = re.compile(
    r"(?:(?:\d{1,3}|[IVXLCDM]{1,5})\s*\.|(?:\(\d{1,3}\)|\d{1,3}\)))$"
)


def _clean_index_token(tok: str) -> str:
    """Gỡ dấu câu và ký hiệu trang trí (bullet/emoji như ▪️, •, ⚜️) ở hai đầu token để lập chỉ mục từ."""
    n = len(tok)
    start = 0
    while start < n and not tok[start].isalnum():
        start += 1
    end = n
    while end > start and not tok[end - 1].isalnum():
        end -= 1
    if start < end:
        return tok[start:end]
    return tok.strip(_EDGE_PUNCT)


def _index_subtokens(text: str) -> list[str]:
    """Tách mọi subtoken `isalnum()` liên tiếp đồng bộ 100% với `_is_word_boundary_match`.

    Bảo đảm lập chỉ mục đầy đủ cả khi từ nằm sát dấu câu không khoảng trắng (`BUG-112`:
    `Ford…chỉ`, `11.Càng`, `béo.Protein`, `CHND-Trung`, `(C.HNDTH)`, `a/b`, `▪️Trong`)
    lẫn ranh giới dính nhiễu OCR/sách in (`BUG-129`: `đã69`, `đạo71`, `địch1.`, `tácKỶ YẾU`, `239KỶ`).
    """
    return index_subtokens(text)


def _is_word_boundary_match(text: str, idx: int, end: int) -> bool:
    """Kiểm tra đoạn `[idx:end]` trong `text` không cắt cụt giữa một từ (cả hai đầu)."""
    return is_word_boundary_match(text, idx, end)


def _find_word_boundary_in_source(source: str, sub: str, start: int = 0) -> int:
    """Tìm vị trí xuất hiện nguyên văn đúng ranh giới từ của `sub` trong `source` kể từ `start`."""
    if not sub:
        return -1
    search_from = max(0, start)
    sub_len = len(sub)
    limit = len(source) - sub_len
    while search_from <= limit:
        idx = source.find(sub, search_from)
        if idx < 0:
            return -1
        if _is_word_boundary_match(source, idx, idx + sub_len):
            return idx
        search_from = idx + 1
    return -1


def _is_valid_sentence_end_in_source(source: str, end: int, s: str) -> bool:
    """Cho phép dừng tại dấu kết câu hợp lệ bên trong một đơn vị bị gộp nhiều câu."""
    m = _SENT_END_RE.search(s)
    if not m:
        return False
    if end < len(source) and source[end].isalnum():
        if not (source[end].isupper() and end + 1 < len(source) and source[end + 1].islower()):
            return False
    punct = m.group(0).rstrip('"”’\')]')
    if punct == "." and _no_split_after_dot(s, 0, m.start()):
        return False
    return True


def _source_index(data: dict):
    """Chuỗi nguồn nối các đơn vị + bản đồ vị trí -> đơn vị."""
    parts, spans = [], []
    pos = 0
    for d in data["docs"]:
        for u in d["units"]:
            t = norm(u["text"])
            if parts:
                pos += 1  # khoảng trắng nối
            spans.append((pos, pos + len(t), d.get("n", 1), u.get("id", 1)))
            parts.append(t)
            pos += len(t)
    return " ".join(parts), spans


def _first_space_token(text: str, start: int = 0) -> str:
    sp = text.find(" ", start)
    return text[start:] if sp < 0 else text[start:sp]


def _last_space_token(text: str, end: int) -> str:
    sp = text.rfind(" ", 0, end)
    return text[:end] if sp < 0 else text[sp + 1:end]


class _UnitMatcherIndex:
    """Chỉ mục đơn vị gốc dựng lười (chỉ tạo khi có đoạn dính câu/vế không khớp thẳng `_find_word_boundary_in_source`)."""

    def __init__(self, source: str, spans: list[tuple[int, int, int, int]]) -> None:
        self.source = source
        self.entries: list[tuple[int, int, int, int, str, int]] = []
        self.entry_starts: list[int] = []
        self.by_first_tok: dict[str, list[int]] = defaultdict(list)
        self.by_last_tok: dict[str, list[int]] = defaultdict(list)
        self.by_boundary_marker: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        self._all_tok_index: dict[str, list[int]] | None = None

        for a, b, dn, uid in spans:
            if a >= b:
                continue
            u_text = source[a:b]
            u_words = count_words(u_text)
            idx = len(self.entries)
            self.entries.append((a, b, dn, uid, u_text, u_words))
            self.entry_starts.append(a)
            self.by_first_tok[_first_space_token(u_text)].append(idx)
            self.by_last_tok[_last_space_token(u_text, len(u_text))].append(idx)
            self._index_boundary_markers(idx, u_text)

    def _index_boundary_markers(self, entry_idx: int, u_text: str) -> None:
        """Lập chỉ mục các mẩu đánh số mục hợp lệ (vd. '4.', '12 .', 'I.', 'a)') nằm ở đúng đầu/cuối đơn vị gốc."""
        u_len = len(u_text)
        seen: set[tuple[int, int]] = set()

        def _try_add(start_in_u: int, end_in_u: int) -> None:
            if start_in_u < 0 or end_in_u <= start_in_u or end_in_u > u_len:
                return
            if start_in_u == 0 and end_in_u == u_len:
                return
            if (start_in_u, end_in_u) in seen:
                return
            piece = u_text[start_in_u:end_in_u]
            if not _SHORT_MARKER_RE.fullmatch(piece):
                return
            if not _is_word_boundary_match(u_text, start_in_u, end_in_u):
                return
            seen.add((start_in_u, end_in_u))
            self.by_boundary_marker[_first_space_token(piece)].append((entry_idx, start_in_u, end_in_u))

        # Mẩu đánh số ở đầu đơn vị (có khoảng trắng hoặc dính liền như "11.Càng...")
        sp1 = u_text.find(" ")
        if sp1 > 0:
            _try_add(0, sp1)
            sp2 = u_text.find(" ", sp1 + 1)
            if sp2 > sp1 + 1 and u_text[sp1 + 1:sp2] == ".":
                _try_add(0, sp2)
        m_lead = _LEADING_GLUED_MARKER_RE.match(u_text)
        if m_lead:
            _try_add(0, m_lead.end())

        # Mẩu đánh số ở cuối đơn vị (vd. "... 4.", "... 12 .", hoặc dính liền "...mồm.2.")
        rsp1 = u_text.rfind(" ")
        if rsp1 >= 0:
            _try_add(rsp1 + 1, u_len)
            if u_text[rsp1 + 1:] == "." and rsp1 > 0:
                rsp2 = u_text.rfind(" ", 0, rsp1)
                _try_add(0 if rsp2 < 0 else rsp2 + 1, u_len)
        m_trail = _TRAILING_GLUED_MARKER_RE.search(u_text)
        if m_trail:
            _try_add(m_trail.start(), u_len)

    @property
    def all_tok_index(self) -> dict[str, list[int]]:
        if self._all_tok_index is None:
            idx_map: dict[str, list[int]] = defaultdict(list)
            for k, (_, _, _, _, u_text, _) in enumerate(self.entries):
                seen_toks: set[str] = set()
                for sub in _index_subtokens(u_text):
                    if sub not in seen_toks:
                        seen_toks.add(sub)
                        idx_map[sub].append(k)
            self._all_tok_index = idx_map
        return self._all_tok_index

    def _lookup_candidates(self, text_anchor: str) -> list[int]:
        """Tra nhanh danh sách chỉ số đơn vị gốc có thể chứa `text_anchor` qua chỉ mục subtoken."""
        tok_map = self.all_tok_index
        seen_k: set[str] = set()
        keys: list[str] = []
        for sub in _index_subtokens(text_anchor):
            if sub not in seen_k:
                seen_k.add(sub)
                keys.append(sub)
        if not keys:
            return []
        lists = [tok_map.get(k) for k in keys]
        if not all(lists):
            return []
        lists_sorted = sorted(lists, key=len)  # type: ignore[arg-type]
        cand_ids = lists_sorted[0]
        if len(lists_sorted) >= 2 and len(cand_ids) > 8:
            second_set = set(lists_sorted[1])
            cand_ids = [cid for cid in cand_ids if cid in second_set]
        return cand_ids

    def _iter_transitions(
        self,
        s: str,
        offset: int,
        min_src_pos: int,
        *,
        enforce_order: bool,
        allow_partial: bool,
    ) -> list[tuple[int, str, str, int, int]]:
        """Trả về các bước chuyển hợp lệ `(next_off, text, status, idx, end)` tại vị trí `offset`."""
        n = len(s)
        out: list[tuple[int, str, str, int, int]] = []
        best_exact: dict[tuple[int, str], tuple[int, str, str, int, int]] = {}

        def _record(next_off: int, p_text: str, status: str, idx: int, end: int) -> None:
            key = (next_off, status)
            prev = best_exact.get(key)
            if prev is None or end < prev[4]:
                best_exact[key] = (next_off, p_text, status, idx, end)

        fw = _first_space_token(s, offset)
        for k in self.by_first_tok.get(fw, ()):
            a, b, _, _, u_text, _ = self.entries[k]
            if enforce_order and a < min_src_pos:
                continue
            u_len = len(u_text)
            end_off = offset + u_len
            # 1. Khớp trọn đơn vị gốc (không giới hạn số từ tối thiểu — kể cả đề mục 1-2 từ)
            if end_off <= n and s.startswith(u_text, offset) and (end_off == n or s[end_off] == " "):
                next_off = n if end_off == n else end_off + 1
                _record(next_off, u_text, "ok", a, b)
                continue
            # 2. Khớp tiền tố kết thúc tại dấu kết câu hợp lệ bên trong một đơn vị bị gộp (BUG-062)
            for m in _INLINE_SENT_END_RE.finditer(u_text):
                end_in_u = m.end()
                if end_in_u >= u_len:
                    continue
                cand_end_off = offset + end_in_u
                if cand_end_off > n:
                    break
                if cand_end_off < n and s[cand_end_off] != " ":
                    continue
                prefix = u_text[:end_in_u]
                if s.startswith(prefix, offset) and _is_valid_sentence_end_in_source(
                    self.source, a + end_in_u, prefix
                ):
                    next_off = n if cand_end_off == n else cand_end_off + 1
                    _record(next_off, prefix, "ok", a, a + end_in_u)

        # 3. Khớp trích đoạn phần ý chính trong 1 đơn vị (đầu/giữa/cuối hoặc nhiều vế cùng câu, >= 3 từ)
        if allow_partial:
            # 3a. Mẩu đánh số mục hợp lệ nằm đúng ranh giới đầu/cuối đơn vị (vd. "4." ở cuối câu nối với câu kế tiếp)
            for k, start_in_u, end_in_u in self.by_boundary_marker.get(fw, ()):
                a, b, _, _, u_text, _ = self.entries[k]
                idx_src = a + start_in_u
                end_src = a + end_in_u
                if enforce_order and idx_src < min_src_pos:
                    continue
                marker = u_text[start_in_u:end_in_u]
                cand_end_off = offset + len(marker)
                if cand_end_off > n:
                    continue
                if cand_end_off < n and s[cand_end_off] != " ":
                    continue
                if cand_end_off == n and offset == 0:
                    continue
                if s.startswith(marker, offset):
                    status = "lead_cut" if end_src == b else "partial"
                    next_off = n if cand_end_off == n else cand_end_off + 1
                    _record(next_off, marker, status, idx_src, end_src)

            p1 = s.find(" ", offset)
            p2 = s.find(" ", p1 + 1) if p1 > offset else -1

            # 3b. Trích đoạn ngắn 1–2 từ đi cùng đoạn >= 3 từ trong CÙNG một đơn vị
            #     (vd. tiêu đề ngắn "Đẹp da" + bỏ chú thích ảnh + "Nước đậu đỏ rang..." trong cùng câu [28])
            short_cands: list[tuple[int, str]] = []
            if p1 > offset:
                c1 = s[offset:p1]
                if 1 <= count_words(c1) < _MIN_GLUED_PARTIAL_WORDS:
                    short_cands.append((p1, c1))
                c2_end = n if p2 < 0 else p2
                c2 = s[offset:c2_end]
                if 1 <= count_words(c2) < _MIN_GLUED_PARTIAL_WORDS:
                    short_cands.append((c2_end, c2))
            elif offset > 0:
                c_last = s[offset:n]
                if 1 <= count_words(c_last) < _MIN_GLUED_PARTIAL_WORDS:
                    short_cands.append((n, c_last))

            # 3b-i. Đoạn ngắn 1–2 từ đứng trước đoạn >= 3 từ trong CÙNG đơn vị `k`
            for cand_end_off, cand_text in short_cands:
                if cand_end_off >= n:
                    continue
                after_off = cand_end_off + 1
                q1 = s.find(" ", after_off)
                if q1 <= after_off:
                    continue
                q2 = s.find(" ", q1 + 1)
                if q2 <= q1 + 1:
                    continue
                q3 = s.find(" ", q2 + 1)
                next_anchor = s[after_off:] if q3 < 0 else s[after_off:q3]
                cand_w = count_words(cand_text)
                for k in self._lookup_candidates(next_anchor):
                    a, b, _, _, u_text, _ = self.entries[k]
                    if enforce_order and b <= min_src_pos:
                        continue
                    # Tìm vị trí muộn nhất của `next_anchor` trong `u_text` (tối đa khoảng phía trước cho `cand_text`)
                    next_pos = -1
                    sf_n = max(0, min_src_pos - a) if enforce_order else 0
                    while True:
                        hit = u_text.find(next_anchor, sf_n)
                        if hit < 0:
                            break
                        if _is_word_boundary_match(u_text, hit, hit + len(next_anchor)):
                            next_pos = hit
                        sf_n = hit + 1
                    if next_pos <= 0:
                        continue
                    min_u = max(0, min_src_pos - a) if enforce_order else 0
                    if next_pos - min_u < len(cand_text):
                        continue
                    sf_c = min_u
                    while sf_c <= next_pos - len(cand_text):
                        st_u = u_text.find(cand_text, sf_c, next_pos)
                        if st_u < 0:
                            break
                        en_u = st_u + len(cand_text)
                        if _is_word_boundary_match(u_text, st_u, en_u):
                            one_word_ok = (
                                cand_w >= 2
                                or st_u == 0
                                or cand_text[-1] in ":.,;)-–—"
                                or (st_u > 0 and u_text[st_u - 1] in ":.;-–—…(\"'“")
                            )
                            if one_word_ok:
                                _record(after_off, cand_text, "partial", a + st_u, a + en_u)
                                break
                        sf_c = st_u + 1

            # 3b-ii. Đoạn ngắn 1–2 từ hoặc dấu câu đóng/ngắt (vd. ".", ",", ").") nối sau một đoạn trích 1 phần
            #        trước đó trong CÙNG đơn vị (a < min_src_pos < b, vd. tách số chú thích 'địch1.' -> 'địch.')
            if enforce_order and min_src_pos > 0:
                pos_idx = bisect_right(self.entry_starts, min_src_pos) - 1
                if 0 <= pos_idx < len(self.entries):
                    a, b, _, _, u_text, _ = self.entries[pos_idx]
                    if a < min_src_pos < b:
                        rem_start = min_src_pos - a
                        u_len = len(u_text)
                        if offset < n and (s[offset] in _ATTACH_PUNCT_HEAD or s[offset] == '"'):
                            p_end = s.find(" ", offset)
                            p_end = n if p_end < 0 else p_end
                            p_tok = s[offset:p_end]
                            if 1 <= len(p_tok) <= 4 and not any(ch.isalnum() for ch in p_tok):
                                sf_p = rem_start
                                while sf_p <= u_len - len(p_tok):
                                    st_u = u_text.find(p_tok, sf_p)
                                    if st_u < 0:
                                        break
                                    en_u = st_u + len(p_tok)
                                    skipped = u_text[rem_start:st_u].strip()
                                    if _is_word_boundary_match(u_text, st_u, en_u) and (
                                        (skipped.isdecimal() and 1 <= len(skipped) <= 4)
                                        or en_u == u_len
                                        or not u_text[en_u:].strip(" _")
                                    ):
                                        st_lbl = "lead_cut" if en_u == u_len else "partial"
                                        nxt_o = n if p_end == n else p_end + 1
                                        _record(nxt_o, p_tok, st_lbl, a + st_u, a + en_u)
                                        break
                                    sf_p = st_u + 1
                                # Hỗ trợ chuỗi 2 dấu câu tách bởi số chú thích trong gốc (vd. '”4.' -> '”.')
                                if len(p_tok) >= 2:
                                    ch0 = p_tok[0]
                                    st0 = u_text.find(ch0, rem_start)
                                    if st0 >= rem_start and st0 - rem_start <= 4:
                                        skipped0 = u_text[rem_start:st0].strip()
                                        if (not skipped0 or skipped0.isdecimal()) and _is_word_boundary_match(u_text, st0, st0 + 1):
                                            _record(offset + 1, ch0, "partial", a + st0, a + st0 + 1)
                        for cand_end_off, cand_text in short_cands:
                            cand_w = count_words(cand_text)
                            sf_c = rem_start
                            while sf_c <= u_len - len(cand_text):
                                st_u = u_text.find(cand_text, sf_c)
                                if st_u < 0:
                                    break
                                en_u = st_u + len(cand_text)
                                if _is_word_boundary_match(u_text, st_u, en_u):
                                    if cand_w >= 2 or en_u == u_len or _SHORT_MARKER_RE.fullmatch(cand_text):
                                        st_lbl = "lead_cut" if en_u == u_len else "partial"
                                        nxt_o = n if cand_end_off == n else cand_end_off + 1
                                        _record(nxt_o, cand_text, st_lbl, a + st_u, a + en_u)
                                        break
                                sf_c = st_u + 1

            # 3c. Tiêu đề / cụm mở đầu 2 từ nằm đúng đầu đơn vị gốc (`start_in_u == 0` hoặc sau bullet phi chữ-số)
            #     ngay cả khi nối sang đơn vị kế tiếp (vd. "Đẹp da" tách từ "Đẹp da - Ảnh minh họa: Internet." + câu sau)
            if p1 > offset:
                c2_end = n if p2 < 0 else p2
                if c2_end < n or offset > 0:
                    c2_text = s[offset:c2_end]
                    if count_words(c2_text) == 2:
                        c2_len = len(c2_text)
                        for k in self.by_first_tok.get(fw, ()):
                            a, b, _, _, u_text, _ = self.entries[k]
                            if enforce_order and a < min_src_pos:
                                continue
                            if (
                                c2_len < len(u_text)
                                and u_text.startswith(c2_text)
                                and _is_word_boundary_match(u_text, 0, c2_len)
                            ):
                                nxt_o = n if c2_end == n else c2_end + 1
                                _record(nxt_o, c2_text, "partial", a, a + c2_len)
                        # Hỗ trợ đơn vị bắt đầu bằng ký hiệu trang trí/bullet liền chữ (vd. "▪️Đẹp da - ...")
                        for k in self._lookup_candidates(c2_text):
                            a, b, _, _, u_text, _ = self.entries[k]
                            if enforce_order and b <= min_src_pos:
                                continue
                            st_u = u_text.find(c2_text)
                            if (
                                0 < st_u <= 4
                                and not any(ch.isalnum() for ch in u_text[:st_u])
                                and (not enforce_order or a + st_u >= min_src_pos)
                                and st_u + c2_len < len(u_text)
                                and _is_word_boundary_match(u_text, st_u, st_u + c2_len)
                            ):
                                nxt_o = n if c2_end == n else c2_end + 1
                                _record(nxt_o, c2_text, "partial", a + st_u, a + st_u + c2_len)

            if p1 > offset:
                if p2 > p1 + 1:
                    p3 = s.find(" ", p2 + 1)
                    anchor = s[offset:] if p3 < 0 else s[offset:p3]
                    anchor_len = len(anchor)
                    cand_ids = self._lookup_candidates(anchor)
                    if cand_ids:
                        for k in cand_ids:
                            a, b, _, _, u_text, _ = self.entries[k]
                            if enforce_order and b <= min_src_pos:
                                continue
                            u_len = len(u_text)
                            if u_len < anchor_len:
                                continue
                            search_from = 0
                            while True:
                                start_in_u = u_text.find(anchor, search_from)
                                if start_in_u < 0:
                                    break
                                search_from = start_in_u + 1
                                idx_src = a + start_in_u
                                if enforce_order and idx_src < min_src_pos:
                                    continue
                                if not is_word_boundary_at(u_text, start_in_u):
                                    continue
                                max_possible = min(n - offset, u_len - start_in_u)
                                lcp = anchor_len
                                while (
                                    lcp < max_possible
                                    and s[offset + lcp] == u_text[start_in_u + lcp]
                                ):
                                    lcp += 1
                                valid_lens: list[int] = []
                                cur_end = offset + anchor_len
                                max_end = offset + lcp
                                while True:
                                    if cur_end <= max_end:
                                        k_len = cur_end - offset
                                        u_end = start_in_u + k_len
                                        if is_word_boundary_at(u_text, u_end):
                                            valid_lens.append(k_len)
                                    if cur_end >= max_end:
                                        break
                                    nxt_sp = s.find(" ", cur_end + 1, max_end)
                                    if nxt_sp < 0:
                                        if (
                                            max_end == n
                                            or s[max_end] == " "
                                            or s[max_end] in _ATTACH_PUNCT_HEAD
                                            or (s[max_end] == '"' and (max_end + 1 == n or not s[max_end + 1].isalnum()))
                                        ):
                                            cur_end = max_end
                                        else:
                                            break
                                    else:
                                        cur_end = nxt_sp
                                if not valid_lens:
                                    continue
                                chosen_lens = list(valid_lens[-_MAX_PARTIAL_STEPBACK:])
                                rem_to_unit_end = u_len - start_in_u
                                if rem_to_unit_end in valid_lens and rem_to_unit_end not in chosen_lens:
                                    chosen_lens.append(rem_to_unit_end)
                                for k_len in chosen_lens:
                                    cand_end_off = offset + k_len
                                    piece = s[offset:cand_end_off]
                                    if count_words(piece) < _MIN_GLUED_PARTIAL_WORDS:
                                        continue
                                    end_src = idx_src + k_len
                                    if idx_src == a and end_src == b:
                                        status = "ok"
                                    elif idx_src == a and _is_valid_sentence_end_in_source(
                                        self.source, end_src, piece
                                    ):
                                        status = "ok"
                                    elif idx_src > a and (
                                        end_src == b
                                        or _is_valid_sentence_end_in_source(self.source, end_src, piece)
                                    ):
                                        status = "lead_cut"
                                    else:
                                        status = "partial"
                                    if cand_end_off == n:
                                        next_off = n
                                    elif s[cand_end_off] == " ":
                                        next_off = cand_end_off + 1
                                    elif s[cand_end_off] in _ATTACH_PUNCT_HEAD or (
                                        s[cand_end_off] == '"'
                                        and (cand_end_off + 1 == n or not s[cand_end_off + 1].isalnum())
                                    ):
                                        next_off = cand_end_off
                                    else:
                                        continue
                                    _record(next_off, piece, status, idx_src, end_src)

        out.extend(best_exact.values())
        return out

    def _dp_decompose(
        self,
        s: str,
        start_pos: int,
        *,
        enforce_order: bool,
        allow_partial: bool,
    ) -> list[tuple[str, str, int, int]] | None:
        """Quy hoạch động không đệ quy phân rã đoạn dính câu/vế thành dãy trích đoạn gốc nguyên văn."""
        n = len(s)
        if enforce_order:
            best_key: dict[int, tuple[int, int]] = {0: (start_pos, 0)}
        else:
            best_key = {0: (0, 0)}
        parent: dict[int, tuple[int, tuple[str, str, int, int]]] = {}
        heap: list[int] = [0]
        visited: set[int] = set()

        while heap:
            offset = heapq.heappop(heap)
            if offset in visited:
                continue
            visited.add(offset)
            if offset == n:
                break
            cur_k = best_key[offset]
            min_src_pos = cur_k[0] if enforce_order else 0
            cur_pen = cur_k[1] if enforce_order else cur_k[0]
            cur_cnt = 0 if enforce_order else cur_k[1]

            for next_off, p_text, status, idx, end in self._iter_transitions(
                s,
                offset,
                min_src_pos,
                enforce_order=enforce_order,
                allow_partial=allow_partial,
            ):
                add_pen = 0 if status == "ok" else (1 if status == "lead_cut" else 2)
                if enforce_order:
                    cand_key = (end, cur_pen + add_pen)
                else:
                    cand_key = (cur_pen + add_pen, cur_cnt + 1)
                prev_k = best_key.get(next_off)
                if prev_k is None or cand_key < prev_k:
                    best_key[next_off] = cand_key
                    parent[next_off] = (offset, (p_text, status, idx, end))
                    heapq.heappush(heap, next_off)

        if n not in parent:
            return None
        pieces: list[tuple[str, str, int, int]] = []
        cur = n
        while cur > 0:
            prev_off, piece = parent[cur]
            pieces.append(piece)
            cur = prev_off
        pieces.reverse()
        return pieces if len(pieces) >= 2 else None

    def _find_piece_in_order(self, p_text: str, base_status: str, min_pos: int) -> tuple[int, int] | None:
        """Tìm vị trí xuất hiện sớm nhất >= min_pos của một mảnh đã phân rã (dùng cho Pass sai thứ tự)."""
        if base_status == "ok":
            fw = _first_space_token(p_text)
            best: tuple[int, int] | None = None
            for k in self.by_first_tok.get(fw, ()):
                a, b, _, _, u_text, _ = self.entries[k]
                if a < min_pos:
                    continue
                if u_text == p_text:
                    if best is None or b < best[1]:
                        best = (a, b)
                elif (
                    len(p_text) < len(u_text)
                    and u_text.startswith(p_text)
                    and u_text[len(p_text)] == " "
                    and _is_valid_sentence_end_in_source(self.source, a + len(p_text), p_text)
                ):
                    cand = (a, a + len(p_text))
                    if best is None or cand[1] < best[1]:
                        best = cand
            return best
        if base_status in ("lead_cut", "partial"):
            search_from = min_pos
            while True:
                idx = _find_word_boundary_in_source(self.source, p_text, search_from)
                if idx < 0:
                    return None
                end = idx + len(p_text)
                for a, b, _, _, _, _ in self.entries:
                    if a <= idx and end <= b:
                        return (idx, end)
                search_from = idx + 1
        return None

    def _strip_pinpoint_not_verbatim(
        self, s: str, start_pos: int
    ) -> list[tuple[str, str, int, int]] | None:
        """Khi câu dính chắc chắn có phần sửa/sai nguyên văn, bóc các đơn vị nguyên văn trọn vẹn ở hai đầu
        để chỉ đích danh đúng phần sai ở giữa thay vì báo chung cả đoạn dài."""
        n = len(s)
        left_pieces: list[tuple[str, str, int, int]] = []
        left_off = 0
        cur_pos = start_pos

        while left_off < n:
            fw = _first_space_token(s, left_off)
            best_left: tuple[int, int, str, int, int] | None = None  # (len, -a, u_text, a, b)
            for k in self.by_first_tok.get(fw, ()):
                a, b, _, _, u_text, u_words = self.entries[k]
                if u_words < 3 or a < cur_pos:
                    continue
                end_off = left_off + len(u_text)
                if end_off <= n and s.startswith(u_text, left_off) and (
                    end_off == n or s[end_off] == " "
                ):
                    cand = (len(u_text), -a, u_text, a, b)
                    if best_left is None or cand > best_left:
                        best_left = cand
            if best_left is None:
                break
            u_len, _, u_text, a, b = best_left
            left_pieces.append((u_text, "ok", a, b))
            left_off = n if left_off + u_len == n else left_off + u_len + 1
            cur_pos = b

        right_pieces: list[tuple[str, str, int, int]] = []
        right_end = n
        max_src_end = len(self.source) + 1

        while right_end > left_off:
            lw = _last_space_token(s, right_end)
            best_right: tuple[int, int, str, int, int] | None = None  # (len, a, u_text, a, b)
            for k in self.by_last_tok.get(lw, ()):
                a, b, _, _, u_text, u_words = self.entries[k]
                if u_words < 3 or a < cur_pos or b > max_src_end:
                    continue
                start_off = right_end - len(u_text)
                if start_off < left_off:
                    continue
                if s.startswith(u_text, start_off) and (
                    start_off == left_off or s[start_off - 1] == " "
                ):
                    cand = (len(u_text), a, u_text, a, b)
                    if best_right is None or cand > best_right:
                        best_right = cand
            if best_right is None:
                break
            u_len, _, u_text, a, b = best_right
            right_pieces.append((u_text, "ok", a, b))
            start_off = right_end - u_len
            right_end = left_off if start_off == left_off else start_off - 1
            max_src_end = a

        mid = s[left_off:right_end].strip() if left_off < right_end else ""
        if not mid or (not left_pieces and not right_pieces):
            return None
        right_pieces.reverse()
        return left_pieces + [(mid, "not_verbatim", -1, -1)] + right_pieces

    def decompose(self, s: str, pos: int) -> list[tuple[str, str, int, int]] | None:
        """Phân rã chuỗi bị ghép dính nhiều đơn vị/vế ý chính thành các mảnh nguyên văn hoặc lỗi cụ thể."""
        if not self.entries:
            return None
        # Pass 1: Đúng thứ tự, trọn đơn vị hoặc dừng tại dấu kết câu hợp lệ (nhanh nhất, chuẩn xác nhất)
        pieces = self._dp_decompose(s, pos, enforce_order=True, allow_partial=False)
        if pieces is not None:
            return pieces
        # Pass 2: Đúng thứ tự, cho phép trích lọc phần ý chính trong từng đơn vị (>= 3 từ, đúng ranh giới từ)
        pieces = self._dp_decompose(s, pos, enforce_order=True, allow_partial=True)
        if pieces is not None:
            return pieces
        # Pass 3: Nới thứ tự để bắt chính xác lỗi out_of_order khi đảo thứ tự các câu/vế dính liền
        relaxed = self._dp_decompose(s, pos, enforce_order=False, allow_partial=True)
        if relaxed is not None:
            resolved: list[tuple[str, str, int, int]] = []
            cur_pos = pos
            has_ooo = False
            for p_text, base_status, _, _ in relaxed:
                found = self._find_piece_in_order(p_text, base_status, cur_pos)
                if found is not None:
                    resolved.append((p_text, base_status, found[0], found[1]))
                    cur_pos = found[1]
                else:
                    resolved.append((p_text, "out_of_order", -1, -1))
                    has_ooo = True
            if has_ooo:
                return resolved
        # Pass 4: Chắc chắn có phần không nguyên văn -> bóc các đơn vị đúng ở hai đầu để chỉ đúng chỗ sai
        return self._strip_pinpoint_not_verbatim(s, pos)


def _collect_unit_ranges(
    spans: list[tuple[int, int, int, int]],
    idx: int,
    end: int,
    matched: set[tuple[int, int]],
    unit_ranges: dict[tuple[int, int], list[tuple[int, int]]],
) -> None:
    """Ghi nhận toàn bộ đơn vị và khoảng vị trí nguyên văn `[seg_a, seg_b)` đã khớp trong `source`."""
    for a, b, dn, uid in spans:
        if a < end and b > idx:
            matched.add((dn, uid))
            seg_a = max(idx, a)
            seg_b = min(end, b)
            if seg_a < seg_b:
                unit_ranges[(dn, uid)].append((seg_a, seg_b))


def _build_matched_excerpts(
    source: str,
    spans: list[tuple[int, int, int, int]],
    unit_ranges: dict[tuple[int, int], list[tuple[int, int]]],
) -> dict[int, dict[int, list[str]]]:
    """Chuyển bản đồ khoảng vị trí đã khớp thành `excerpts` cho các đơn vị chỉ được trích một phần."""
    unit_full = {(dn, uid): (a, b) for a, b, dn, uid in spans}
    excerpts: dict[int, dict[int, list[str]]] = {}
    for (dn, uid), raw_ranges in sorted(unit_ranges.items()):
        full = unit_full.get((dn, uid))
        if not full or not raw_ranges:
            continue
        a, b = full
        sorted_r = sorted(raw_ranges)
        merged: list[tuple[int, int]] = [sorted_r[0]]
        for sa, sb in sorted_r[1:]:
            pa, pb = merged[-1]
            if sa <= pb or source[pb:sa].strip() == "":
                merged[-1] = (pa, max(pb, sb))
            else:
                merged.append((sa, sb))
        if len(merged) == 1 and merged[0] == (a, b):
            continue
        clean_spans = [source[sa:sb] for sa, sb in merged if sa < sb]
        if clean_spans:
            excerpts.setdefault(dn, {})[uid] = clean_spans
    return excerpts


def _match_extract_to_source(
    data: dict,
    extract: str,
) -> tuple[
    list[dict],
    list[str],
    list[str],
    set[tuple[int, int]],
    dict[int, dict[int, list[str]]],
]:
    """Đối chiếu nguyên văn và thứ tự bản trích chọn với văn bản gốc; đồng thời suy diễn `excerpts` từng đơn vị."""
    source, spans = _source_index(data)
    starts = {s for s, _, _, _ in spans}
    ends = {t for _, t, _, _ in spans}
    unit_index: _UnitMatcherIndex | None = None
    pos = 0
    not_verbatim: list[str] = []
    out_of_order: list[str] = []
    extract_sentences: list[dict] = []
    matched: set[tuple[int, int]] = set()
    unit_ranges: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)

    for ln in lines_of(extract):
        for s in split_sentences(ln):
            s = norm(s)
            if not s:
                continue
            idx = _find_word_boundary_in_source(source, s, pos)
            if idx >= 0:
                end = idx + len(s)
                pos = end
                _collect_unit_ranges(spans, idx, end, matched, unit_ranges)
                at_valid_end = (end in ends) or _is_valid_sentence_end_in_source(source, end, s)
                if (idx in starts) and at_valid_end:
                    status = "ok"
                elif (idx not in starts) and at_valid_end:
                    status = "lead_cut"
                else:
                    status = "partial"
                extract_sentences.append({"text": s, "status": status})
            elif _find_word_boundary_in_source(source, s, 0) >= 0:
                out_of_order.append(s)
                extract_sentences.append({"text": s, "status": "out_of_order"})
            else:
                if unit_index is None:
                    unit_index = _UnitMatcherIndex(source, spans)
                pieces = unit_index.decompose(s, pos)
                if pieces:
                    for p_text, p_status, p_idx, p_end in pieces:
                        if p_status in ("ok", "lead_cut", "partial"):
                            pos = p_end
                            _collect_unit_ranges(spans, p_idx, p_end, matched, unit_ranges)
                        elif p_status == "out_of_order":
                            out_of_order.append(p_text)
                        else:
                            not_verbatim.append(p_text)
                        extract_sentences.append({"text": p_text, "status": p_status})
                else:
                    not_verbatim.append(s)
                    extract_sentences.append({"text": s, "status": "not_verbatim"})

    matched_excerpts = _build_matched_excerpts(source, spans, unit_ranges)
    return extract_sentences, not_verbatim, out_of_order, matched, matched_excerpts


def infer_excerpts_from_extract(
    data: dict,
    extract: str,
) -> tuple[dict[int, list[int]], dict[int, dict[int, list[str]]]]:
    """Suy diễn danh sách đơn vị đã khớp (`selections`) và phần trích lọc 1 phần (`excerpts`) từ văn bản trích chọn."""
    if not extract or not extract.strip():
        return {}, {}
    _, _, _, matched, matched_excerpts = _match_extract_to_source(data, extract)
    sel_map: dict[int, list[int]] = {}
    for dn, uid in sorted(matched):
        sel_map.setdefault(dn, []).append(uid)
    return sel_map, matched_excerpts


def _try_verify_known_excerpts(
    data: dict,
    extract: str,
    known_selections=None,
    known_excerpts=None,
) -> tuple[list[dict], set[tuple[int, int]], dict[int, dict[int, list[str]]]] | None:
    """Xác minh trực tiếp khi `extract` khớp 100% nguyên văn với kết quả `assemble_extract(data, sel, excerpts)`.

    Bảo đảm toán học: mọi `span` trong `known_excerpts` đều được `normalize_excerpts` kiểm tra nguyên văn 100%
    đúng ranh giới từ và đúng thứ tự gốc; nếu `extract` bị chỉnh sửa dù chỉ 1 ký tự khác bản ghép chuẩn thì
    hàm trả về `None` để chạy đầy đủ bộ kiểm tra `_match_extract_to_source`.
    """
    if not known_selections or not extract.strip():
        return None
    sel_clean, _ = normalize_selections(data, known_selections)
    if not any(sel_clean.values()):
        return None
    exc_clean, _ = normalize_excerpts(data, known_selections, excerpts=known_excerpts)
    rebuilt, _ = assemble_extract(data, sel_clean, excerpts=exc_clean)
    rebuilt_lines = [norm(ln) for ln in lines_of(rebuilt) if norm(ln)]
    extract_lines = [norm(ln) for ln in lines_of(extract) if norm(ln)]
    if rebuilt_lines != extract_lines:
        return None

    extract_sentences: list[dict] = []
    matched: set[tuple[int, int]] = set()
    matched_excerpts: dict[int, dict[int, list[str]]] = {}
    for d in data.get("docs") or ():
        dn = int(d["n"])
        ids = sel_clean.get(dn) or []
        if not ids:
            continue
        units_by_id = {int(u["id"]): norm(u["text"]) for u in (d.get("units") or ())}
        doc_exc = exc_clean.get(dn) or {}
        for uid in ids:
            u_norm = units_by_id.get(uid)
            if not u_norm:
                continue
            matched.add((dn, uid))
            if uid in doc_exc:
                sps = doc_exc[uid]
                matched_excerpts.setdefault(dn, {})[uid] = list(sps)
                for sp in sps:
                    is_lead_cut = len(sps) == 1 and u_norm.endswith(sp) and not u_norm.startswith(sp)
                    extract_sentences.append({"text": sp, "status": "lead_cut" if is_lead_cut else "partial"})
            else:
                extract_sentences.append({"text": u_norm, "status": "ok"})
    return extract_sentences, matched, matched_excerpts


def check_extract(
    data: dict,
    extract: str,
    cfg: dict,
    res: CheckResult,
    *,
    extract_selections=None,
    extract_excerpts=None,
) -> None:
    g, e = cfg["grading"], cfg["extract"]
    mode = cfg.get("word_count", {}).get("mode", "whitespace_alnum")
    total = data["budget"]["total_words"]
    n_ext = count_words(extract, mode)
    compress = n_ext / total if total else 0.0
    res.metrics.update(total_words=total, extract_words=n_ext, compress=round(compress, 4))
    if not extract.strip():
        res.add(ERROR, "extract_empty", "Bản trích chọn đang trống.", "extract")
        return
    b = data["budget"]
    lo, hi = b["extract_min"], b["extract_max"]
    mid = b["extract_target_mid"]
    t_lo = int(b.get("extract_target_low") or round(total * e["target_low"]))
    t_hi = int(b.get("extract_target_high") or round(total * e["target_high"]))
    t_lo_r = (t_lo / total) if total else float(e["target_low"])
    t_hi_r = (t_hi / total) if total else float(e["target_high"])
    t_mid_r = (mid / total) if total else float(e["target"])
    if compress > g["compress_max"]:
        res.add(
            ERROR,
            "compress_high",
            f"Bản trích chọn {n_ext} từ = {compress:.1%} bản gốc ({total} từ), vượt "
            f"{g['compress_max']:.0%}: cần bớt ít nhất {n_ext - hi} từ (nên bớt khoảng "
            f"{max(0, n_ext - mid)} từ để về ~{mid} từ / {t_mid_r:.0%}).",
            "extract",
        )
    elif compress < g["compress_min"]:
        res.add(
            ERROR,
            "compress_low",
            f"Bản trích chọn {n_ext} từ = {compress:.1%} bản gốc ({total} từ), dưới "
            f"{g['compress_min']:.0%}: cần thêm ít nhất {lo - n_ext} từ (nên thêm khoảng "
            f"{max(0, mid - n_ext)} từ để về ~{mid} từ / {t_mid_r:.0%}).",
            "extract",
        )
    elif n_ext < t_lo or n_ext > t_hi:
        delta = mid - n_ext
        how = f"thêm khoảng {delta} từ" if delta > 0 else f"bớt khoảng {-delta} từ"
        extra_hint = " (trích chọn quá dài dễ làm tụt Precision của ROUGE-2)" if n_ext > t_hi else ""
        res.add(
            WARNING,
            "compress_edge",
            f"Compress {compress:.3f} ({n_ext} từ) đạt ngưỡng cứng nhưng ngoài khoảng mục tiêu tối ưu ROUGE-2 "
            f"({t_lo}–{t_hi} từ, ~{t_lo_r:.0%}–{t_hi_r:.0%}){extra_hint}; nên {how} để về ~{mid} từ.",
            "extract",
        )

    # nguyên văn và đúng thứ tự (hỗ trợ cả trọn câu lẫn trích lọc phần ý chính trong câu, đúng ranh giới từ)
    verified = _try_verify_known_excerpts(
        data,
        extract,
        known_selections=extract_selections,
        known_excerpts=extract_excerpts,
    )
    if verified is not None:
        extract_sentences, matched, matched_excerpts = verified
        not_verbatim, out_of_order = [], []
    else:
        extract_sentences, not_verbatim, out_of_order, matched, matched_excerpts = _match_extract_to_source(
            data, extract
        )
    res.extract_sentences.extend(extract_sentences)
    for s in not_verbatim[:5]:
        res.add(
            ERROR,
            "not_verbatim",
            "Bản trích chọn có câu không phải nguyên văn bản gốc: “" + s[:90] + "…”",
            "extract",
        )
    for s in out_of_order[:5]:
        res.add(
            ERROR,
            "out_of_order",
            "Bản trích chọn sai thứ tự so với bản gốc: “" + s[:90] + "…”",
            "extract",
        )
    if len(not_verbatim) > 5 or len(out_of_order) > 5:
        res.add(ERROR, "more", "... còn nhiều câu khác cùng lỗi.", "extract")
    res.matched_units = [{"doc": dn, "id": uid} for dn, uid in sorted(matched)]
    res.matched_excerpts = {
        str(dn): {str(uid): sps for uid, sps in sorted(umap.items())}
        for dn, umap in sorted(matched_excerpts.items())
        if umap
    }
    missing_headings: list[str] = []
    for d in data["docs"]:
        dn = d["n"]
        doc_matched = {uid for mdn, uid in matched if mdn == dn}
        if not doc_matched:
            continue
        _, unit_ancestors, _ = detect_doc_section_headings(d.get("units") or [])
        if not unit_ancestors:
            continue
        units_by_id = {int(u["id"]): u["text"] for u in (d.get("units") or [])}
        missing_ids: set[int] = set()
        for uid in doc_matched:
            for anc in unit_ancestors.get(uid) or ():
                if anc not in doc_matched:
                    missing_ids.add(anc)
        for hid in sorted(missing_ids):
            htxt = units_by_id.get(hid, "").strip()
            if htxt:
                missing_headings.append(htxt)
    if missing_headings:
        preview = ", ".join(f"“{h[:60]}”" for h in missing_headings[:4])
        extra = f" (+{len(missing_headings) - 4} mục khác)" if len(missing_headings) > 4 else ""
        res.add(
            WARNING,
            "missing_section_heading",
            f"Bản trích chọn lấy nội dung của đề mục nhưng thiếu {len(missing_headings)} dòng đề mục: "
            f"{preview}{extra} (dễ gây nhảy số thứ tự hoặc lẫn nội dung giữa các mục).",
            "extract",
        )
    seq_gaps = find_extract_numbered_sequence_gaps(data, matched, max_words=hi)
    if seq_gaps:
        gap_counts: dict[str, int] = {}
        gap_order: list[str] = []
        for g_item in seq_gaps:
            doc_prefix = f"VB{g_item['doc']}: " if len(data["docs"]) > 1 else ""
            m_open = g_item.get("missing_opening") or []
            m_mid = g_item.get("missing_internal") or []
            m_tail = g_item.get("missing_trailing") or []
            parts_msg: list[str] = []
            if m_open:
                parts_msg.append(
                    f"bắt đầu từ mục {g_item['first_selected_label']} "
                    f"(bỏ sót mục mở đầu {', '.join(m_open[:5])})"
                )
            if m_mid:
                parts_msg.append(f"nhảy cóc bỏ sót mục {', '.join(m_mid[:5])}")
            if m_tail:
                tail_preview = ", ".join(m_tail[:6]) + ("..." if len(m_tail) > 6 else "")
                parts_msg.append(
                    f"dừng sớm ở {g_item.get('last_selected_label') or g_item['first_selected_label']} "
                    f"(bỏ sót các mục sau: {tail_preview})"
                )
            if parts_msg:
                desc = doc_prefix + " và ".join(parts_msg)
                if desc not in gap_counts:
                    gap_order.append(desc)
                    gap_counts[desc] = 1
                else:
                    gap_counts[desc] += 1
        gap_descs = [
            f"{d} (×{gap_counts[d]} chuỗi)" if gap_counts[d] > 1 else d
            for d in gap_order[:3]
        ]
        if gap_descs:
            res.add(
                WARNING,
                "numbered_sequence_gap",
                "Bản trích chọn bị đứt/thiếu thứ tự mục đánh số: "
                + "; ".join(gap_descs)
                + " (nên giữ đủ câu mở đầu hoặc trích lọc 1 phần `excerpts` ý cốt lõi của từng mục/khoản trong chuỗi).",
                "extract",
            )
    if len(data["docs"]) > 1:
        docs_hit = {dn for dn, _ in matched}
        missing = [d["n"] for d in data["docs"] if d["n"] not in docs_hit]
        if missing:
            res.add(
                WARNING,
                "doc_unrepresented",
                f"Đa văn bản: văn bản {missing} không có câu nào trong bản trích chọn.",
                "extract",
            )

    ocr_noise_hits = find_ocr_glued_noise(extract, max_items=6)
    if ocr_noise_hits:
        preview = ", ".join(f"“{tok}”" for tok in ocr_noise_hits[:5])
        extra = " (+khác)" if len(ocr_noise_hits) > 5 else ""
        res.add(
            WARNING,
            "ocr_glued_noise",
            f"Bản trích chọn nghi còn dính nhiễu số trang/chú thích/tiêu đề OCR: {preview}{extra}. "
            "Nên dùng Chọn 1 phần (`excerpts`) tách đoạn nguyên văn bỏ phần nhiễu ở đầu/giữa/cuối câu để làm sạch.",
            "extract",
        )

    # Cảnh báo nhẹ khi câu trích 1 phần cắt bỏ vế phụ nhưng bỏ quên dấu kết câu ngay trước câu viết Hoa kế tiếp trên cùng dòng
    if matched_excerpts and not not_verbatim:
        from ..units.core import _is_excerpt_heading_like, _TRAILING_FOOTNOTE_BAR_RE, join_excerpt_spans

        missing_period_samples: list[str] = []
        for d in data.get("docs") or ():
            dn = int(d["n"])
            doc_exc = matched_excerpts.get(dn) or {}
            if not doc_exc:
                continue
            doc_matched_ids = sorted(uid for mdn, uid in matched if mdn == dn)
            units_by_id = {int(u["id"]): u for u in (d.get("units") or ())}
            for idx_u, uid in enumerate(doc_matched_ids):
                if uid not in doc_exc or idx_u + 1 >= len(doc_matched_ids):
                    continue
                cur_u = units_by_id.get(uid)
                nxt_u = units_by_id.get(doc_matched_ids[idx_u + 1])
                if not cur_u or not nxt_u or cur_u.get("para") != nxt_u.get("para"):
                    continue
                u_norm = norm(cur_u.get("text"))
                orig_clean = _TRAILING_FOOTNOTE_BAR_RE.sub("", u_norm).strip()
                if not orig_clean or orig_clean[-1] not in ".!?":
                    continue
                joined = join_excerpt_spans(doc_exc[uid])
                if not joined or joined[-1] in ".!?…:;":
                    continue
                if len(joined) >= 2 and joined[-1] in '”’"' and joined[-2] in ".!?…":
                    continue
                pos_last = u_norm.find(norm(doc_exc[uid][-1]))
                rest = u_norm[pos_last + len(norm(doc_exc[uid][-1])):] if pos_last >= 0 else ""
                if _is_excerpt_heading_like(joined, rest):
                    continue
                nxt_spans = doc_exc.get(int(nxt_u["id"]))
                nxt_txt = join_excerpt_spans(nxt_spans) if nxt_spans else norm(nxt_u.get("text"))
                if nxt_txt and nxt_txt[0].isupper():
                    tail_words = " ".join(joined.split()[-5:])
                    head_words = " ".join(nxt_txt.split()[:4])
                    missing_period_samples.append(f"“…{tail_words} {head_words}…”")
                    if len(missing_period_samples) >= 3:
                        break
            if len(missing_period_samples) >= 3:
                break
        if missing_period_samples:
            res.add(
                WARNING,
                "missing_excerpt_period",
                "Bản trích chọn có câu trích 1 phần thiếu dấu kết câu trước câu kế tiếp: "
                + ", ".join(missing_period_samples)
                + ". Nên chọn thêm dấu chấm cuối câu trong `Chọn 1 phần` (hệ thống tự ghép sát không thừa dấu cách).",
                "extract",
            )

    # Ước lượng ROUGE-2 (ngưỡng > 33.00%)
    r2_min = float(g.get("rouge2_min", 0.33)) * 100.0
    r2_est = estimate_rouge2(data, extract)
    res.metrics["rouge2_est"] = r2_est
    if r2_est < r2_min:
        ai_sane = has_sane_ai_extract(data)
        in_target_band = (
            g["compress_min"] <= compress <= g["compress_max"]
            and t_lo <= n_ext <= t_hi
        )
        # BUG-153: Khi file không có gợi ý ai_extract hợp lệ (chỉ đối chiếu pseudo-reference tự động),
        # bản trích chọn đã nằm gọn trong khung mục tiêu [t_lo, t_hi] và vẫn bám chủ đề ở vùng biên
        # (>= 18%) -> gắn WARNING để không chặn oan G-Eval và nút Duyệt/Xuất.
        # Vẫn giữ ERROR cứng nếu trích chọn phình vượt trần / quá ngắn, có ai_extract chuẩn, hoặc < 18%.
        r2_level = (
            WARNING
            if (not ai_sane and in_target_band and r2_est >= _ROUGE2_PSEUDO_HARD_FLOOR)
            else ERROR
        )
        if n_ext > t_hi:
            r2_hint = (
                f"bản trích chọn đang khá dài ({n_ext} từ = {compress:.1%}, vượt mục tiêu {t_hi} từ) "
                f"làm loãng Precision của ROUGE-2 F1. Hãy BỚT các câu/vế phụ để cô đọng về khoảng "
                f"{t_lo}–{t_hi} từ (lý tưởng ~{mid} từ), ưu tiên giữ câu mở đầu/luận đề và sự kiện cốt lõi."
            )
        elif n_ext < t_lo:
            r2_hint = (
                f"bản trích chọn còn hơi ngắn ({n_ext} từ < mục tiêu {t_lo} từ). "
                f"Hãy CHỌN THÊM các câu nêu luận đề, sự kiện chính để về khoảng {t_lo}–{t_hi} từ."
            )
        elif r2_level == WARNING:
            r2_hint = (
                f"file gốc không có gợi ý tham chiếu hợp lệ nên đây chỉ là ước lượng tự động "
                f"(độ dài {n_ext} từ đã nằm trong khung mục tiêu {t_lo}–{t_hi} từ). "
                f"Hãy kiểm tra nhanh xem bản trích chọn đã phủ đủ các ý chính trước khi duyệt."
            )
        else:
            r2_hint = (
                f"bản trích chọn chưa bám đủ các câu/cụm từ trọng tâm nhất. "
                f"Hãy ưu tiên câu mở đầu, luận đề và sự kiện cốt lõi trong khoảng {t_lo}–{t_hi} từ."
            )
        res.add(
            r2_level,
            "rouge2_low",
            f"ROUGE-2 ước lượng = {r2_est:.2f}% < ngưỡng {r2_min:.2f}%: {r2_hint}",
            "extract",
        )
