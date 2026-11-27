"""Tests for scripts/agent_batch.py (Direct Agent Zero-API batch workflow)."""
from __future__ import annotations

from pathlib import Path
import sys

from docx import Document

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import agent_batch  # noqa: E402
from tomtat.config import load_config  # noqa: E402
from tomtat.state import STATUS_DRAFT, STATUS_ERROR, STATUS_EXPORTED, FileWorkspace  # noqa: E402


def _make_sample_docx(path: Path, body_paras: list[str], ai_extract: str = "") -> Path:
    doc = Document()
    table = doc.add_table(rows=4, cols=1)
    table.rows[0].cells[0].text = ""
    cell_doc = table.rows[1].cells[0]
    cell_doc.text = body_paras[0]
    for p in body_paras[1:]:
        cell_doc.add_paragraph(p)
    table.rows[2].cells[0].text = ai_extract or body_paras[0]
    table.rows[3].cells[0].text = "Tóm tắt mẫu."
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def _make_cfg(tmp_path: Path):
    cfg = load_config(root=ROOT)
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(ROOT / "prompts"),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    return cfg


def _science_doc_paras() -> list[str]:
    return [
        "Vitamin D là một dưỡng chất quan trọng đóng vai trò thiết yếu đối với sức khỏe xương và hệ miễn dịch của con người.",
        "1. Nguồn cung cấp vitamin D",
        "Cơ thể tổng hợp vitamin D tại da khi tiếp xúc ánh nắng mặt trời có tia cực tím UVB và hấp thu qua thực phẩm như cá hồi, cá thu, lòng đỏ trứng.",
        "Ngoài ra, một số chế phẩm sữa và ngũ cốc được bổ sung thêm vitamin D để hỗ trợ nhóm đối tượng có nguy cơ thiếu hụt cao trong mùa đông.",
        "2. Vai trò sinh học và khuyến nghị",
        "Vitamin D tham gia trực tiếp vào quá trình hấp thu canxi và phosphor tại ruột, giúp phòng ngừa còi xương ở trẻ nhỏ và loãng xương ở người lớn tuổi.",
        "Nhiều nghiên cứu lâm sàng cho thấy trẻ dưới 12 tháng tuổi cần khoảng 400 IU mỗi ngày, trong khi người trưởng thành cần từ 600 đến 800 IU mỗi ngày.",
        "Việc xét nghiệm nồng độ vitamin D trong máu giúp bác sĩ đánh giá chính xác tình trạng thiếu hụt và chỉ định liều bổ sung phù hợp, tránh dùng quá liều kéo dài.",
    ]


