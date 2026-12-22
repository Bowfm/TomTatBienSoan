"""Kiểm thử gói `tomtat.eval_opt` (Giai đoạn 1: trích xuất đặc trưng, kho SQLite, nhập .docx + Excel,
đồng bộ verified_pass và nâng cấp truy xuất đa chiều trong `tomtat.memory`)."""
from __future__ import annotations

import argparse
from pathlib import Path

import openpyxl
import pytest

from tomtat.config import load_config
from tomtat.eval_opt import (
    EVAL_STATUS_FAIL,
    EVAL_STATUS_PASS,
    EVAL_STATUS_UNGRADED,
    build_corpus_analysis,
    extract_sample_features,
    get_eval_corpus_summary,
    get_paired_improvements,
    import_graded_corpus,
    length_bucket,
    load_eval_samples,
    read_excel_grading_report,
    render_corpus_analysis_markdown,
    truncate_on_sentence_boundary,
)
from tomtat.memory import (
    format_label_memory,
    format_style_memory,
    get_memory_compact_stats,
    get_memory_summary,
    load_memory,
    record_approved_sample,
)
from tomtat.units import inspect_docx


def _make_excel_report(path: Path, don_rows: list[tuple], *, da_rows: list[tuple] | None = None, loi_rows: list[str] | None = None) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ĐƠN"
    headers = [
        "stem", "eval", "p", "compress", "rouge", "edit",
        "bartscore", "geval", "failed_metrics", "bartscore_hint",
    ]
    ws.append(headers)
    for r in don_rows:
        ws.append(list(r))
    if da_rows:
        ws_da = wb.create_sheet("ĐA")
        ws_da.append(headers)
        for r in da_rows:
            ws_da.append(list(r))
    if loi_rows:
        ws_loi = wb.create_sheet("LỖI")
        for msg in loi_rows:
            ws_loi.append([msg])
    wb.save(str(path))
    return path


def _make_completed_docx(
    make_docx,
    path: Path,
    *,
    query: str,
    docs: list[str],
    ai_extract: str,
    ai_abstract: str,
    style: str,
    extract: str,
    abstract: str,
) -> Path:
    rows = [query, *docs, ai_extract, ai_abstract, style, extract, abstract]
    return make_docx(path, rows)


def test_truncate_on_sentence_boundary_preserves_full_sentences():
    s1 = "Câu thứ nhất trình bày mục tiêu nghiên cứu của dự án."
    s2 = "Câu thứ hai mô tả phương pháp đo đạc dữ liệu thực nghiệm."
    s3 = "Câu thứ ba tổng kết các kết quả quan trọng đạt được trong năm."
    full = f"{s1} {s2} {s3}"

    assert truncate_on_sentence_boundary(full, 500) == full

    cut = truncate_on_sentence_boundary(full, len(s1) + len(s2) + 12)
    assert cut == f"{s1} {s2}"
    assert cut.endswith(".")

    # Không bao giờ cắt cụt giữa từ khi 1 câu quá dài không có dấu chấm
    run_on = " ".join(f"tu_{i}" for i in range(60))
    cut_run = truncate_on_sentence_boundary(run_on, 80)
    assert len(cut_run) <= 80
    assert not cut_run.endswith("tu_")
    assert all(tok in run_on.split() for tok in cut_run.split())


def test_extract_sample_features_and_excel_multisheet(tmp_path, make_docx):
    cfg = load_config()
    doc_body = (
        "Nghiên cứu mới về chuyển hóa năng lượng tế bào cho thấy vai trò quyết định của ty thể. "
        "Các nhà khoa học đã theo dõi 120 mẫu sinh học trong suốt 6 tháng liên tục tại phòng thí nghiệm. "
        "Kết quả phân tích khẳng định chế độ ngủ sâu làm tăng 18,5% hiệu suất phục hồi mô cơ. "
        "Ngoài ra, thói quen vận động nhẹ buổi sáng giúp ổn định nhịp sinh học rõ rệt. "
        "Tóm lại, việc kết hợp ngủ đủ giấc và vận động khoa học mang lại lợi ích bền vững."
    )
    ext = (
        "Nghiên cứu mới về chuyển hóa năng lượng tế bào cho thấy vai trò quyết định của ty thể. "
        "Kết quả phân tích khẳng định chế độ ngủ sâu làm tăng 18,5% hiệu suất phục hồi mô cơ."
    )
    abst = (
        "Nghiên cứu chuyển hóa năng lượng tế bào chỉ ra ty thể giữ vai trò quyết định và ngủ sâu tăng 18,5% hiệu suất phục hồi mô cơ."
    )
    docx_p = _make_completed_docx(
        make_docx,
        tmp_path / "S10001.docx",
        query="Nêu vai trò ty thể và tác động của ngủ sâu",
        docs=[doc_body],
        ai_extract=ext,
        ai_abstract=abst,
        style="khoa học",
        extract=ext,
        abstract=abst,
    )
    units_data = inspect_docx(docx_p, cfg)
    feats = extract_sample_features(units_data, "khoa học", ext, abst, cfg)

    assert feats["style"] == "khoa học"
    assert feats["n_docs"] == 1
    assert feats["has_query"] == 1
    assert feats["total_words"] > 50
    assert feats["length_bucket"] == length_bucket(feats["total_words"])
    assert feats["lead1_selected"] == 1
    assert feats["r2_est_current"] >= 90.0
    assert feats["r2_vs_ai_extract"] == 100.0
    assert feats["query_extract_term_cov"] is not None and feats["query_extract_term_cov"] > 0.5
    assert feats["query_abstract_term_cov"] is not None and feats["query_abstract_term_cov"] > 0.5
    assert 0.0 < feats["bi_src_cov"] <= 1.0
    assert feats["critical_added"] == 0
    assert feats["not_verbatim_count"] == 0

    # Multi-sheet Excel reader (ĐƠN + ĐA + LỖI)
    xl = _make_excel_report(
        tmp_path / "report.xlsx",
        don_rows=[
            ("S10001", "Đạt", None, None, None, None, None, None, None, None),
            ("S10002", "Không đạt", 1, 0.42, 0.29, 0.35, -2.1, 4.0, "['rouge', 'geval']", ""),
        ],
        da_rows=[
            ("M20001", "Đạt", None, None, None, None, None, None, None, None),
        ],
        loi_rows=["S10003 Hàng cuối không được bỏ trống."],
    )
    by_stem, loi_by_stem, meta = read_excel_grading_report(xl)
    assert by_stem["S10001"]["passed"] is True
    assert by_stem["S10002"]["passed"] is False
    assert by_stem["S10002"]["failed_metrics"] == ["rouge", "geval"]
    assert by_stem["M20001"]["passed"] is True
    assert "S10003" in loi_by_stem
    assert meta["total_grade_rows"] == 3
    assert meta["total_loi_rows"] == 1


