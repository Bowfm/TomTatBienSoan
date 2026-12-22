"""Kiểm tra cơ học bản biên soạn: tỷ lệ độ dài, phong cách, số liệu, BARTScore, G-Eval."""
from __future__ import annotations

import re

from ..textutil import (
    bigrams,
    count_words,
    find_excessive_critical_framing,
    find_foreign_latin_words,
    find_foreign_script_chars,
    find_improper_abbreviations,
    find_literal_escapes,
    lines_of,
    nfc,
    unescape_escaped_newlines,
)
from ..units import EXTRACT_MARK_CLOSE, EXTRACT_MARK_OPEN, abstract_targets
from .core import ERROR, INFO, WARNING, CheckResult, is_heading_like
from .scoring import estimate_bartscore, estimate_geval_heuristic

BULLET_RE = re.compile(r"^\s*([-•*–—+·▪●○■►✓]|\d+[.)/]|[a-zA-Zđ][.)])\s+")
NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
DEC_POINT_RE = re.compile(r"(?<![\d.,])\d+\.\d{1,2}(?!\d|\.\d)")
NO_BULLET_STYLES = ("sinh hoạt hằng ngày", "báo chí - công luận", "chính luận")

# Cụm từ dẫn dắt nối đoạn cấm dùng trong biên soạn đa văn bản (mỗi bài là độc lập)
FORBIDDEN_TRANSITIONS_RE = re.compile(
    r"^(?:"
    r"(?:Trong|Ở|Tại)\s+(?:một\s+)?(?:chia sẻ|bài viết|bài đăng|văn bản|nội dung|trường hợp|nghiên cứu|thông tin|câu chuyện)\s+khác,?\s*"
    r"|(?:Một\s+)?(?:chia sẻ|bài viết|bài đăng)\s+khác(?:\s+(?:cho biết|cho rằng|nêu rõ|chia sẻ|nhấn mạnh)),?\s*"
    r"|(?:Theo\s+(?:một\s+)?(?:chia sẻ|bài viết|bài đăng)\s+khác,?\s*)"
    r"|(?:Bên cạnh đó|Mặt khác|Ngoài ra|Đồng thời|Mặt khác nữa|Song song đó|Tiếp theo|Cùng với đó|Ở một khía cạnh khác),?\s*"
    r"|(?:Đối với|Về phía)\s+(?:văn bản|bài viết|nội dung)\s+(?:thứ\s+\w+|\d+|này|kia),?\s*"
    r"|(?:Văn bản|Văn bản số|Bài|Bài số)\s+\d+\s*[:–-]\s*"
    r"|(?:Trong khi đó),?\s*"
    r")",
    re.IGNORECASE | re.UNICODE,
)


def _is_standalone_heading_block(block: str) -> bool:
    """True nếu khối chỉ gồm 1 dòng tiêu đề độc lập (không phải bullet/đoạn thân bài)."""
    return bool(block and "\n" not in block and is_heading_like(block) and not BULLET_RE.match(block))


def _heal_multi_doc_heading_blocks(blocks: list[str], n_docs: int) -> list[str]:
    """Khi AI chèn dòng trống ngay sau tiêu đề của từng văn bản (vd Tiêu đề 1\\n\\nThân 1\\n\\nTiêu đề 2\\n\\nThân 2),
    tự ghép cặp (Tiêu đề, Thân) bằng xuống dòng đơn `\\n` mà vẫn giữ nguyên 1 tiêu đề chung duy nhất ở đầu bài."""
    if n_docs <= 1 or len(blocks) <= n_docs:
        return blocks
    heading_positions = [
        i for i in range(len(blocks) - 1)
        if _is_standalone_heading_block(blocks[i]) and not _is_standalone_heading_block(blocks[i + 1])
    ]
    if not heading_positions:
        return blocks
    # Giữ nguyên cấu trúc 1 tiêu đề chung duy nhất ở đầu + đúng N khối văn bản (len == n_docs + 1)
    if len(blocks) == n_docs + 1 and heading_positions == [0]:
        return blocks
    merged: list[str] = []
    i = 0
    while i < len(blocks):
        if (
            i < len(blocks) - 1
            and _is_standalone_heading_block(blocks[i])
            and not _is_standalone_heading_block(blocks[i + 1])
        ):
            merged.append(f"{blocks[i]}\n{blocks[i + 1]}")
            i += 2
        else:
            merged.append(blocks[i])
            i += 1
    return merged if len(merged) >= n_docs else blocks