def test_prepare_chunks_by_word_budget_and_skips_exported_and_suspicious(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    paras = _science_doc_paras()
    _make_sample_docx(tmp_path / "input" / "S10001.docx", paras)
    _make_sample_docx(tmp_path / "input" / "S10002.docx", paras)
    _make_sample_docx(tmp_path / "input" / "S10003.docx", paras)
    # File quá ngắn (< 35 từ) -> bị đánh dấu nghi hủy
    _make_sample_docx(tmp_path / "input" / "S10004.docx", ["Nội dung ngắn quá."])

    # Đánh dấu S10003 đã xuất -> prepare mặc định phải bỏ qua
    ws3 = FileWorkspace(cfg.work_dir, tmp_path / "input" / "S10003.docx")
    st3 = ws3.load_state()
    st3["status"] = STATUS_EXPORTED
    ws3.save_state(st3)

    manifest = agent_batch.prepare_batches(
        cfg,
        mode="pending",
        max_words=220,  # ~180 từ/file -> ép tách thành 2 lô riêng (S10001 và S10002)
        max_files=10,
    )
    assert manifest["ready_files"] == 2
    assert manifest["batch_count"] == 2
    assert manifest["exported_skipped_count"] == 1
    assert [s["stem"] for s in manifest["suspicious_skipped"]] == ["S10004"]
    for b in manifest["batches"]:
        pkt = Path(b["packet_path"])
        assert pkt.is_file()
        txt = pkt.read_text(encoding="utf-8")
        assert "[H]" in txt
        assert "Budget trích chọn:" in txt


def test_apply_heals_headings_and_saves_clean_draft(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    paras = _science_doc_paras()
    docx_p = _make_sample_docx(tmp_path / "input" / "S20001.docx", paras, ai_extract="\n".join(paras[:5]))

    # Giả lập trạng thái lỗi API cũ cần được xóa sạch khi apply
    ws = FileWorkspace(cfg.work_dir, docx_p)
    st = ws.load_state()
    st["status"] = STATUS_ERROR
    st["flags"] = ["Gọi Gemini thất bại ở bước abstract: 429 rate_limit_exceeded"]
    st["error_message"] = "429"
    ws.save_state(st)

    # Cố ý bỏ sót đề mục 2 (unit 2) và 5 (unit 5) để kiểm tra tự động phục hồi đề mục cha
    payload = {
        "S20001": {
            "style": "khoa học",
            "confidence": "cao",
            "label_reason": "Phổ biến kiến thức y khoa về vitamin D.",
            "selections": {"1": [3, 6]},
            "abstract": (
                "Vitamin D thiết yếu cho sức khỏe xương:\n"
                "- Nguồn cung cấp: Tổng hợp tại da dưới tia UVB và hấp thu qua cá hồi, cá thu, lòng đỏ trứng.\n"
                "- Vai trò: Hấp thu canxi, phosphor tại ruột, phòng ngừa còi xương và loãng xương."
            ),
        }
    }

    summary = agent_batch.apply_results(cfg, payload, strict=True)
    assert summary["failed"] == 0, summary
    assert summary["saved"] == 1
    assert summary["exported"] == 0

    st_after = ws.load_state()
    assert st_after["status"] == STATUS_DRAFT
    assert st_after["flags"] == []
    assert st_after["error_message"] is None
    assert st_after["model_used"] == "antigravity"
    assert st_after["checks"]["ok"] is True
    assert st_after["checks"]["n_warnings"] == 0
    # Đề mục 2 và 5 đã được tự động chèn vào selections
    sel = st_after["extract"]["selections"]["1"]
    assert 2 in sel and 5 in sel
    assert not (tmp_path / "output" / "S20001.docx").exists()


def test_apply_blocks_ratio_and_foreign_word_errors(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    paras = _science_doc_paras()
    _make_sample_docx(tmp_path / "input" / "S20002.docx", paras, ai_extract="\n".join(paras[:5]))

    payload = {
        "S20002": {
            "style": "khoa học",
            "selections": {"1": [2, 3, 5, 6]},
            # Cố tình chêm từ song ngữ ngoại lai 'brain (não)' và viết quá dài
            "abstract": (
                "Vitamin D rất tốt cho brain (não) và cơ thể tổng hợp vitamin D tại da khi tiếp xúc ánh nắng "
                "mặt trời có tia cực tím UVB và hấp thu qua thực phẩm như cá hồi, cá thu, lòng đỏ trứng; đồng thời "
                "tham gia trực tiếp vào quá trình hấp thu canxi và phosphor tại ruột giúp phòng ngừa còi xương và loãng xương."
            ),
        }
    }

    summary = agent_batch.apply_results(cfg, payload, strict=True)
    assert summary["failed"] == 1
    assert summary["saved"] == 0
    codes = {i["code"] for i in summary["results"][0]["issues"]}
    assert "foreign_word" in codes


def test_status_summary_counts_correctly(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    paras = _science_doc_paras()
    _make_sample_docx(tmp_path / "input" / "S30001.docx", paras)
    _make_sample_docx(tmp_path / "input" / "S30002.docx", paras)

    ws1 = FileWorkspace(cfg.work_dir, tmp_path / "input" / "S30001.docx")
    st1 = ws1.load_state()
    st1["status"] = STATUS_EXPORTED
    ws1.save_state(st1)

    info = agent_batch.collect_status_summary(cfg)
    assert info["counts"]["total"] == 2
    assert info["counts"]["exported"] == 1
    assert info["counts"]["pending"] == 1
    assert info["todo_stems"] == ["S30002"]