def test_import_graded_corpus_cache_paired_improvements_memory_sync_and_analysis(tmp_path, make_docx):
    cfg = load_config()
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    docx_dir = tmp_path / "graded_docx"
    day1 = docx_dir / "2026-11-19"
    day2 = docx_dir / "2026-11-20"
    day1.mkdir(parents=True, exist_ok=True)
    day2.mkdir(parents=True, exist_ok=True)

    # 1. Bài Đạt thật (khoa học - y tế dinh dưỡng)
    s1_doc = (
        "Cơ chế chuyển hóa insulin và kiểm soát đường huyết ở người trưởng thành phụ thuộc lớn vào chất xơ hòa tan. "
        "Các thử nghiệm lâm sàng kéo dài 12 tuần cho thấy nhóm bổ sung yến mạch giảm 14,5% chỉ số đường huyết sau ăn. "
        "Chế độ ăn giàu rau xanh và ngũ cốc nguyên hạt còn hỗ trợ hệ vi sinh đường ruột ổn định bền vững. "
        "Các chuyên gia dinh dưỡng khuyến nghị duy trì lượng chất xơ 25 đến 30 gam mỗi ngày. "
        "Đồng thời, việc hạn chế đồ uống nhiều đường tinh luyện giúp phòng ngừa đề kháng insulin lâu dài."
    )
    s1_ext = (
        "Cơ chế chuyển hóa insulin và kiểm soát đường huyết ở người trưởng thành phụ thuộc lớn vào chất xơ hòa tan. "
        "Các thử nghiệm lâm sàng kéo dài 12 tuần cho thấy nhóm bổ sung yến mạch giảm 14,5% chỉ số đường huyết sau ăn."
    )
    s1_abs = (
        "Chuyển hóa insulin và đường huyết gắn chặt với chất xơ hòa tan; thử nghiệm 12 tuần ghi nhận bổ sung yến mạch giảm 14,5% đường huyết sau ăn."
    )
    _make_completed_docx(
        make_docx,
        day1 / "S50001.docx",
        query="",
        docs=[s1_doc],
        ai_extract=s1_ext,
        ai_abstract=s1_abs,
        style="khoa học",
        extract=s1_ext,
        abstract=s1_abs,
    )

    # 2. Bài Không đạt ở đợt 1 (trượt rouge + geval do trích dài và nhồi cụm phê phán)
    s2_doc = (
        "Bài viết bàn luận về đường lối phát triển kinh tế số và công cuộc đổi mới quản trị công tại địa phương. "
        "Nhiều giải pháp cải cách thủ tục hành chính đã được triển khai đồng bộ từ cấp tỉnh tới cấp xã. "
        "Dữ liệu thống kê ghi nhận tỷ lệ hồ sơ giải quyết trực tuyến tăng từ 45% lên 78% trong hai năm. "
        "Tuy nhiên, hạ tầng công nghệ ở vùng sâu vùng xa vẫn còn hạn chế về đường truyền và nhân lực vận hành. "
        "Do đó, địa phương cần ưu tiên đào tạo cán bộ cơ sở và chuẩn hóa dữ liệu dùng chung toàn ngành."
    )
    s2_ext_v1 = (
        "Bài viết bàn luận về đường lối phát triển kinh tế số và công cuộc đổi mới quản trị công tại địa phương. "
        "Nhiều giải pháp cải cách thủ tục hành chính đã được triển khai đồng bộ từ cấp tỉnh tới cấp xã. "
        "Dữ liệu thống kê ghi nhận tỷ lệ hồ sơ giải quyết trực tuyến tăng từ 45% lên 78% trong hai năm."
    )
    s2_abs_v1 = (
        "Tác giả xuyên tạc rằng cải cách hành chính thất bại, quy chụp bộ máy yếu kém và cáo buộc phiến diện về hạ tầng vùng sâu, "
        "dù hồ sơ trực tuyến tăng từ 45% lên 78%."
    )
    _make_completed_docx(
        make_docx,
        day1 / "S50002.docx",
        query="",
        docs=[s2_doc],
        ai_extract=s2_ext_v1[:120],
        ai_abstract="Cải cách hành chính giúp hồ sơ trực tuyến tăng từ 45% lên 78%.",
        style="chính luận",
        extract=s2_ext_v1,
        abstract=s2_abs_v1,
    )

    # 3. Bài chưa chấm trong thư mục ngày 2
    _make_completed_docx(
        make_docx,
        day2 / "S50003.docx",
        query="",
        docs=[s1_doc],
        ai_extract=s1_ext,
        ai_abstract=s1_abs,
        style="khoa học",
        extract=s1_ext,
        abstract=s1_abs,
    )

    xl1 = _make_excel_report(
        tmp_path / "dot15.xlsx",
        don_rows=[
            ("S50001", "Đạt", None, None, None, None, None, None, None, None),
            ("S50002", "Không đạt", 1, 0.44, 0.27, 0.35, -2.2, 3.75, "['rouge', 'geval']", ""),
        ],
    )
    passed_txt = tmp_path / "passed_files.txt"
    res1 = import_graded_corpus(
        work_dir,
        cfg,
        excel_path=xl1,
        docx_dirs=[docx_dir],
        report_name="dot15",
        write_passed_list_to=passed_txt,
        sync_memory=True,
    )
    assert res1["ok"] is True
    assert res1["imported_pass"] == 1
    assert res1["imported_fail"] == 1
    assert res1["imported_ungraded"] == 1
    assert res1["cache_hits"] == 0
    assert passed_txt.read_text(encoding="utf-8").strip() == "S50001"

    # Chạy import lại cùng file -> phải hit cache SHA-256 100%
    res1_again = import_graded_corpus(
        work_dir,
        cfg,
        excel_path=xl1,
        docx_dirs=[docx_dir],
        report_name="dot15",
        sync_memory=True,
    )
    assert res1_again["cache_hits"] == 3

    # Kiểm tra đồng bộ learned_memory.json: S50001 là verified_pass, S50002 là verified_fail (cấm few-shot)
    mem = load_memory(work_dir)
    by_stem = {h["stem"]: h for h in mem["approved_history"]}
    assert by_stem["S50001"]["eval_status"] == EVAL_STATUS_PASS
    assert not by_stem["S50001"].get("eval_failed")
    assert by_stem["S50002"]["eval_status"] == EVAL_STATUS_FAIL
    assert by_stem["S50002"].get("eval_failed") is True

    mem_sum = get_memory_summary(work_dir)
    mem_cmp = get_memory_compact_stats(work_dir)
    assert mem_sum["verified_pass_count"] == 1
    assert mem_sum["verified_fail_count"] == 1
    assert mem_cmp["verified_pass_count"] == 1
    assert mem_cmp["verified_fail_count"] == 1

    # Kiểm tra format_style_memory ưu tiên verified_pass >> unverified và cấm verified_fail
    # Thêm 2 bài unverified cùng chủ đề y tế dinh dưỡng
    for idx_u in (1, 2):
        u_stem = f"S5900{idx_u}"
        u_units = {
            "file": f"{u_stem}.docx",
            "query": "",
            "docs": [{"n": 1, "words": 90, "units": [{"id": 1, "para": 1, "text": s1_doc, "words": 90}]}],
            "budget": {"total_words": 90},
        }
        u_st = {"stem": u_stem, "label": {"value": "khoa học", "model_label": "khoa học", "confidence": "cao"}, "abstract": {"text": s1_abs}}
        record_approved_sample(work_dir, u_units, u_st, "khoa học", s1_ext, s1_abs)

    st_mem = format_style_memory(
        work_dir,
        "khoa học",
        query_text=s1_ext,
        exclude_stem="S_NEW",
        n_docs=1,
        total_words=95,
        has_query=False,
    )
    assert "S50001" in st_mem
    assert "Đạt chuẩn chấm thật" in st_mem
    assert "S50002" not in st_mem
    # S50001 phải đứng trước bài unverified dù bài unverified mới thêm sau
    assert st_mem.index("S50001") < st_mem.index("S5900")

    # Bài trượt S50002 không được xuất hiện ở phong cách chính luận
    cl_mem = format_style_memory(work_dir, "chính luận", query_text=s2_ext_v1, exclude_stem="S_NEW")
    assert "S50002" not in cl_mem

    # Đợt 2: S50002 được sửa và chấm Đạt -> tự nhận diện cặp Cải thiện Trượt -> Đạt
    fixed_dir = tmp_path / "dot16_docx"
    fixed_dir.mkdir()
    s2_ext_v2 = (
        "Bài viết bàn luận về đường lối phát triển kinh tế số và công cuộc đổi mới quản trị công tại địa phương. "
        "Dữ liệu thống kê ghi nhận tỷ lệ hồ sơ giải quyết trực tuyến tăng từ 45% lên 78% trong hai năm."
    )
    s2_abs_v2 = (
        "Cải cách thủ tục hành chính gắn với kinh tế số giúp tỷ lệ hồ sơ trực tuyến tăng từ 45% lên 78%, đồng thời cần đầu tư hạ tầng và cán bộ vùng sâu."
    )
    _make_completed_docx(
        make_docx,
        fixed_dir / "S50002.docx",
        query="",
        docs=[s2_doc],
        ai_extract=s2_ext_v2,
        ai_abstract=s2_abs_v2,
        style="chính luận",
        extract=s2_ext_v2,
        abstract=s2_abs_v2,
    )
    xl2 = _make_excel_report(
        tmp_path / "dot16.xlsx",
        don_rows=[("S50002", "Đạt", None, None, None, None, None, None, None, None)],
    )
    res2 = import_graded_corpus(work_dir, cfg, excel_path=xl2, docx_dirs=[fixed_dir], report_name="dot16")
    assert res2["imported_pass"] == 1

    pairs = get_paired_improvements(work_dir)
    assert len(pairs) == 1
    assert pairs[0]["stem"] == "S50002"
    assert pairs[0]["fail_attempt"]["report_id"] == "dot15"
    assert pairs[0]["pass_attempt"]["report_id"] == "dot16"

    # Phân tích định lượng & render Markdown trên đợt 15
    ana = build_corpus_analysis(work_dir, report_id="dot15")
    assert ana["overview"]["total_graded"] == 2
    assert ana["overview"]["verified_pass"] == 1
    assert ana["overview"]["verified_fail"] == 1
    md = render_corpus_analysis_markdown(ana)
    assert "Báo cáo Phân tích Định lượng" in md
    assert "khoa học" in md and "chính luận" in md

    # Summary tổng kho
    summary = get_eval_corpus_summary(work_dir)
    assert summary["exists"] is True
    assert summary["reports_count"] == 2
    assert summary["paired_improvements"] == 1

    # Kiểm tra format_label_memory cũng hoạt động ổn định với verified_pass
    lbl_mem = format_label_memory(work_dir, query_text=s1_doc, exclude_stem="S_NEW")
    assert "S50001" in lbl_mem

    # Kiểm tra load_eval_samples lọc đúng trạng thái
    ungraded = load_eval_samples(work_dir, statuses=(EVAL_STATUS_UNGRADED,))
    assert [u["stem"] for u in ungraded] == ["S50003"]