def _strip_leading_transition(text: str) -> str:
    cleaned = FORBIDDEN_TRANSITIONS_RE.sub("", text).strip()
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def clean_multi_doc_abstract(
    abstract: str,
    n_docs: int = 1,
    preserve_source: str | None = None,
) -> str:
    """Chuẩn hóa bản biên soạn đa văn bản:
    1. Chuyển chuỗi `\\n` viết thô (nếu LLM double-escape) thành xuống dòng thực sự.
    2. Nếu bản nháp đã dùng dòng trống (`\\n\\n`) để phân tách giữa các văn bản, BẢO TOÀN xuống dòng đơn (`\\n`)
       bên trong từng văn bản (tránh phá vỡ 2 văn bản thành 4 khối rời hoặc tách rời tiêu đề/bullet khỏi thân đoạn),
       đồng thời tự ghép cặp `Tiêu đề\\n\\nThân bài` của từng văn bản nếu bị dư khối.
    3. Nếu chưa có dòng trống phân cách (`\\n\\n`), nâng cấp xuống dòng thành `\\n\\n` giữa các đoạn.
    4. Loại bỏ câu nối/từ dẫn dắt giữa các văn bản và viết hoa trực tiếp nội dung văn bản.
    """
    normalized = unescape_escaped_newlines(abstract, preserve_source=preserve_source)
    if not normalized:
        return ""
    if n_docs > 1:
        has_blank_sep = bool(re.search(r"\n[ \t]*\n", normalized))
        if has_blank_sep:
            raw_blocks = [b.strip() for b in re.split(r"\n(?:[ \t]*\n)+", normalized) if b.strip()]
            cleaned_blocks: list[str] = []
            for blk in raw_blocks:
                lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
                if not lines:
                    continue
                first = _strip_leading_transition(lines[0])
                if first:
                    lines[0] = first
                else:
                    lines = lines[1:]
                    if lines:
                        lines[0] = _strip_leading_transition(lines[0]) or lines[0]
                if lines:
                    cleaned_blocks.append("\n".join(lines))
            if not cleaned_blocks:
                return ""
            cleaned_blocks = _heal_multi_doc_heading_blocks(cleaned_blocks, n_docs)
            return "\n\n".join(cleaned_blocks)
        paras = [p.strip() for p in re.split(r"\n+", normalized) if p.strip()]
        if not paras:
            return ""
        cleaned_paras: list[str] = []
        for p in paras:
            cleaned = _strip_leading_transition(p)
            if cleaned:
                cleaned_paras.append(cleaned)
        return "\n\n".join(cleaned_paras)
    paras = [p.strip() for p in re.split(r"\n+", normalized) if p.strip()]
    if not paras:
        return ""
    return "\n".join(paras)


def _strip_prompt_extract_markers(text: str, preserve_source: str | None = None) -> str:
    """Gỡ dấu đánh dấu trích chọn `【`/`】` nếu LLM vô tình chép từ prompt ra bản biên soạn."""
    if not text:
        return text
    src = preserve_source or ""
    out = text
    if EXTRACT_MARK_OPEN not in src:
        out = out.replace(EXTRACT_MARK_OPEN, "")
    if EXTRACT_MARK_CLOSE not in src:
        out = out.replace(EXTRACT_MARK_CLOSE, "")
    return out