def test_cli_eval_subcommands(tmp_path, make_docx, capsys):
    from tomtat.cli import cmd_eval

    cfg = load_config()
    cfg["paths"]["work"] = str(tmp_path / "work")
    docx_dir = tmp_path / "docx"
    docx_dir.mkdir()
    doc_txt = (
        "Hệ thống đo lường chất lượng nước tự động tại các trạm quan trắc ven sông cập nhật dữ liệu mỗi 15 phút. "
        "Nhờ cảm biến quang học mới, sai số đo độ đục giảm xuống dưới 2% so với thiết bị thế hệ cũ. "
        "Trung tâm môi trường sử dụng dữ liệu này để cảnh báo sớm xâm nhập mặn cho nông dân vùng hạ lưu. "
        "Các trạm còn tích hợp pin mặt trời giúp duy trì hoạt động liên tục suốt mùa mưa bão."
    )
    ext = "Hệ thống đo lường chất lượng nước tự động tại các trạm quan trắc ven sông cập nhật dữ liệu mỗi 15 phút. Trung tâm môi trường sử dụng dữ liệu này để cảnh báo sớm xâm nhập mặn cho nông dân vùng hạ lưu."
    abst = "Các trạm quan trắc nước tự động cập nhật dữ liệu mỗi 15 phút để cảnh báo sớm xâm nhập mặn vùng hạ lưu."
    _make_completed_docx(
        make_docx,
        docx_dir / "S60001.docx",
        query="",
        docs=[doc_txt],
        ai_extract=ext,
        ai_abstract=abst,
        style="khoa học",
        extract=ext,
        abstract=abst,
    )
    xl = _make_excel_report(
        tmp_path / "dot15.xlsx",
        don_rows=[("S60001", "Đạt", None, None, None, None, None, None, None, None)],
    )
    out_passed = tmp_path / "passed.txt"
    out_md = tmp_path / "analysis.md"

    rc_imp = cmd_eval(
        argparse.Namespace(
            eval_action="import",
            excel=str(xl),
            docx_dir=[str(docx_dir)],
            from_archive=False,
            passed_file="",
            failed_file="",
            name="dot15_cli",
            write_passed_list=str(out_passed),
            graded_only=False,
            no_sync_memory=False,
            recompute=False,
        ),
        cfg,
    )
    assert rc_imp == 0
    assert out_passed.read_text(encoding="utf-8").strip() == "S60001"

    rc_st = cmd_eval(argparse.Namespace(eval_action="status"), cfg)
    assert rc_st == 0
    assert "Đạt: 1" in capsys.readouterr().out

    rc_ana = cmd_eval(argparse.Namespace(eval_action="analyze", report_id="", out=str(out_md)), cfg)
    assert rc_ana == 0
    assert out_md.is_file()
    assert out_md.with_suffix(".json").is_file()


def test_prune_approved_history_protects_verified_pass_samples():
    from tomtat.memory.store import _prune_approved_history

    history = [
        {"stem": f"UNV_{i}", "eval_status": "", "label_corrected": False, "abstract_edited": False}
        for i in range(10)
    ] + [
        {"stem": f"VP_{i}", "eval_status": "verified_pass", "label_corrected": False, "abstract_edited": False}
        for i in range(5)
    ]
    pruned = _prune_approved_history(history, max_items=7)
    stems = [h["stem"] for h in pruned]
    assert len(stems) == 7
    for i in range(5):
        assert f"VP_{i}" in stems


def _make_synthetic_eval_samples(n_pass: int = 70, n_rouge_fail: int = 25, n_geval_fail: int = 25) -> list[dict]:
    """Tạo tập mẫu tổng hợp đa phong cách & độ dài với tín hiệu phân tách rõ cho unit test CV/calibration."""
    samples: list[dict] = []
    for i in range(n_pass):
        st = "báo chí - công luận" if i % 2 == 0 else "khoa học"
        tw = 1100 + (i % 5) * 80
        ew = 310 + (i % 6) * 18
        aw = int(ew * 0.58)
        samples.append({
            "stem": f"SP_{i:03d}",
            "eval_status": EVAL_STATUS_PASS,
            "style": st,
            "total_words": tw,
            "length_bucket": length_bucket(tw),
            "extract_words": ew,
            "abstract_words": aw,
            "compress": round(ew / tw, 4),
            "ratio_bt": round(aw / ew, 4),
            "rouge_real": None,
            "geval_real": None,
            "failed_metrics": [],
            "features": {
                "style": st,
                "total_words": tw,
                "length_bucket": length_bucket(tw),
                "extract_words": ew,
                "abstract_words": aw,
                "compress": round(ew / tw, 4),
                "ratio_bt": round(aw / ew, 4),
                "r2_est_current": 58.0 + (i % 7),
                "r2_submodular": 48.0 + (i % 5),
                "r2_global": 46.0 + (i % 5),
                "r2_vs_ai_extract": 62.0 + (i % 6),
                "r2_vs_ai_precision": 72.0,
                "r2_vs_ai_recall": 58.0,
                "has_sane_ai_extract": 1,
                "lead3_selected_ratio": 0.67,
                "matched_unit_ratio": 0.30,
                "critical_added": 0,
                "critical_title_hits": 0,
                "third_person_markers": 1,
                "quote_pair_count": 0,
                "novel_word_ratio": 0.018,
                "novel_bigram_ratio": 0.28,
                "uni_src_cov": 0.982,
                "uni_ext_cov": 0.95,
                "bi_src_cov": 0.72,
                "bi_ext_cov": 0.68,
                "avg_sent_words": 31.0 + (i % 5),
                "bart_est_current": -0.98,
                "missing_nums_count": 0,
                "has_title_line": 1,
                "local_warning_count": 0,
                "local_warning_codes": [],
                "local_error_codes": [],
            },
        })
    for i in range(n_rouge_fail):
        st = "sinh hoạt hằng ngày" if i % 2 == 0 else "khoa học"
        tw = 2100 + (i % 5) * 180
        ew = 760 + (i % 6) * 50
        aw = int(ew * 0.56)
        samples.append({
            "stem": f"SR_{i:03d}",
            "eval_status": EVAL_STATUS_FAIL,
            "style": st,
            "total_words": tw,
            "length_bucket": length_bucket(tw),
            "extract_words": ew,
            "abstract_words": aw,
            "compress": round(ew / tw, 4),
            "ratio_bt": round(aw / ew, 4),
            "rouge_real": round(0.24 + (i % 6) * 0.012, 4),
            "geval_real": 4.5,
            "failed_metrics": ["rouge"],
            "features": {
                "style": st,
                "total_words": tw,
                "length_bucket": length_bucket(tw),
                "extract_words": ew,
                "abstract_words": aw,
                "compress": round(ew / tw, 4),
                "ratio_bt": round(aw / ew, 4),
                "r2_est_current": 36.0 + (i % 6),
                "r2_submodular": 33.0 + (i % 5),
                "r2_global": 34.0 + (i % 5),
                "r2_vs_ai_extract": 38.0,
                "r2_vs_ai_precision": 42.0,
                "r2_vs_ai_recall": 78.0,
                "has_sane_ai_extract": 0,
                "lead3_selected_ratio": 0.33,
                "matched_unit_ratio": 0.41,
                "critical_added": 0,
                "critical_title_hits": 0,
                "third_person_markers": 1,
                "quote_pair_count": 0,
                "novel_word_ratio": 0.022,
                "novel_bigram_ratio": 0.30,
                "uni_src_cov": 0.978,
                "uni_ext_cov": 0.94,
                "bi_src_cov": 0.70,
                "bi_ext_cov": 0.65,
                "avg_sent_words": 33.0,
                "bart_est_current": -1.04,
                "missing_nums_count": 0,
                "has_title_line": 0,
                "local_warning_count": 1,
                "local_warning_codes": ["compress_edge"],
                "local_error_codes": [],
            },
        })
    for i in range(n_geval_fail):
        st = "chính luận"
        tw = 1300 + (i % 4) * 120
        ew = 430 + (i % 5) * 20
        aw = int(ew * 0.61)
        samples.append({
            "stem": f"SG_{i:03d}",
            "eval_status": EVAL_STATUS_FAIL,
            "style": st,
            "total_words": tw,
            "length_bucket": length_bucket(tw),
            "extract_words": ew,
            "abstract_words": aw,
            "compress": round(ew / tw, 4),
            "ratio_bt": round(aw / ew, 4),
            "rouge_real": 0.41,
            "geval_real": 3.75,
            "failed_metrics": ["geval"],
            "features": {
                "style": st,
                "total_words": tw,
                "length_bucket": length_bucket(tw),
                "extract_words": ew,
                "abstract_words": aw,
                "compress": round(ew / tw, 4),
                "ratio_bt": round(aw / ew, 4),
                "r2_est_current": 54.0,
                "r2_submodular": 46.0,
                "r2_global": 45.0,
                "r2_vs_ai_extract": 58.0,
                "r2_vs_ai_precision": 68.0,
                "r2_vs_ai_recall": 56.0,
                "has_sane_ai_extract": 1,
                "lead3_selected_ratio": 0.67,
                "matched_unit_ratio": 0.33,
                "critical_added": 6 + (i % 4),
                "critical_title_hits": 1 if i % 3 == 0 else 0,
                "third_person_markers": 8 + (i % 4),
                "quote_pair_count": 6 + (i % 3),
                "novel_word_ratio": 0.095,
                "novel_bigram_ratio": 0.46,
                "uni_src_cov": 0.905,
                "uni_ext_cov": 0.85,
                "bi_src_cov": 0.54,
                "bi_ext_cov": 0.50,
                "avg_sent_words": 47.0 + (i % 6),
                "bart_est_current": -1.35,
                "missing_nums_count": 0,
                "has_title_line": 1,
                "local_warning_count": 2,
                "local_warning_codes": ["excessive_critical_framing"],
                "local_error_codes": [],
            },
        })
    return samples


def test_risk_model_l2_logistic_cv_thresholds_and_explanations():
    from tomtat.eval_opt import predict_pass_risk, train_all_risk_models

    samples = _make_synthetic_eval_samples()
    models = train_all_risk_models(samples)

    assert models["rouge"]["active"] is True
    assert models["rouge"]["cv_auc"] >= 0.90
    assert models["rouge"]["high_risk_metrics"]["fpr"] <= 0.06
    assert models["geval"]["active"] is True
    assert models["geval"]["cv_auc"] >= 0.90
    assert models["geval"]["high_risk_metrics"]["fpr"] <= 0.06
    # bartscore chưa có lỗi -> tự lùi sang heuristic_fallback
    assert models["bartscore"]["active"] is False
    assert models["bartscore"]["mode"] == "heuristic_fallback"

    cal_stub = {"enabled": True, "risk_models": models, "budget_profile": {"segments": {}}, "updated_at": "2026-12-10"}

    # Bài sạch -> low risk
    p_clean = predict_pass_risk(samples[0]["features"], cal_stub, stage="full")
    assert p_clean["available"] is True
    assert p_clean["risk_level"] == "low"
    assert p_clean["pass_prob"] >= 0.85

    # Bài trích chọn phình dài -> stage="extract" bắt được rủi ro ROUGE cao + giải thích rõ
    p_r = predict_pass_risk(samples[72]["features"], cal_stub, stage="extract")
    assert p_r["rouge_high_risk"] is True
    assert p_r["risk_level"] == "high"
    assert any("trích chọn" in msg.lower() or "rouge" in msg.lower() for msg in p_r["top_reasons"])

    # Bài nhồi phê phán + câu dài -> stage="full" bắt được rủi ro G-Eval cao + giải thích rõ
    p_g = predict_pass_risk(samples[-1]["features"], cal_stub, stage="full")
    assert p_g["geval_high_risk"] is True
    assert p_g["risk_level"] == "high"
    assert any("phê phán" in msg.lower() or "câu" in msg.lower() or "từ mới" in msg.lower() for msg in p_g["top_reasons"])