def clean_abstract_text(
    abstract: str,
    n_docs: int = 1,
    preserve_source: str | None = None,
) -> str:
    """Chuẩn hóa văn bản biên soạn từ LLM cho cả đơn văn bản lẫn đa văn bản."""
    cleaned_input = _strip_prompt_extract_markers(abstract, preserve_source=preserve_source)
    if n_docs > 1:
        return clean_multi_doc_abstract(cleaned_input, n_docs=n_docs, preserve_source=preserve_source)
    return unescape_escaped_newlines(cleaned_input, preserve_source=preserve_source)


def check_length(n_ext: int, n_abs: int, cfg: dict, res: CheckResult) -> None:
    a, g = cfg["abstract"], cfg["grading"]
    lim = a["ratio_limit"]
    t = abstract_targets(n_ext, cfg)
    res.metrics["abstract_targets"] = t
    if not (n_ext and n_abs):
        return
    r = n_abs / n_ext
    edit = 1 - (n_abs / n_ext if n_abs < n_ext else n_ext / n_abs)
    res.metrics.update(direction="shorter", ratio=round(r, 4), ratio_name="B/T", edit=round(edit, 4))
    if r > lim:
        hint = (f"cần cắt ít nhất {n_abs - t['short_max']} từ (tối đa {t['short_max']} từ, "
                f"nên {t['short_low']}-{t['short_high']} từ)")
        res.add(ERROR, "ratio",
                f"Bản biên soạn {n_abs} từ = {r:.1%} bản trích chọn ({n_ext} từ), vượt "
                f"{lim:.0%}: {hint}.")
    if r < a["too_short_warn"]:
        res.add(WARNING, "too_short",
                f"Bản biên soạn chỉ bằng {r:.0%} bản trích chọn - quá ngắn, dễ mất ý chính "
                f"(nên {t['short_low']}-{t['short_high']} từ).")
    if res.metrics.get("edit", 1) < g["edit_min"]:
        res.add(ERROR, "edit", f"Edit = {res.metrics['edit']:.3f} < {g['edit_min']}.")


def check_abstract(data: dict, style: str, extract: str, abstract: str, cfg: dict,
                   res: CheckResult) -> None:
    mode = cfg.get("word_count", {}).get("mode", "whitespace_alnum")
    n_ext = count_words(extract, mode)
    n_abs = count_words(abstract, mode)
    res.metrics["abstract_words"] = n_abs
    if not abstract.strip():
        res.add(ERROR, "abstract_empty", "Bản biên soạn đang trống.")
        res.metrics["abstract_targets"] = abstract_targets(n_ext, cfg)
        return
    check_length(n_ext, n_abs, cfg, res)

    src_plain = nfc(" ".join(u["text"] for d in data["docs"] for u in d["units"]))
    abs_n = nfc(abstract)
    bad_escapes = find_literal_escapes(abs_n, preserve_source=src_plain)
    if bad_escapes:
        samples = ", ".join(bad_escapes[:3])
        res.add(
            ERROR,
            "literal_escape",
            f"Bản biên soạn chứa ký tự xuống dòng/mã thoát hoặc thực thể HTML viết thô ({samples}); "
            "hãy thay bằng ký tự hoặc xuống dòng thực sự (Enter).",
            "abstract",
        )

    foreign_hits = find_foreign_script_chars(abs_n, preserve_source=src_plain)
    if foreign_hits:
        samples = "; ".join(foreign_hits[:5])
        res.add(
            ERROR,
            "foreign_script",
            f"Bản biên soạn chứa ký tự ngoại lai không có trong văn bản gốc ({samples}); "
            "bắt buộc viết hoàn toàn bằng tiếng Việt (chữ Quốc ngữ Latin) đúng với thuật ngữ của bản gốc.",
            "abstract",
        )

    foreign_word_hits = find_foreign_latin_words(abs_n, preserve_source=src_plain)
    if foreign_word_hits:
        samples = "; ".join(foreign_word_hits[:5])
        res.add(
            ERROR,
            "foreign_word",
            f"Bản biên soạn trộn từ tiếng Anh hoặc viết song ngữ không có trong văn bản gốc ({samples}); "
            "tuyệt đối không chêm từ tiếng Anh hay viết kiểu `Anh/Việt`, `Anh (Việt)` — hãy viết thuần tiếng Việt chuẩn đúng như bản gốc.",
            "abstract",
        )

    abbrev_hits = find_improper_abbreviations(abs_n, preserve_source=src_plain)
    if abbrev_hits:
        samples = "; ".join(abbrev_hits[:5])
        res.add(
            ERROR,
            "improper_abbreviation",
            f"Bản biên soạn còn chứa từ viết tắt tùy tiện hoặc chưa viết đầy đủ ({samples}); "
            "hãy viết đầy đủ bằng tiếng Việt chuẩn mực (kể cả khi văn bản gốc viết tắt) và tuyệt đối không tự ý viết tắt.",
            "abstract",
        )

    crit_res = find_excessive_critical_framing(abs_n, preserve_source=src_plain)
    if crit_res["excessive"]:
        parts_msg: list[str] = []
        if crit_res["total_added"] > int(crit_res.get("max_allowed", 2)):
            sample_phrases = ", ".join(dict.fromkeys(crit_res["added_hits"][:6]))
            parts_msg.append(
                f"chèn lặp {crit_res['total_added']} lần cụm từ phê phán ngoài văn bản gốc ({sample_phrases})"
            )
        if crit_res["title_hits"]:
            t_phrases = ", ".join(dict.fromkeys(crit_res["title_hits"][:3]))
            parts_msg.append(f"đặt từ phê phán nặng ngay ở dòng tiêu đề ({t_phrases})")
        res.add(
            WARNING,
            "excessive_critical_framing",
            "Bản biên soạn " + " và ".join(parts_msg) + " — nguy cơ tụt điểm G-Eval (tính nhất quán/trôi chảy) "
            "và BARTScore. Nếu là bài phản động nhắm trực tiếp vào Đảng/Nhà nước Việt Nam, chỉ nên định khung phê phán "
            "cô đọng 1–2 lần (tập trung ở câu mở đầu/điểm cốt lõi, không đặt ở tiêu đề); các câu sau giữ ngôi thứ ba "
            "sát nguồn ('tác giả cáo buộc', 'bài viết cho rằng', 'theo tác giả'...) kèm ngoặc kép cho cụm từ quy chụp. "
            "Nếu không phải bài chống phá trực tiếp Đảng/Nhà nước Việt Nam thì chỉ trình bày trung lập, thận trọng.",
            "abstract",
        )

    a_lines = lines_of(abstract)
    # markdown không hợp lệ trong ô Word
    md = [ln for ln in a_lines if re.match(r"^\s*#{1,6}\s", ln) or "**" in ln or "__" in ln]
    if md:
        res.add(ERROR, "markdown",
                f"Có ký hiệu markdown (#, **) không hợp lệ trong ô Word: “{md[0].strip()[:60]}”.")
    bullets = [ln for ln in a_lines if BULLET_RE.match(ln)]
    if style in NO_BULLET_STYLES and bullets:
        res.add(ERROR, "bullet",
                f"Phong cách '{style}' không được dùng bullet/gạch đầu dòng/đánh số đầu dòng "
                f"({len(bullets)} dòng, ví dụ: “{bullets[0].strip()[:60]}”).")
    if style == "báo chí - công luận":
        colon = [ln for ln in a_lines if ln.rstrip().endswith(":")]
        if colon:
            res.add(ERROR, "colon_newline",
                    f"Báo chí: có dòng kết thúc bằng dấu hai chấm rồi xuống dòng (“{colon[0].strip()[:60]}”).")
    heads = [ln for ln in a_lines if is_heading_like(ln) and not BULLET_RE.match(ln)]
    if style == "sinh hoạt hằng ngày" and heads:
        res.add(ERROR, "heading",
                f"Sinh hoạt hằng ngày: không dùng tiêu đề; dòng sau trông như tiêu đề: “{heads[0].strip()[:60]}”.")
    if style == "chính luận" and len(a_lines) > 2 and not re.search(r"\bMột là\b", abstract):
        res.add(INFO, "chinh_luan_list",
                "Chính luận: chưa có mẫu “Một là..., Hai là...”. Nếu bản gốc nêu nhiều chủ trương/"
                "nhiệm vụ thì nên dùng mẫu này.")
    if style != "sinh hoạt hằng ngày" and len(data["docs"]) > 1 and not heads:
        res.add(INFO, "multi_heading", "Đa văn bản: nên có tiêu đề để văn bản mạch lạc.")

    # Đa văn bản: giữa các đoạn tóm tắt của từng văn bản phải để trống 1 dòng, đúng số khối = số văn bản gốc, không dùng từ nối dẫn dắt
    n_docs = len(data.get("docs", []))
    if n_docs > 1:
        non_empty_paras = [ln.strip() for ln in abstract.split("\n") if ln.strip()]
        has_blank_sep = bool(re.search(r"\n[ \t]*\n", abstract))
        if len(non_empty_paras) > 1 and not has_blank_sep:
            res.add(
                WARNING,
                "multi_doc_no_blank_line",
                "Đa văn bản: giữa các đoạn tóm tắt của từng văn bản cần để trống 1 dòng (dòng trắng phân cách) "
                "để các bài độc lập nhau.",
                "abstract",
            )
        blocks = [b.strip() for b in re.split(r"\n(?:[ \t]*\n)+", abstract.strip()) if b.strip()]
        shared_top_heading = (
            len(blocks) == n_docs + 1
            and _is_standalone_heading_block(blocks[0])
            and not _is_standalone_heading_block(blocks[1])
        )
        if has_blank_sep and len(blocks) != n_docs and not shared_top_heading:
            if len(blocks) > n_docs:
                res.add(
                    WARNING,
                    "multi_doc_block_mismatch",
                    f"Đa văn bản gồm {n_docs} văn bản gốc nhưng bản biên soạn đang bị tách thành {len(blocks)} khối rời "
                    f"bằng dòng trống; hãy gom lại thành đúng {n_docs} khối tương ứng {n_docs} văn bản gốc "
                    "(bên trong cùng một văn bản chỉ dùng xuống dòng đơn, không chèn dòng trống).",
                    "abstract",
                )
            else:
                res.add(
                    WARNING,
                    "multi_doc_block_mismatch",
                    f"Đa văn bản gồm {n_docs} văn bản gốc nhưng bản biên soạn chỉ có {len(blocks)} khối phân cách "
                    f"bằng dòng trống; cần tách đủ {n_docs} khối độc lập tương ứng {n_docs} văn bản gốc.",
                    "abstract",
                )
        elif not has_blank_sep and len(non_empty_paras) == 1:
            res.add(
                WARNING,
                "multi_doc_block_mismatch",
                f"Đa văn bản gồm {n_docs} văn bản gốc nhưng bản biên soạn đang viết dồn thành 1 đoạn duy nhất; "
                f"cần tách thành {n_docs} khối độc lập cách nhau 1 dòng trống.",
                "abstract",
            )
        transition_targets = (
            [b.split("\n", 1)[0].strip() for b in blocks] if has_blank_sep else non_empty_paras
        )
        for idx, p in enumerate(transition_targets):
            m = FORBIDDEN_TRANSITIONS_RE.match(p)
            if m:
                lead = m.group(0).strip()
                res.add(
                    ERROR,
                    "multi_doc_transition",
                    f"Đa văn bản: đoạn {idx + 1} có cụm từ dẫn dắt “{lead}”. "
                    "Mỗi bài ở file đa văn bản là độc lập, không thêm câu nối dẫn dắt mà đâm thẳng vào tóm tắt nội dung.",
                    "abstract",
                )

    # chính tả / định dạng cơ học
    if re.search(r"[ \t]{2,}", abstract):
        res.add(WARNING, "double_space", "Bản biên soạn có khoảng trắng kép.")
    if re.search(r"\s[,.;:!?](?!\.)", abstract):
        res.add(WARNING, "space_before_punct", "Bản biên soạn có khoảng trắng trước dấu câu.")
    if abstract.count("(") != abstract.count(")"):
        res.add(WARNING, "paren", "Ngoặc đơn không cân bằng trong bản biên soạn.")
    if (abstract.count('"') % 2) or (abstract.count("“") != abstract.count("”")):
        res.add(WARNING, "quotes", "Dấu ngoặc kép không cân bằng trong bản biên soạn.")

    decs = DEC_POINT_RE.findall(abs_n)
    hard = [x for x in decs if x.replace(".", ",") in src_plain and x not in src_plain]
    soft = [x for x in decs if x not in hard and x not in src_plain]
    if hard:
        res.add(ERROR, "decimal_point",
                "Viết dấu chấm thập phân trong khi bản gốc dùng dấu phẩy: "
                + ", ".join(f"{x} (gốc: {x.replace('.', ',')})" for x in hard[:8]) + ".")
    if soft:
        res.add(WARNING, "decimal_point_suspect",
                "Có thể đã viết dấu phẩy thập phân thành dấu chấm: " + ", ".join(soft[:8])
                + " (bỏ qua nếu là số phiên bản hay mã số).")
    nums = {m.rstrip(".,") for m in NUM_RE.findall(abs_n)}
    missing = sorted(x for x in nums if x not in src_plain and x not in hard)
    if missing:
        res.add(WARNING, "number_missing",
                "Số liệu trong bản biên soạn không có trong bản gốc (làm tròn, đổi dạng hoặc bịa?): "
                + ", ".join(missing[:15]) + ".")

    src_bi = set(bigrams(src_plain))
    ab_bi = bigrams(abstract)
    if ab_bi:
        cover = sum(1 for b in ab_bi if b in src_bi) / len(ab_bi)
        res.metrics["coverage"] = round(cover, 3)
        if cover < cfg["abstract"]["coverage_warn"]:
            res.add(WARNING, "low_coverage",
                    f"Bản biên soạn khá xa từ ngữ bản gốc (độ bám {cover:.2f}); nguy cơ BARTScore thấp. "
                    "Hãy dùng lại thuật ngữ và cụm từ của bản gốc ở chỗ không cần đổi.")

    # Ước lượng BARTScore (ngưỡng >= -2.56)
    bart_min = float(cfg["grading"].get("bartscore_min", -2.56))
    bart_est = estimate_bartscore(src_plain, extract, abstract, missing_nums=len(missing))
    res.metrics["bartscore_est"] = bart_est
    if bart_est < bart_min:
        res.add(
            ERROR,
            "bartscore_low",
            f"BARTScore ước lượng = {bart_est:.2f} < ngưỡng {bart_min:.2f}: từ ngữ bản biên soạn đang xa bản gốc. "
            "Cần giữ nguyên các thuật ngữ, cụm từ cốt lõi của văn bản gốc và bản trích chọn, không thay từ đồng nghĩa tùy tiện.",
            "abstract",
        )

    # Ước lượng G-Eval (ngưỡng >= 4.25)
    geval_min = float(cfg["grading"].get("geval_min", 4.25))
    geval_est = estimate_geval_heuristic(res, bart_est, res.metrics.get("rouge2_est", 40.0))
    res.metrics["geval_est"] = geval_est
    if geval_est < geval_min:
        res.add(
            ERROR,
            "geval_low",
            f"G-Eval ước lượng = {geval_est:.2f} < ngưỡng {geval_min:.2f}: cần khắc phục các lỗi định dạng/độ dài/độ bám bản gốc để nâng điểm G-Eval.",
            "abstract",
        )