def test_calibrator_budget_invariants_toggle_and_run_checks_integration(tmp_path, make_docx):
    import json
    from tomtat.checks import run_checks
    from tomtat.eval_opt import (
        calibration_path,
        init_eval_corpus_db,
        load_calibration,
        run_calibration,
        set_calibration_enabled,
    )
    from tomtat.eval_opt.corpus import _connect
    from tomtat.units import compute_budget

    cfg = load_config()
    work_dir = tmp_path / "work"
    db_path = init_eval_corpus_db(work_dir)
    samples = _make_synthetic_eval_samples()

    conn = _connect(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO eval_samples (
                stem, report_id, eval_status, style, total_words, length_bucket,
                extract_words, abstract_words, compress, ratio_bt,
                rouge_real, geval_real, failed_metrics_json, features_json, imported_at
            ) VALUES (?, 'dot_test', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-10T00:00:00')
            """,
            [
                (
                    s["stem"],
                    s["eval_status"],
                    s["style"],
                    s["total_words"],
                    s["length_bucket"],
                    s["extract_words"],
                    s["abstract_words"],
                    s["compress"],
                    s["ratio_bt"],
                    s["rouge_real"],
                    s["geval_real"],
                    json.dumps(s["failed_metrics"], ensure_ascii=False),
                    json.dumps(s["features"], ensure_ascii=False),
                )
                for s in samples
            ],
        )
        conn.commit()
    finally:
        conn.close()

    cal = run_calibration(work_dir, cfg, apply=True)
    assert cal["enabled"] is True
    assert cal["run_id"] >= 1
    assert calibration_path(work_dir).is_file()
    assert load_calibration(work_dir)["run_id"] == cal["run_id"]

    # Kiểm tra bất biến cứng trên mọi bậc độ dài và phong cách (không bao giờ phá 10-50% hay sàn 12% bài dài)
    for tw in (350, 750, 1200, 1900, 3000, 4500):
        base_b = compute_budget(tw, cfg)
        for st_name in ("báo chí - công luận", "sinh hoạt hằng ngày", "khoa học", "chính luận"):
            cal_b = compute_budget(tw, cfg, style=st_name, work_dir=work_dir)
            assert cal_b["extract_min"] <= cal_b["extract_target_low"] <= cal_b["extract_target_mid"] <= cal_b["extract_target_high"] <= cal_b["extract_max"]
            if tw >= 1200:
                assert cal_b["extract_target_low"] >= int(tw * 0.12)
            # Bài dài >= 1500 từ tuyệt đối không được nới lỏng vượt base BUG-151
            if tw >= 1500:
                assert cal_b["extract_target_high"] <= base_b["extract_target_high"]
                assert cal_b["extract_target_mid"] <= base_b["extract_target_mid"]

    # Phân khúc sinh hoạt 1500-2499 trượt ROUGE cao phải được siết gọn hơn base
    base_sh = compute_budget(1900, cfg)
    cal_sh = compute_budget(1900, cfg, style="sinh hoạt hằng ngày", work_dir=work_dir)
    assert cal_sh["extract_target_mid"] < base_sh["extract_target_mid"]

    # Kiểm tra run_checks gắn eval_risk khi hồ sơ bật và không thêm lỗi ERROR giả
    doc_txt = (
        "Nghiên cứu công bố kết quả đo đạc hiệu suất pin mặt trời thế hệ mới trong điều kiện nhiệt đới ẩm. "
        "Nhóm kỹ sư tiến hành thử nghiệm suốt 12 tháng trên 40 tấm pin đặt tại ba khu vực khác nhau. "
        "Hiệu suất chuyển đổi trung bình đạt 22,5% và độ suy giảm sau một năm chỉ ở mức 0,8%. "
        "Giải pháp lớp phủ chống phản xạ giúp giảm nhiệt độ bề mặt và kéo dài tuổi thọ vận hành."
    )
    ext = "Nghiên cứu công bố kết quả đo đạc hiệu suất pin mặt trời thế hệ mới trong điều kiện nhiệt đới ẩm. Hiệu suất chuyển đổi trung bình đạt 22,5% và độ suy giảm sau một năm chỉ ở mức 0,8%."
    abst = "Nghiên cứu ghi nhận pin mặt trời thế hệ mới đạt hiệu suất 22,5% và chỉ suy giảm 0,8% sau một năm."
    dp = _make_completed_docx(
        make_docx,
        tmp_path / "S77001.docx",
        query="",
        docs=[doc_txt],
        ai_extract=ext,
        ai_abstract=abst,
        style="khoa học",
        extract=ext,
        abstract=abst,
    )
    u = inspect_docx(dp, cfg)
    chk_on = run_checks(u, "khoa học", ext, abst, cfg, work_dir=work_dir)
    assert "eval_risk" in chk_on.metrics
    assert chk_on.metrics["eval_risk"]["available"] is True
    assert chk_on.metrics["eval_risk"]["risk_level"] in ("low", "medium", "high")

    # Tắt hồ sơ hiệu chỉnh -> compute_budget trở về y hệt mặc định và run_checks không gắn eval_risk
    set_calibration_enabled(work_dir, False)
    assert compute_budget(1900, cfg, style="sinh hoạt hằng ngày", work_dir=work_dir) == base_sh
    chk_off = run_checks(u, "khoa học", ext, abst, cfg, work_dir=work_dir)
    assert "eval_risk" not in chk_off.metrics


def test_cli_eval_calibrate_and_predict(tmp_path, make_docx, capsys):
    import json
    from tomtat.cli import cmd_eval
    from tomtat.eval_opt import init_eval_corpus_db, load_calibration
    from tomtat.eval_opt.corpus import _connect
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["work"] = str(tmp_path / "work")
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    work_dir = tmp_path / "work"
    db_path = init_eval_corpus_db(work_dir)
    samples = _make_synthetic_eval_samples()

    conn = _connect(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO eval_samples (
                stem, report_id, eval_status, style, total_words, length_bucket,
                extract_words, abstract_words, compress, ratio_bt,
                rouge_real, geval_real, failed_metrics_json, features_json, imported_at
            ) VALUES (?, 'dot_cli', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-10T00:00:00')
            """,
            [
                (
                    s["stem"], s["eval_status"], s["style"], s["total_words"], s["length_bucket"],
                    s["extract_words"], s["abstract_words"], s["compress"], s["ratio_bt"],
                    s["rouge_real"], s["geval_real"],
                    json.dumps(s["failed_metrics"], ensure_ascii=False),
                    json.dumps(s["features"], ensure_ascii=False),
                )
                for s in samples
            ],
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Calibrate
    rc_cal = cmd_eval(
        argparse.Namespace(eval_action="calibrate", report_id="", no_apply=False, disable=False, l2=10.0),
        cfg,
    )
    assert rc_cal == 0
    out_cal = capsys.readouterr().out
    assert "CV AUC=" in out_cal
    assert load_calibration(work_dir)["enabled"] is True

    # 2. Tạo 1 bài có nháp trong input/ + work/ và chạy `tomtat eval predict`
    doc_txt = (
        "Báo cáo kinh tế quý ba ghi nhận tổng kim ngạch xuất khẩu nông sản tăng 12,4% so với cùng kỳ. "
        "Các mặt hàng chủ lực gồm gạo chất lượng cao, cà phê đặc sản và trái cây tươi chế biến sâu. "
        "Doanh nghiệp đẩy mạnh truy xuất nguồn gốc và chuẩn hóa vùng trồng đáp ứng tiêu chuẩn châu Âu. "
        "Dự báo quý bốn tiếp tục duy trì đà tăng trưởng ổn định nhờ đơn hàng cuối năm dồi dào."
    )
    ext = "Báo cáo kinh tế quý ba ghi nhận tổng kim ngạch xuất khẩu nông sản tăng 12,4% so với cùng kỳ. Doanh nghiệp đẩy mạnh truy xuất nguồn gốc và chuẩn hóa vùng trồng đáp ứng tiêu chuẩn châu Âu."
    abst = "Xuất khẩu nông sản quý ba tăng 12,4% khi doanh nghiệp đẩy mạnh truy xuất nguồn gốc và chuẩn hóa vùng trồng."
    inp = make_docx(tmp_path / "input" / "S88001.docx", ["", doc_txt, ext, abst])
    ws = FileWorkspace(work_dir, inp)
    u = inspect_docx(inp, cfg)
    ws.save_units(u)
    st = ws.load_state()
    st["label"]["value"] = "báo chí - công luận"
    st["extract"]["text"] = ext
    st["abstract"]["text"] = abst
    ws.save_state(st)

    rc_pred = cmd_eval(argparse.Namespace(eval_action="predict", stems=[], top=10, all=False), cfg)
    assert rc_pred == 0
    out_pred = capsys.readouterr().out
    assert "S88001" in out_pred
    assert "DỰ BÁO ĐẠT" in out_pred

    # 3. Disable
    rc_dis = cmd_eval(
        argparse.Namespace(eval_action="calibrate", report_id="", no_apply=False, disable=True, l2=10.0),
        cfg,
    )
    assert rc_dis == 0
    assert load_calibration(work_dir)["enabled"] is False


def _seed_corpus_and_calibration(work_dir: Path, cfg: dict):
    import json
    from tomtat.eval_opt import init_eval_corpus_db, run_calibration
    from tomtat.eval_opt.corpus import _connect

    db_path = init_eval_corpus_db(work_dir)
    samples = _make_synthetic_eval_samples()
    conn = _connect(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO eval_samples (
                stem, report_id, eval_status, style, total_words, length_bucket,
                extract_words, abstract_words, compress, ratio_bt,
                rouge_real, geval_real, failed_metrics_json,
                source_snippet, extract_text, abstract_text, features_json, imported_at
            ) VALUES (?, 'dot_p3', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-10T00:00:00')
            """,
            [
                (
                    s["stem"],
                    s["eval_status"],
                    s["style"],
                    s["total_words"],
                    s["length_bucket"],
                    s["extract_words"],
                    s["abstract_words"],
                    s["compress"],
                    s["ratio_bt"],
                    s["rouge_real"],
                    s["geval_real"],
                    json.dumps(s["failed_metrics"], ensure_ascii=False),
                    f"Nội dung mẫu về cải cách quản trị, giáo dục và chính sách phát triển kinh tế xã hội {s['stem']}.",
                    f"Trích chọn mẫu về cải cách quản trị và chính sách phát triển kinh tế xã hội {s['stem']}.",
                    f"Biên soạn chuẩn về cải cách quản trị và chính sách phát triển kinh tế xã hội {s['stem']}.",
                    json.dumps(s["features"], ensure_ascii=False),
                )
                for s in samples
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return run_calibration(work_dir, cfg, apply=True)


def _lcp_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def test_phase3_guidance_extract_abstract_judge_and_doc_first_lcp(tmp_path):
    from tomtat.eval_opt import (
        format_abstract_anti_patterns,
        format_extract_memory,
        format_judge_memory,
        select_contrastive_pairs_for_distill,
    )
    from tomtat.memory import update_distilled_rules
    from tomtat.prompts import PromptRenderer
    from tomtat.units import compute_budget

    cfg = load_config()
    work_dir = tmp_path / "work"
    _seed_corpus_and_calibration(work_dir, cfg)
    update_distilled_rules(
        work_dir,
        enabled=True,
        extract_rules=["Ưu tiên lọc gọn bằng excerpts cho bài dài >= 1.500 từ."],
        judge_calibration_notes=["Kiểm tra kỹ câu biên soạn quá dài > 42 từ/câu."],
    )

    ext_mem = format_extract_memory(
        work_dir,
        query_text="Nội dung về cải cách quản trị và chính sách phát triển kinh tế xã hội địa phương.",
        style="sinh hoạt hằng ngày",
        total_words=2100,
        exclude_stem="S_NEW",
    )
    assert "KINH NGHIỆM TRÍCH CHỌN" in ext_mem
    assert "Ưu tiên lọc gọn bằng excerpts" in ext_mem
    assert "Cảnh báo" in ext_mem

    anti_abs = format_abstract_anti_patterns(
        work_dir,
        style="chính luận",
        query_text="Nội dung về cải cách quản trị và chính sách phát triển kinh tế xã hội.",
        total_words=1350,
        exclude_stem="S_NEW",
    )
    assert "CẢNH BÁO TRÁNH LỖI G-EVAL" in anti_abs
    assert "SR_" not in anti_abs and "SG_" not in anti_abs  # không rò rỉ nội dung bài lỗi

    jg_mem = format_judge_memory(work_dir, style="chính luận")
    assert "HIỆU CHỈNH GIÁM KHẢO" in jg_mem
    assert "Kiểm tra kỹ câu biên soạn quá dài" in jg_mem

    pairs = select_contrastive_pairs_for_distill(work_dir, max_pairs=6)
    assert len(pairs) >= 2
    assert all(p["pass_stem"].startswith("SP_") for p in pairs)
    assert all(p["fail_stem"].startswith(("SR_", "SG_")) for p in pairs)

    # Bảo toàn 100% bất biến doc-first LCP < 250 (BUG-059) khi có learned_extract_memory & learned_judge_memory
    renderer = PromptRenderer(cfg.prompts_dir)
    budget = compute_budget(2100, cfg)
    doc_a = "=== VĂN BẢN 1 ===\n[1] (18 từ) Nghiên cứu sinh học biển về rạn san hô vùng nhiệt đới miền Trung."
    doc_b = "=== VĂN BẢN 1 ===\n[1] (18 từ) Báo cáo giao thông đường sắt cao tốc kết nối các đô thị phía Bắc."

    for tpl in ("extract.md", "label_extract.md"):
        pa = renderer.render(
            tpl,
            docs=[{"n": 1, "words": 2100}],
            budget=budget,
            query="",
            units_listing=doc_a,
            learned_extract_memory=ext_mem,
        )
        pb = renderer.render(
            tpl,
            docs=[{"n": 1, "words": 2100}],
            budget=budget,
            query="",
            units_listing=doc_b,
            learned_extract_memory=ext_mem,
        )
        assert _lcp_len(pa, pb) < 250, f"{tpl} vi phạm doc-first LCP < 250"
        assert "KINH NGHIỆM TRÍCH CHỌN" in pa

    ja = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=renderer.style_guide("chính luận"),
        docs=[{"n": 1, "words": 1300}],
        extract=doc_a,
        abstract="Tóm tắt về rạn san hô nhiệt đới miền Trung.",
        abstract_words=10,
        source_text=doc_a,
        merged_source=doc_a,
        learned_judge_memory=jg_mem,
    )
    jb = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=renderer.style_guide("chính luận"),
        docs=[{"n": 1, "words": 1300}],
        extract=doc_b,
        abstract="Tóm tắt về đường sắt cao tốc phía Bắc.",
        abstract_words=9,
        source_text=doc_b,
        merged_source=doc_b,
        learned_judge_memory=jg_mem,
    )
    assert _lcp_len(ja, jb) < 250, "judge.md vi phạm doc-first LCP < 250"
    assert "HIỆU CHỈNH GIÁM KHẢO" in ja


def test_phase3_contrastive_distill_rules_keeps_positive_samples_clean(tmp_path):
    from tomtat.llm import MockClient
    from tomtat.memory import get_memory_summary, load_memory
    from tomtat.services import FileService

    cfg = load_config()
    cfg["paths"]["work"] = str(tmp_path / "work")
    _seed_corpus_and_calibration(tmp_path / "work", cfg)

    captured_ctx: dict = {}

    class _SpyDistillClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "distill_rules":
                captured_ctx["prompt"] = prompt
                captured_ctx["context"] = context or {}
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    svc = FileService(cfg)
    res = svc.distill_rules_with_ai(_SpyDistillClient(cfg))
    assert res["ok"] is True
    assert res["contrastive_pairs_used"] >= 2
    assert "CÁC CẶP ĐỐI CHIẾU" in captured_ctx["prompt"]
    # Đảm bảo edited_abstracts không bao giờ chứa bài lỗi
    for item in captured_ctx["context"].get("edited_abstracts") or []:
        assert not item.get("eval_failed")

    dr = load_memory(tmp_path / "work")["distilled_rules"]
    assert len(dr["extract_rules"]) >= 1
    assert len(dr["judge_calibration_notes"]) >= 1
    assert get_memory_summary(tmp_path / "work")["distilled_rules_count"] >= len(dr["label_rules"]) + len(dr["extract_rules"]) + len(dr["abstract_rules"]) + len(dr["judge_calibration_notes"])


def test_phase3_selective_extract_risk_retry_accept_and_rollback(tmp_path, make_docx, monkeypatch):
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline.steps import step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["extract"]["max_attempts"] = 2
    cfg["eval_opt"] = {"enabled": True, "extract_risk_retry": True, "smart_auto_judge": False}

    sents = [
        f"Câu số {i} trình bày nội dung chi tiết về chính sách kinh tế, nông nghiệp công nghệ cao và quản trị địa phương năm 2026."
        for i in range(1, 13)
    ]
    dp = make_docx(tmp_path / "S91001.docx", ["", " ".join(sents), " ".join(sents[:4]), "Tóm tắt mẫu."])
    ws = FileWorkspace(tmp_path / "work", dp)
    units_data = inspect_docx(dp, cfg)
    ws.save_units(units_data)

    # Kịch bản A: Lượt 1 rủi ro ROUGE cao (0.78) -> kích hoạt 1 lượt sửa -> Lượt 2 giảm rủi ro xuống 0.15 -> CHẤP NHẬN
    risk_seq_accept = iter([
        {"available": True, "rouge_fail_prob": 0.78, "rouge_high_risk": True, "top_reasons": ["Bản trích chọn dài làm loãng Precision."]},
        {"available": True, "rouge_fail_prob": 0.15, "rouge_high_risk": False, "top_reasons": []},
        {"available": True, "rouge_fail_prob": 0.15, "rouge_high_risk": False, "top_reasons": []},
    ])
    monkeypatch.setattr("tomtat.pipeline.steps.predict_file_risk_live", lambda *a, **kw: next(risk_seq_accept))

    class _TwoStepClient:
        def __init__(self, second_ids):
            self.calls = []
            self.second_ids = second_ids

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls.append((step, prompt))
            if step == "label_extract":
                return LLMResult(
                    data={
                        "label": "báo chí - công luận",
                        "per_doc": [{"doc": 1, "label": "báo chí - công luận", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5]}],
                        "note": "v1",
                    },
                    text="{}",
                    model="mock-m",
                    duration_s=0.1,
                )
            return LLMResult(
                data={"selections": [{"doc": 1, "ids": self.second_ids}], "note": "v2"},
                text="{}",
                model="mock-m",
                duration_s=0.1,
            )

    renderer = PromptRenderer(cfg.prompts_dir)
    st_a = ws.default_state()
    c_a = _TwoStepClient(second_ids=[1, 2, 3, 4])
    step_label_and_extract(ws, units_data, c_a, renderer, cfg, st_a)
    assert [s for s, _ in c_a.calls] == ["label_extract", "extract"]
    assert "Dự báo rủi ro ROUGE-2 cao" in c_a.calls[1][1]
    assert st_a["extract"]["selections"] == {"1": [1, 2, 3, 4]}

    # Kịch bản B: Lượt 2 KHÔNG giảm rủi ro (0.78 -> 0.80) -> HOÀN TÁC về lượt 1
    risk_seq_rollback = iter([
        {"available": True, "rouge_fail_prob": 0.78, "rouge_high_risk": True, "top_reasons": ["Bản trích chọn dài."]},
        {"available": True, "rouge_fail_prob": 0.80, "rouge_high_risk": True, "top_reasons": ["Vẫn dài."]},
        {"available": True, "rouge_fail_prob": 0.80, "rouge_high_risk": True, "top_reasons": ["Vẫn dài."]},
    ])
    monkeypatch.setattr("tomtat.pipeline.steps.predict_file_risk_live", lambda *a, **kw: next(risk_seq_rollback))

    st_b = ws.default_state()
    c_b = _TwoStepClient(second_ids=[1, 2, 3])
    step_label_and_extract(ws, units_data, c_b, renderer, cfg, st_b)
    assert [s for s, _ in c_b.calls] == ["label_extract", "extract"]
    assert st_b["extract"]["selections"] == {"1": [1, 2, 3, 4, 5]}


def test_phase3_smart_auto_judge_selective_trigger_and_rewrite(tmp_path, make_docx, monkeypatch):
    from tomtat.llm import MockClient
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import process_file

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    cfg["judge"]["rewrite_once_if_below"] = False
    cfg["eval_opt"] = {
        "enabled": True,
        "extract_risk_retry": False,
        "smart_auto_judge": True,
        "smart_judge_rewrite": True,
    }
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    _seed_corpus_and_calibration(tmp_path / "work", cfg)

    sents = [
        f"Bản tin số {i} phản ánh tình hình phát triển năng lượng tái tạo, điện gió ngoài khơi và lưới truyền tải quốc gia trong năm 2026."
        for i in range(1, 12)
    ]
    dp_safe = make_docx(tmp_path / "input" / "S92001.docx", ["", " ".join(sents), " ".join(sents[:4]), "Tóm tắt năng lượng tái tạo."])
    dp_risky = make_docx(tmp_path / "input" / "S92002.docx", ["", " ".join(sents), " ".join(sents[:4]), "Tóm tắt năng lượng tái tạo."])

    class _CountingClient(MockClient):
        def __init__(self, c, low_first_judge: bool = False):
            super().__init__(c)
            self.steps: list[str] = []
            self.low_first_judge = low_first_judge
            self.judge_calls = 0

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.steps.append(step)
            if step == "judge":
                self.judge_calls += 1
                if self.low_first_judge and self.judge_calls == 1:
                    return LLMResult(
                        data={
                            "extract_ok": True,
                            "extract_issue": "",
                            "issues": ["[Trôi chảy] Câu còn dài -> rút gọn mạch lạc hơn."],
                            "summary": "Cần tinh chỉnh độ gọn.",
                            "relevance": 4.0,
                            "coherence": 4.0,
                            "consistency": 4.0,
                            "fluency": 4.0,
                        },
                        text="{}",
                        model="mock-judge",
                        duration_s=0.1,
                    )
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    # Kịch bản 1: Bài an toàn (geval_high_risk=False) -> KHÔNG gọi judge (0 RPD thừa)
    monkeypatch.setattr(
        "tomtat.eval_opt.calibrator.predict_file_risk_live",
        lambda *a, **kw: {
            "available": True, "stage": "full", "pass_prob": 0.94, "overall_risk": 0.06, "risk_level": "low",
            "rouge_fail_prob": 0.03, "geval_fail_prob": 0.03, "bart_fail_prob": 0.01,
            "rouge_high_risk": False, "geval_high_risk": False, "bart_high_risk": False, "top_reasons": [],
        },
    )
    c_safe = _CountingClient(cfg)
    r_safe = process_file(dp_safe, cfg, c_safe, force=True)
    assert "judge" not in c_safe.steps
    assert r_safe["state"].get("judge") is None

    # Kịch bản 2: Bài rủi ro G-Eval cao (geval_high_risk=True) -> Smart Auto-Judge kích hoạt + tự sửa 1 vòng khi điểm đầu 4.0
    monkeypatch.setattr(
        "tomtat.eval_opt.calibrator.predict_file_risk_live",
        lambda *a, **kw: {
            "available": True, "stage": "full", "pass_prob": 0.42, "overall_risk": 0.58, "risk_level": "high",
            "rouge_fail_prob": 0.05, "geval_fail_prob": 0.55, "bart_fail_prob": 0.01,
            "rouge_high_risk": False, "geval_high_risk": True, "bart_high_risk": False,
            "top_reasons": ["Rủi ro G-Eval cao."],
        },
    )
    c_risky = _CountingClient(cfg, low_first_judge=True)
    r_risky = process_file(dp_risky, cfg, c_risky, force=True)
    assert c_risky.judge_calls == 2  # vòng 1 chấm 4.0 -> tự sửa abstract -> vòng 2 chấm lại 4.62
    assert r_risky["state"]["judge"]["rewritten"] is True
    assert r_risky["state"]["judge"]["average"] >= 4.25
    assert any("[Smart Auto-Judge]" in str(f) for f in (r_risky["state"].get("flags") or []))


# ==============================================================================
# Giai đoạn 4: Web API Blueprint `eval_opt`, `/api/files` eval_risk, Budget & UI
# ==============================================================================


def test_phase4_eval_opt_web_api_end_to_end(tmp_path, make_docx, monkeypatch):
    """Giai đoạn 4: Toàn bộ API `/api/eval-opt/{status,import,analysis,calibrate,toggle,distill}` hoạt động đầy đủ (JSON & upload)."""
    import io
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    monkeypatch.setattr(cfg, "reload", lambda: None)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Trạng thái trống ban đầu
    r0 = tc.get("/api/eval-opt/status")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["corpus"]["exists"] is False
    assert d0["calibration"] is None

    # 2. Tạo 6 bài .docx đã gán nhãn + file Excel chấm điểm
    graded_dir = tmp_path / "graded_dot99"
    graded_dir.mkdir(parents=True, exist_ok=True)
    don_rows = []
    for i in range(6):
        stem = f"S9500{i}"
        sents = [
            f"Câu {j} trình bày nội dung bài mẫu {stem} về đổi mới khoa học, nông nghiệp và phát triển hạ tầng."
            for j in range(1, 12)
        ]
        is_pass = i < 4
        ext_txt = " ".join(sents[:3]) if is_pass else " ".join(sents[:5])
        abs_txt = (
            f"Bài viết {stem} tóm lược các giải pháp đổi mới khoa học, nông nghiệp và phát triển hạ tầng."
            if is_pass
            else f"Tác giả quy kết một chiều và xuyên tạc vô căn cứ về các giải pháp đổi mới khoa học {stem}."
        )
        _make_completed_docx(
            make_docx,
            graded_dir / f"{stem}.docx",
            query="",
            docs=[" ".join(sents)],
            ai_extract=" ".join(sents[:3]),
            ai_abstract="Tóm tắt mẫu khoa học nông nghiệp.",
            style="báo chí - công luận",
            extract=ext_txt,
            abstract=abs_txt,
        )
        don_rows.append((
            stem,
            "Đạt" if is_pass else "Không đạt",
            1.0,
            0.27 if is_pass else 0.45,
            0.46 if is_pass else 0.29,
            0.35,
            -1.95,
            4.65 if is_pass else 3.85,
            "" if is_pass else "rouge, geval",
            "",
        ))
    excel_p = _make_excel_report(tmp_path / "dot99.xlsx", don_rows)

    # 3. Nhập kho qua JSON + auto_calibrate=True
    r_imp = tc.post(
        "/api/eval-opt/import",
        json={
            "excel_path": str(excel_p),
            "docx_dirs": [str(graded_dir)],
            "report_name": "dot99_json",
            "sync_memory": True,
            "auto_calibrate": True,
        },
    )
    assert r_imp.status_code == 200
    d_imp = r_imp.get_json()
    assert d_imp["ok"] is True
    assert d_imp["import"]["imported_pass"] == 4
    assert d_imp["import"]["imported_fail"] == 2
    assert d_imp["calibration_run"] is not None
    assert d_imp["status"]["corpus"]["verified_pass"] == 4

    # 4. Nhập kho bổ sung qua multipart upload Excel (kiểm tra tái dùng cache SHA-256)
    excel_bytes = excel_p.read_bytes()
    r_up = tc.post(
        "/api/eval-opt/import",
        data={
            "excel": (io.BytesIO(excel_bytes), "dot99_upload.xlsx"),
            "docx_dirs": str(graded_dir),
            "report_name": "dot99_upload",
            "sync_memory": "true",
            "auto_calibrate": "false",
        },
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200
    d_up = r_up.get_json()
    assert d_up["ok"] is True
    assert d_up["import"]["cache_hits"] == 6

    # 5. Phân tích Đạt vs Trượt
    r_an = tc.get("/api/eval-opt/analysis")
    assert r_an.status_code == 200
    d_an = r_an.get_json()
    assert d_an["overview"]["verified_pass"] == 4
    assert d_an["overview"]["verified_fail"] == 2
    assert len(d_an["by_style"]) >= 1

    # 6. Hiệu chỉnh lại & Toggle bật/tắt 1-click
    r_cal = tc.post("/api/eval-opt/calibrate", json={"apply": True})
    assert r_cal.status_code == 200
    assert r_cal.get_json()["calibration"]["enabled"] is True

    r_off = tc.post("/api/eval-opt/toggle", json={"enabled": False})
    assert r_off.status_code == 200
    assert r_off.get_json()["enabled"] is False
    assert r_off.get_json()["status"]["calibration"]["enabled"] is False

    r_on = tc.post("/api/eval-opt/toggle", json={"enabled": True})
    assert r_on.status_code == 200
    assert r_on.get_json()["enabled"] is True

    # 7. Đúc kết quy tắc đối chiếu (mock) -> phải tạo cả extract_rules & judge_calibration_notes
    r_dist = tc.post("/api/eval-opt/distill", json={"mock": True})
    assert r_dist.status_code == 200
    d_dist = r_dist.get_json()
    assert d_dist["ok"] is True
    dr = d_dist["summary"]["distilled_rules"]
    assert len(dr.get("extract_rules") or []) >= 1
    assert len(dr.get("judge_calibration_notes") or []) >= 1


def test_phase4_api_files_and_predict_expose_eval_risk(tmp_path, make_docx, monkeypatch):
    """Giai đoạn 4: `/api/files` trả `eval_opt_stats` + trường `eval_pass_prob`/`eval_risk_level` cho sidebar và `/api/eval-opt/predict` rà bài live."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.web import create_app

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    cfg["eval_opt"] = {"enabled": True, "extract_risk_retry": False, "smart_auto_judge": False}
    monkeypatch.setattr(cfg, "reload", lambda: None)

    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    _seed_corpus_and_calibration(tmp_path / "work", cfg)

    sents = [
        f"Bài viết số {i} giới thiệu kế hoạch hiện đại hóa cảng biển, logistics xanh và chuỗi cung ứng xuất khẩu năm 2026."
        for i in range(1, 13)
    ]
    dp = make_docx(tmp_path / "input" / "S96001.docx", ["", " ".join(sents), " ".join(sents[:4]), "Tóm tắt logistics xanh."])
    process_file(dp, cfg, MockClient(cfg), force=True)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_files = tc.get("/api/files")
    assert r_files.status_code == 200
    df = r_files.get_json()
    assert df["eval_opt_stats"]["has_calibration"] is True
    assert df["eval_opt_stats"]["enabled"] is True
    assert df["eval_opt_stats"]["sample_count"] > 0

    row = next(r for r in df["files"] if r["file"] == "S96001.docx")
    assert row["eval_pass_prob"] is not None
    assert row["eval_risk_level"] in ("low", "medium", "high")
    assert isinstance(row["eval_risk_reasons"], list)

    r_pred = tc.get("/api/eval-opt/predict")
    assert r_pred.status_code == 200
    dp_res = r_pred.get_json()
    assert dp_res["available"] is True
    assert dp_res["counts"]["total"] == 1
    assert dp_res["items"][0]["stem"] == "S96001"

    # Khi tắt hồ sơ hiệu chỉnh -> `/api/eval-opt/predict` báo `available=False` gọn gàng
    tc.post("/api/eval-opt/toggle", json={"enabled": False})
    r_pred_off = tc.get("/api/eval-opt/predict")
    assert r_pred_off.status_code == 200
    assert r_pred_off.get_json()["available"] is False


def test_phase4_file_service_inspect_propagates_calibrated_budget(tmp_path, make_docx):
    """Giai đoạn 4: `FileService.inspect_file` phải truyền `(style, has_query, n_docs, work_dir)` vào `compute_budget`."""
    from tomtat.eval_opt.calibrator import _save_calibration, set_calibration_enabled
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    # Tạo văn bản ~1.800 từ rơi vào nhóm `1500-2499`
    sents = [
        f"Đoạn nghị luận số {i} phân tích sâu sắc các chính sách phát triển kinh tế số, chuyển đổi xanh và quản trị đô thị bền vững tại Việt Nam giai đoạn mới."
        for i in range(1, 68)
    ]
    dp = make_docx(tmp_path / "input" / "S97001.docx", ["", " ".join(sents), " ".join(sents[:10]), "Tóm tắt kinh tế số."])

    ws = FileWorkspace(tmp_path / "work", dp)
    st = ws.default_state()
    st["label"]["value"] = "chính luận"
    ws.save_state(st)

    svc = FileService(cfg)
    _, _, u_base = svc.inspect_file(dp)
    base_mid = u_base["budget"]["extract_target_mid"]

    # Ghi hồ sơ hiệu chỉnh siết `mid_scale=0.80` cho phân khúc `chính luận|1500-2499`
    _save_calibration(
        tmp_path / "work",
        {
            "schema_version": 1,
            "enabled": True,
            "sample_count": 100,
            "budget_profile": {
                "segments": {
                    "chính luận|1500-2499": {
                        "style": "chính luận",
                        "length_bucket": "1500-2499",
                        "n": 40,
                        "low_scale": 0.85,
                        "mid_scale": 0.80,
                        "high_scale": 0.80,
                    }
                }
            },
            "risk_models": {},
        },
    )
    _, _, u_cal = svc.inspect_file(dp)
    assert u_cal["budget"]["extract_target_mid"] < base_mid

    set_calibration_enabled(tmp_path / "work", False)
    _, _, u_off = svc.inspect_file(dp)
    assert u_off["budget"]["extract_target_mid"] == base_mid


def test_phase4_frontend_eval_opt_ui_and_memory_contracts():
    """Giai đoạn 4: Hợp đồng tĩnh cho giao diện Web UI `eval_opt.js`, `memory.js`, `sidebar.js`, `checks.js` và `index.html`."""
    import importlib.util

    root = Path(__file__).resolve().parent.parent
    html = (root / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    for token in (
        'id="btn-eval-opt-modal"',
        'value="__eval_high_risk__"',
        'value="__eval_warn_risk__"',
        'id="cnt-high-risk-wrap"',
        'id="eval-risk-box"',
    ):
        assert token in html, f"index.html thiếu {token}"

    eo_js = (root / "src" / "tomtat" / "web" / "static" / "modules" / "modals" / "eval_opt.js").read_text(encoding="utf-8")
    for api_tok in (
        "/api/eval-opt/status",
        "/api/eval-opt/analysis",
        "/api/eval-opt/import",
        "/api/eval-opt/calibrate",
        "/api/eval-opt/toggle",
        "/api/eval-opt/distill",
        "/api/eval-opt/predict",
    ):
        assert api_tok in eo_js, f"eval_opt.js thiếu {api_tok}"

    mem_js = (root / "src" / "tomtat" / "web" / "static" / "modules" / "modals" / "memory.js").read_text(encoding="utf-8")
    assert "txt-mem-extract-rules" in mem_js
    assert "txt-mem-judge-notes" in mem_js
    assert "extract_rules" in mem_js
    assert "judge_calibration_notes" in mem_js

    sb_js = (root / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    assert "isRowEvalHighRisk" in sb_js
    assert "badge-eval-risk" in sb_js
    assert "eval_opt_stats" in sb_js

    chk_js = (root / "src" / "tomtat" / "web" / "static" / "modules" / "editor" / "checks.js").read_text(encoding="utf-8")
    assert "eval-risk-box" in chk_js
    assert "m.eval_risk" in chk_js

    # Chạy luôn bộ kiểm tra cú pháp Node + import/export ES module của verify_guard.py
    guard_path = root / ".agents" / "verify_guard.py"
    spec = importlib.util.spec_from_file_location("verify_guard_p4", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.check_frontend_js() == []




