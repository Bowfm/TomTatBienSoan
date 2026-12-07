"""Kiểm thử hồi quy tầng Pipeline, Prompt, Trích chọn/Đề mục/Excerpts và Kiểm tra vệ sinh văn bản."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import time

import pytest

from tomtat.config import get_api_keys, load_config
from tomtat.llm import GeminiClient, LLMError, MockClient
from tomtat.updater import PROTECTED_ENTRIES, check_update, run_update
from ._helpers import (
    PROJECT_ROOT,
    _FakeResp,
    _build_bug_095_single_para_data,
    _make_batch_cfg,
    _make_bug_073_vaccine_doc_data,
    _make_proxy_cfg,
    _run_batch_and_measure,
    _setup_version_test_env,
    read_frontend_source,
)




def test_bug_028_unescape_and_detect_literal_escapes():
    """BUG-028: unescape_escaped_newlines, find_literal_escapes và clean_abstract_text phải
    chuyển sạch `\\n` / `\\r\\n` / `\\t` viết thô thành xuống dòng thực sự ở cả đơn văn bản lẫn đa văn bản,
    nhưng không làm hỏng đường dẫn Windows hay ký hiệu vốn có trong văn bản gốc."""
    from tomtat.checks import clean_abstract_text, clean_multi_doc_abstract
    from tomtat.textutil import find_literal_escapes, unescape_escaped_newlines

    # 1. Trường hợp thực tế S89777: LLM double-escape `\\n` giữa các đoạn trong JSON
    raw_s89777 = (
        "Chẩn đoán và điều trị sớm giúp cải thiện tỷ lệ tử vong do bệnh tim mạch."
        r"\nTheo khuyến cáo của Hội Tim mạch học châu Âu, bác sĩ chẩn đoán tăng huyết áp."
        r"\nTăng huyết áp gồm 2 nhóm chính."
        r"\nĐa số trường hợp không có triệu chứng."
    )
    assert find_literal_escapes(raw_s89777) == [r"\n"]
    cleaned_s = clean_abstract_text(raw_s89777, n_docs=1)
    assert r"\n" not in cleaned_s
    assert cleaned_s.splitlines() == [
        "Chẩn đoán và điều trị sớm giúp cải thiện tỷ lệ tử vong do bệnh tim mạch.",
        "Theo khuyến cáo của Hội Tim mạch học châu Âu, bác sĩ chẩn đoán tăng huyết áp.",
        "Tăng huyết áp gồm 2 nhóm chính.",
        "Đa số trường hợp không có triệu chứng.",
    ]
    assert find_literal_escapes(cleaned_s) == []

    # 2. Hỗ trợ \\r\\n, \\n\\n, \\t, khoảng trắng quanh \\n và tiền tố tiếng Việt kết thúc bằng 'A:'
    mixed = "Mục A:" + r"\n" + "Đoạn 1. " + r"\r\n\t" + "Đoạn 2." + r"\n\n" + "Đoạn 3."
    assert set(find_literal_escapes(mixed)) >= {r"\n", r"\r\n", r"\t"}
    cleaned_mixed = unescape_escaped_newlines(mixed)
    assert "\\" not in cleaned_mixed
    assert cleaned_mixed == "Mục A:\nĐoạn 1.\nĐoạn 2.\n\nĐoạn 3."

    # 3. Đa văn bản vừa có `\\n` viết thô vừa có cụm dẫn dắt cấm dùng
    raw_multi = (
        "Bài một nêu kết quả tăng trưởng 18,5%."
        r"\nTrong chia sẻ khác, bài hai cảnh báo nguy cơ dịch bệnh."
    )
    cleaned_multi = clean_multi_doc_abstract(raw_multi, n_docs=2)
    assert r"\n" not in cleaned_multi
    assert "\n\n" in cleaned_multi
    assert "Trong chia sẻ khác" not in cleaned_multi
    assert cleaned_multi == "Bài một nêu kết quả tăng trưởng 18,5%.\n\nBài hai cảnh báo nguy cơ dịch bệnh."

    # 4. Bảo toàn đường dẫn Windows thực và token vốn có trong văn bản gốc
    win_src = r"Xem đường dẫn C:\new\test.txt và ký hiệu \nabla trong công thức."
    win_abs = r"Đọc file C:\new\test.txt và ký hiệu \nabla.\nTiếp theo kiểm tra kết quả."
    assert find_literal_escapes(win_abs, preserve_source=win_src) == [r"\n"]
    fixed_win = unescape_escaped_newlines(win_abs, preserve_source=win_src)
    assert r"C:\new\test.txt" in fixed_win
    assert r"\nabla" in fixed_win
    assert r"\nTiếp" not in fixed_win
    assert fixed_win == "Đọc file C:\\new\\test.txt và ký hiệu \\nabla.\nTiếp theo kiểm tra kết quả."


def test_bug_028_checks_pipeline_and_prompt_prevent_literal_newline_export(tmp_path, make_docx):
    """BUG-028:
    1) run_checks phải báo ERROR `literal_escape` và chặn approve/export nếu bản biên soạn còn `\\n`.
    2) Pipeline (step_abstract) phải tự làm sạch `\\n` của LLM ở cả đơn văn bản lẫn đa văn bản và xuất .docx thành nhiều đoạn sạch.
    3) process_file(..., restart=False) phải phát hiện state cũ còn `\\n` là không hợp lệ và tự sửa lại.
    4) Prompt & JSON schema không được hướng dẫn gây nhầm thành chuỗi `\\n` theo nghĩa đen.
    """
    from tomtat.checks import run_checks
    from tomtat.docx_io import load_table, row_text
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.prompts import ABSTRACT_SCHEMA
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

    # Tạo file đơn văn bản S89777 mẫu đủ dài
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    sents = [
        f"Bệnh tăng huyết áp là vấn đề sức khỏe phổ biến lần thứ {i} cần đo huyết áp định kỳ tại cơ sở y tế."
        for i in range(1, 13)
    ]
    inp = make_docx(
        tmp_path / "input" / "S89777.docx",
        ["", " ".join(sents), "AI extract", "AI abstract"],
    )

    class EscapedNewlineMockClient(MockClient):
        def _mock_label(self, ctx, attempt):
            return {
                "label": "khoa học",
                "per_doc": [{"doc": 1, "label": "khoa học", "reason": "Y khoa"}],
                "confidence": "cao",
                "reason": "Khoa học y khoa",
            }

        def _mock_abstract(self, ctx, attempt):
            return {
                "abstract": (
                    "Bệnh tăng huyết áp là vấn đề sức khỏe phổ biến lần thứ 1 cần đo huyết áp định kỳ."
                    r"\nBệnh tăng huyết áp là vấn đề sức khỏe phổ biến lần thứ 2 cần đo huyết áp định kỳ."
                ),
                "note": "Trả về có chủ đích ký tự \\n để kiểm thử cơ chế tự làm sạch.",
            }

    # 1. Kiểm tra trực tiếp run_checks + approve_and_export chặn `\\n` chưa sửa
    svc = FileService(cfg)
    _, _, units = svc.inspect_file(inp)
    bad_abs = (
        "Bệnh tăng huyết áp là vấn đề sức khỏe phổ biến lần thứ 1 cần đo huyết áp định kỳ."
        r"\nBệnh tăng huyết áp là vấn đề sức khỏe phổ biến lần thứ 2 cần đo huyết áp định kỳ."
    )
    chk_bad = run_checks(units, "khoa học", units["docs"][0]["units"][0]["text"] + " " + units["docs"][0]["units"][1]["text"] + " " + units["docs"][0]["units"][2]["text"] + " " + units["docs"][0]["units"][3]["text"], bad_abs, cfg)
    assert any(i.code == "literal_escape" and i.level == "error" for i in chk_bad.errors)

    # 2. Pipeline chạy với LLM trả về `\\n` -> tự làm sạch thành xuống dòng thật, không lỗi, xuất .docx sạch
    out = process_file(inp, cfg, EscapedNewlineMockClient(cfg), force=True, restart=True)
    st = out["state"]
    assert st["checks"]["ok"] is True
    assert r"\n" not in st["abstract"]["text"]
    assert "\n" in st["abstract"]["text"]

    app_res = svc.approve_and_export(
        "S89777",
        style=st["label"]["value"],
        extract=st["extract"]["text"],
        abstract=st["abstract"]["text"],
        confirmed_warnings=True,
    )
    assert app_res["ok"] is True
    out_docx = tmp_path / "output" / "S89777.docx"
    _, _, rows = load_table(out_docx)
    assert r"\n" not in row_text(rows[-1])
    assert len([ln for ln in rows[-1] if ln.strip()]) == 2

    # Nếu cố ý save_draft có `\\n` -> approve_and_export bắt buộc từ chối
    svc.save_draft("S89777", st["label"]["value"], st["extract"]["text"], bad_abs)
    blocked = svc.approve_and_export(
        "S89777",
        style=st["label"]["value"],
        extract=st["extract"]["text"],
        abstract=bad_abs,
        confirmed_warnings=True,
    )
    assert blocked["ok"] is False
    assert any(i["code"] == "literal_escape" for i in blocked["checks"]["issues"])

    # 3. Nếu state cũ trên đĩa còn dính `\\n`, process_file(..., restart=False) phải tự nhận ra lỗi và sửa lại
    ws = FileWorkspace(cfg.work_dir, inp)
    st_dirty = ws.load_state()
    st_dirty["abstract"]["text"] = bad_abs
    st_dirty["status"] = "da_co_nhap"
    ws.save_state(st_dirty)
    resumed = process_file(inp, cfg, EscapedNewlineMockClient(cfg), force=True, restart=False)
    assert r"\n" not in resumed["state"]["abstract"]["text"]
    assert resumed["state"]["checks"]["ok"] is True

    # 4. Kiểm tra hợp đồng prompt & schema
    abs_prompt = (PROJECT_ROOT / "prompts" / "abstract.md").read_text(encoding="utf-8")
    assert "KHÔNG viết hai ký tự `\\n` theo nghĩa đen" in abs_prompt
    assert "KHÔNG viết chuỗi ký tự `\\n\\n` theo nghĩa đen" in abs_prompt
    desc = ABSTRACT_SCHEMA["properties"]["abstract"]["description"]
    assert "các đoạn cách nhau bằng \\n" not in desc
    assert "xuống dòng thực sự" in desc


def test_bug_032_judge_step_model_routing_and_config_contract(tmp_path, monkeypatch):
    """BUG-032: judge có thể tách model riêng (model_by_step) sang Flash-Lite 500 RPD/key mà không ăn quota model chính."""
    from tomtat.llm import get_rpd_status

    cfg = load_config()
    cfg.validate(raise_on_error=True)
    g = cfg["gemini"]
    assert g["model_by_step"]["judge"] == "gemini-3.5-flash-lite"
    assert g["fallback_models_by_step"]["judge"] == ["gemini-3.1-flash-lite"]
    assert cfg["judge"]["only_if_checks_ok"] is True

    for m in [g["model_by_step"]["judge"], *g["fallback_models_by_step"]["judge"]]:
        assert m in g["rpd_limits"]
        assert m in g["rpm_limits"]
        assert m in g["min_interval_s"]

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-01-01")
    keys = ["bad_key", "good_key"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0

    client = GeminiClient(cfg, keys)
    assert client.models_chain_for_step("judge") == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert client.models_chain_for_step("abstract")[0] == "gemini-4-hydrogen"

    # Trường hợp chỉ đặt model_by_step mà không đặt fallback_models_by_step -> tự cắt từ chuỗi chính, không nhảy ngược lên model đắt
    m_only, chains_only = GeminiClient._normalize_step_model_maps(
        {"model_by_step": {"judge": "gemini-3.5-flash-lite"}},
        ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    )
    assert m_only == {"judge": "gemini-3.5-flash-lite"}
    assert chains_only["judge"] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    client_map: dict[str, object] = {}
    called_models: list[tuple[str, str]] = []

    class Err401(Exception):
        status_code = 401

    class Err404(Exception):
        status_code = 404

    def fake_get(k: str):
        return client_map.setdefault(k, object())

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        called_models.append((k, model_name))
        if k == "bad_key":
            raise Err401("API key not valid")
        if step == "judge" and model_name == "gemini-3.5-flash-lite":
            raise Err404("Temporary unavailable")
        return '{"issues": [], "summary": "OK", "relevance": 4.5, "coherence": 4.5, "consistency": 5.0, "fluency": 4.5}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    res = client.generate_json(step="judge", system="", prompt="p", schema={})
    assert res.model == "gemini-3.1-flash-lite"
    # judge tuyệt đối không gọi gemini-4-hydrogen / 3.8 / 3.6
    assert all(m in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite") for _, m in called_models)
    # bad_key gặp 401 phải bị khóa trên toàn bộ model đã cấu hình
    for m in client._all_configured_models():
        assert ("bad_key", m) in client._exhausted

    # sync_config cập nhật nóng model_by_step & get_rpd_status hiển thị thêm model riêng nếu khác chuỗi chung
    cfg["gemini"]["model_by_step"]["judge"] = "gemini-3.1-flash-lite"
    cfg["gemini"]["fallback_models_by_step"]["judge"] = []
    client.sync_config(cfg)
    assert client.models_chain_for_step("judge") == ["gemini-3.1-flash-lite"]

    cfg_extra = load_config()
    cfg_extra["paths"] = {"work": str(tmp_path / "work2")}
    cfg_extra["gemini"]["model_by_step"] = {"judge": "gemini-3.6-flash"}
    cfg_extra["gemini"]["fallback_models"] = ["gemini-3.5-flash-lite"]
    rpd_models = [row["model"] for row in get_rpd_status(cfg_extra, api_keys=["k1"])]
    assert "gemini-3.6-flash" in rpd_models


def test_bug_032_judge_schema_reasoning_before_score_and_prompt_context():
    """BUG-032: JUDGE_SCHEMA phải đặt issues/summary trước 4 điểm số và judge.md hỗ trợ đủ rubric, query, đa văn bản."""
    from tomtat.prompts import JUDGE_SCHEMA, PromptRenderer

    prop_keys = list(JUDGE_SCHEMA["properties"].keys())
    req_keys = list(JUDGE_SCHEMA["required"])
    score_keys = ("relevance", "coherence", "consistency", "fluency")
    for list_keys in (prop_keys, req_keys):
        assert list_keys.index("issues") < min(list_keys.index(k) for k in score_keys)
        assert list_keys.index("summary") < min(list_keys.index(k) for k in score_keys)

    cfg = load_config()
    renderer = PromptRenderer(cfg.prompts_dir)
    rendered_multi = renderer.render(
        "judge.md",
        style="báo chí - công luận",
        style_guide=renderer.style_guide("báo chí - công luận"),
        docs=[{"n": 1}, {"n": 2}],
        query="Tác động của chính sách thuế mới là gì?",
        extract="Trích chọn mẫu.",
        abstract="Đoạn 1.\n\nĐoạn 2.",
        abstract_words=4,
        source_text="Văn bản gốc mẫu.",
    )
    assert "CÂU TRUY VẤN (QUERY)" in rendered_multi
    assert "Tác động của chính sách thuế mới là gì?" in rendered_multi
    assert "ĐA VĂN BẢN (2 văn bản độc lập)" in rendered_multi
    assert "KHÔNG được trừ điểm `coherence`" in rendered_multi
    assert "THANG ĐIỂM NEO RÕ" in rendered_multi

    rendered_single = renderer.render(
        "judge.md",
        style="khoa học",
        style_guide=renderer.style_guide("khoa học"),
        docs=[{"n": 1}],
        query="",
        extract="Trích chọn.",
        abstract="Biên soạn.",
        abstract_words=2,
        source_text="Nguồn.",
    )
    assert "Đơn văn bản" in rendered_single
    assert "CÂU TRUY VẤN (QUERY)" not in rendered_single
    assert "QUY TẮC RIÊNG CHO ĐA VĂN BẢN" not in rendered_single


def test_bug_032_step_judge_passes_query_docs_and_respects_checks_gate(tmp_path):
    """BUG-032: step_judge truyền query/docs, lưu model_used, làm sạch cờ cũ và process_file tôn trọng only_if_checks_ok."""
    from tomtat.llm.base import BaseClient, LLMResult
    from tomtat.pipeline import process_file, step_judge
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False
    cfg["combine_label_extract"] = False

    sample = cfg.root / "samples" / "M54629.docx"
    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    inp.write_bytes(sample.read_bytes())

    class SpyJudgeClient(BaseClient):
        def __init__(self, fail_abstract: bool = False):
            self.fail_abstract = fail_abstract
            self.calls: list[str] = []
            self.judge_prompts: list[str] = []
            self.next_judge_scores = {
                "issues": ["[Tính nhất quán] Suy diễn nhẹ -> Bám sát gốc"],
                "summary": "Nhất quán còn vướng 1 chi tiết.",
                "relevance": 6.0,      # cố tình vượt biên để kiểm tra clamp 5.0
                "coherence": 4.0,
                "consistency": 3.0,
                "fluency": 4.0,
            }

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls.append(step)
            if step == "label":
                return LLMResult(
                    data={"label": "báo chí - công luận", "per_doc": [], "confidence": "cao", "reason": "ok"},
                    text="{}",
                    model="gemini-4-hydrogen",
                )
            if step == "extract":
                data = context["data"]
                sels = [{"doc": d["n"], "ids": [u["id"] for u in d["units"][:2]]} for d in data["docs"]]
                return LLMResult(data={"selections": sels, "note": "ok"}, text="{}", model="gemini-4-hydrogen")
            if step == "abstract":
                if self.fail_abstract:
                    # Viết dài quá tỷ lệ 70% để checks.ok == False
                    long_txt = " ".join(["từ"] * 500)
                    return LLMResult(data={"abstract": long_txt, "note": "too long"}, text="{}", model="gemini-4-hydrogen")
                return LLMResult(data={"abstract": "Tóm tắt ngắn gọn.", "note": "ok"}, text="{}", model="gemini-4-hydrogen")
            if step == "judge":
                self.judge_prompts.append(prompt)
                return LLMResult(
                    data=dict(self.next_judge_scores),
                    text="{}",
                    model="gemini-3.5-flash-lite",
                )
            raise AssertionError(step)

    # 1. Nếu bản biên soạn không đạt checks.ok -> process_file KHÔNG gọi judge lãng phí RPD
    bad_client = SpyJudgeClient(fail_abstract=True)
    out_bad = process_file(inp, cfg, bad_client, force=True, restart=True)
    assert out_bad["state"]["checks"]["ok"] is False
    assert out_bad["state"]["judge"] is None
    assert "judge" not in bad_client.calls

    # 2. Nhưng bấm chạy riêng AI: Chấm G-Eval (only_step="judge") vẫn phải chạy được và lưu model_used
    out_manual = process_file(inp, cfg, bad_client, only_step="judge")
    st_j = out_manual["state"]["judge"]
    assert st_j is not None
    assert st_j["model_used"] == "gemini-3.5-flash-lite"
    assert st_j["relevance"] == 5.0  # clamped từ 6.0 -> 5.0
    assert st_j["average"] == 4.0
    assert any(f.startswith("Điểm G-Eval tự chấm (4.0)") for f in out_manual["state"]["flags"])

    # 3. Khi chạy lại step_judge đạt >= 4.25 -> cờ điểm thấp cũ (4.0) phải bị dọn sạch, query & đa văn bản được truyền vào prompt
    ws = FileWorkspace(cfg.work_dir, inp)
    units_data = ws.load_units()
    units_data["query"] = "Câu hỏi kiểm thử đặc thù 2026"
    st_cur = ws.load_state()
    st_cur["flags"].append("Bỏ qua bước tự chấm G-Eval do lỗi trước đó.")
    bad_client.next_judge_scores = {
        "issues": [],
        "summary": "Tốt toàn diện.",
        "relevance": 4.5,
        "coherence": 4.5,
        "consistency": 5.0,
        "fluency": 4.5,
    }
    step_judge(ws, units_data, bad_client, PromptRenderer(cfg.prompts_dir), cfg, st_cur)
    assert st_cur["judge"]["average"] == 4.62
    assert st_cur["judge"]["model_used"] == "gemini-3.5-flash-lite"
    assert not any("G-Eval" in f for f in st_cur["flags"])
    assert "Câu hỏi kiểm thử đặc thù 2026" in bad_client.judge_prompts[-1]

    # 4. Kiểm tra hợp đồng hiển thị model_badge_judge trên giao diện
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    assert 'id="model-badge-judge"' in html
    assert 'setStepBadge("model-badge-judge"' in editor_js
    assert "G-Eval: ${mJudge}" in editor_js


def test_bug_053_unescape_and_detect_html_entities_br_and_unicode_escapes():
    """BUG-053: find_literal_escapes, unescape_escaped_newlines và clean_abstract_text phải phát hiện và làm sạch
    thực thể HTML/XML (`&#10;`, `&#13;&#10;`, `&#x0A;`, `&amp;#10;`, `&nbsp;`, `&lt;`, `&gt;`, `&amp;`, `&quot;`),
    thẻ `<br>`/`<br/>` và mã thoát Unicode (`\\u000a`, `\\u000d`) ở cả đơn/đa văn bản, đồng thời bảo toàn văn bản
    thường (`R&D`, `Apgar < 3`) và các thực thể vốn có trong văn bản gốc."""
    from tomtat.checks import clean_abstract_text, clean_multi_doc_abstract
    from tomtat.textutil import find_literal_escapes, unescape_escaped_newlines

    # 1. Trường hợp thực tế S87118: LLM xuất `&#10;` và `&#10;&#10;` thay cho xuống dòng
    raw_s87118 = (
        "Chẩn đoán ngạt và hướng xử trí:&#10;"
        "- Dựa vào chỉ số Apgar: Apgar < 3 điểm cần hồi sức ngay.&#10;"
        "- Dựa vào lâm sàng: tuân thủ ABCD.&#10;&#10;"
        "Một số thao tác hồi sức ngạt:&#10;"
        "- Làm thông đường thở."
    )
    assert find_literal_escapes(raw_s87118) == ["&#10;"]
    cleaned_s = clean_abstract_text(raw_s87118, n_docs=1)
    assert "&#10;" not in cleaned_s
    assert cleaned_s == (
        "Chẩn đoán ngạt và hướng xử trí:\n"
        "- Dựa vào chỉ số Apgar: Apgar < 3 điểm cần hồi sức ngay.\n"
        "- Dựa vào lâm sàng: tuân thủ ABCD.\n\n"
        "Một số thao tác hồi sức ngạt:\n"
        "- Làm thông đường thở."
    )
    assert find_literal_escapes(cleaned_s) == []

    # 2. Hỗ trợ CRLF entity (`&#13;&#10;` -> 1 dòng mới, không nhân đôi), hex (`&#x0A;`),
    # double-encoded (`&amp;#10;`), `<br/>`, `&nbsp;`, `&lt;`, `&gt;`, `&quot;`, `\u000a`
    mixed = (
        "Mục 1:&#13;&#10;"
        "- Ý A &lt; 3 &amp; &gt; 1&#x0A;"
        "- Ý B &nbsp; &quot;chuẩn&quot;&amp;#10;"
        "Mục 2:<br />- Ý C" + r"\u000a" + "- Ý D"
    )
    found_mixed = set(find_literal_escapes(mixed))
    assert {"&#13;", "&#10;", "&lt;", "&amp;", "&gt;", "&#x0A;", "&nbsp;", "&quot;", "<br />", r"\u000a"} <= found_mixed
    cleaned_mixed = unescape_escaped_newlines(mixed)
    assert cleaned_mixed == (
        "Mục 1:\n"
        "- Ý A < 3 & > 1\n"
        '- Ý B "chuẩn"\n'
        "Mục 2:\n"
        "- Ý C\n"
        "- Ý D"
    )
    assert find_literal_escapes(cleaned_mixed) == []

    # 3. Đa văn bản dùng `&#10;` / `<br>` kèm từ dẫn dắt cấm dùng
    raw_multi = "Bài một phân tích chỉ số Apgar.&#10;Trong chia sẻ khác, bài hai nêu phác đồ hồi sức.<br/>Đoạn ba."
    cleaned_multi = clean_multi_doc_abstract(raw_multi, n_docs=2)
    assert "&#10;" not in cleaned_multi and "<br" not in cleaned_multi
    assert "Trong chia sẻ khác" not in cleaned_multi
    assert cleaned_multi == "Bài một phân tích chỉ số Apgar.\n\nBài hai nêu phác đồ hồi sức.\n\nĐoạn ba."

    # 4. Không báo nhầm văn bản tiếng Việt thường có `&`, `<`, `>`, `;`
    normal_vn = "Ngân sách R&D tăng > 15% và Apgar < 3 điểm; công ty AT&T; chi phí A & B giảm."
    assert find_literal_escapes(normal_vn) == []
    assert unescape_escaped_newlines(normal_vn) == normal_vn

    # 5. Bảo toàn thực thể/thẻ vốn xuất hiện nguyên văn trong văn bản gốc (`preserve_source`)
    src_xml = "Tài liệu hướng dẫn XML mô tả thực thể &#10;, &amp; và thẻ <br/> cùng mã \\u000a."
    abs_xml = "XML dùng thực thể &#10;, &amp; và thẻ <br/> cùng mã \\u000a.&#x0A;Dòng mới do LLM tự mã hóa."
    assert find_literal_escapes(abs_xml, preserve_source=src_xml) == ["&#x0A;"]
    cleaned_xml = unescape_escaped_newlines(abs_xml, preserve_source=src_xml)
    assert "&#10;" in cleaned_xml and "&amp;" in cleaned_xml and "<br/>" in cleaned_xml and r"\u000a" in cleaned_xml
    assert "&#x0A;" not in cleaned_xml
    assert cleaned_xml.endswith("\nDòng mới do LLM tự mã hóa.")


def test_bug_053_checks_pipeline_and_prompt_block_html_entity_newlines(tmp_path, make_docx):
    """BUG-053:
    1) run_checks phải báo ERROR `literal_escape` và chặn approve/export nếu bản biên soạn còn `&#10;` / `<br>`.
    2) Pipeline (step_abstract) phải tự làm sạch `&#10;` thành xuống dòng thực và xuất .docx thành nhiều đoạn sạch.
    3) process_file(..., restart=False) phải phát hiện state cũ còn `&#10;` là không hợp lệ và tự sửa lại.
    4) Prompt (abstract.md, judge.md) và ABSTRACT_SCHEMA phải nghiêm cấm rõ `&#10;` và `<br>`.
    """
    from tomtat.checks import run_checks
    from tomtat.docx_io import load_table, row_text
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.prompts import ABSTRACT_SCHEMA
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
    sents = [
        f"Hồi sức ngạt sau sinh lần thứ {i} dựa vào chỉ số Apgar và nguyên tắc ABCD để xử trí kịp thời."
        for i in range(1, 13)
    ]
    inp = make_docx(
        tmp_path / "input" / "S87118.docx",
        ["", " ".join(sents), "AI extract", "AI abstract"],
    )

    class HtmlEntityNewlineMockClient(MockClient):
        def _mock_label(self, ctx, attempt):
            return {
                "label": "khoa học",
                "per_doc": [{"doc": 1, "label": "khoa học", "reason": "Y khoa"}],
                "confidence": "cao",
                "reason": "Khoa học y khoa",
            }

        def _mock_abstract(self, ctx, attempt):
            return {
                "abstract": (
                    "Chẩn đoán ngạt và hướng xử trí:&#10;"
                    "- Hồi sức ngạt sau sinh lần thứ 1 dựa vào chỉ số Apgar và nguyên tắc ABCD.&#10;&#10;"
                    "Thao tác hồi sức:&#10;"
                    "- Hồi sức ngạt sau sinh lần thứ 2 để xử trí kịp thời."
                ),
                "note": "Trả về có chủ đích &#10; để kiểm thử tự làm sạch.",
            }

    svc = FileService(cfg)
    _, _, units = svc.inspect_file(inp)
    ext_sample = " ".join(u["text"] for u in units["docs"][0]["units"][:4])
    bad_abs = (
        "Chẩn đoán ngạt và hướng xử trí:&#10;"
        "- Hồi sức ngạt sau sinh lần thứ 1 dựa vào chỉ số Apgar và nguyên tắc ABCD."
    )

    # 1. run_checks báo ERROR literal_escape khi còn `&#10;`
    chk_bad = run_checks(units, "khoa học", ext_sample, bad_abs, cfg)
    assert any(i.code == "literal_escape" and i.level == "error" for i in chk_bad.errors)

    # 2. Pipeline tự làm sạch `&#10;` -> xuống dòng thật, không lỗi, xuất .docx thành nhiều đoạn sạch
    out = process_file(inp, cfg, HtmlEntityNewlineMockClient(cfg), force=True, restart=True)
    st = out["state"]
    assert st["checks"]["ok"] is True
    assert "&#10;" not in st["abstract"]["text"]
    assert "\n\n" in st["abstract"]["text"]

    app_res = svc.approve_and_export(
        "S87118",
        style=st["label"]["value"],
        extract=st["extract"]["text"],
        abstract=st["abstract"]["text"],
        confirmed_warnings=True,
    )
    assert app_res["ok"] is True
    out_docx = tmp_path / "output" / "S87118.docx"
    _, _, rows = load_table(out_docx)
    assert "&#10;" not in row_text(rows[-1])
    assert len([ln for ln in rows[-1] if ln.strip()]) == 4

    # Cố ý lưu nháp còn `&#10;` -> approve_and_export bắt buộc chặn
    svc.save_draft("S87118", st["label"]["value"], st["extract"]["text"], bad_abs)
    blocked = svc.approve_and_export(
        "S87118",
        style=st["label"]["value"],
        extract=st["extract"]["text"],
        abstract=bad_abs,
        confirmed_warnings=True,
    )
    assert blocked["ok"] is False
    assert any(i["code"] == "literal_escape" for i in blocked["checks"]["issues"])

    # 3. State cũ trên đĩa còn dính `&#10;` -> process_file(..., restart=False) phải phát hiện lỗi và sửa lại
    ws = FileWorkspace(cfg.work_dir, inp)
    st_dirty = ws.load_state()
    st_dirty["abstract"]["text"] = bad_abs
    st_dirty["status"] = "da_co_nhap"
    ws.save_state(st_dirty)
    resumed = process_file(inp, cfg, HtmlEntityNewlineMockClient(cfg), force=True, restart=False)
    assert "&#10;" not in resumed["state"]["abstract"]["text"]
    assert resumed["state"]["checks"]["ok"] is True

    # 4. Hợp đồng prompt & schema cấm thực thể HTML/XML và thẻ <br>
    abs_prompt = (PROJECT_ROOT / "prompts" / "abstract.md").read_text(encoding="utf-8")
    judge_prompt = (PROJECT_ROOT / "prompts" / "judge.md").read_text(encoding="utf-8")
    assert "&#10;" in abs_prompt and "<br>" in abs_prompt
    assert "&#10;" in judge_prompt and "<br>" in judge_prompt
    assert "&#10;" in ABSTRACT_SCHEMA["properties"]["abstract"]["description"]


def test_bug_055_extract_local_trim_and_no_soft_band_retry(tmp_path, make_docx):
    """BUG-055:
    1) Khi AI chọn > 50% số từ ở lần 1, step_extract tự cắt tỉa cục bộ về <= 50% (mục tiêu <= 45%),
       giữ đúng thứ tự gốc và bảo toàn đại diện từng văn bản ở đa văn bản -> CHỈ TỐN 1 LƯỢT GỌI AI.
    2) Khi AI chọn nằm trong chuẩn cứng 10%–50% nhưng ngoài ngưỡng mềm 20%–45% (vd 47%),
       step_extract KHÔNG retry oan.
    3) Cấu hình mặc định đặt max_attempts=2 cho extract/abstract và biên mục tiêu 0.48–0.60
       (vẫn giữ bất biến B/T <= 0.70, allow_longer_below_words = 0).
    """
    from tomtat.llm.base import BaseClient, LLMResult
    from tomtat.pipeline import step_extract, step_inspect
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    assert cfg["extract"]["max_attempts"] == 2
    assert cfg["abstract"]["max_attempts"] == 2
    assert cfg["abstract"]["short_target_low"] == 0.48
    assert cfg["abstract"]["short_target_high"] == 0.60
    assert cfg["abstract"]["ratio_limit"] == 0.70
    assert cfg["abstract"]["allow_longer_below_words"] == 0

    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    # Tạo file đa văn bản (2 văn bản, mỗi văn bản 20 câu đều ~14 từ -> tổng ~560 từ)
    doc1 = " ".join(
        f"Báo cáo kinh tế quý {i} ghi nhận sản lượng nông nghiệp và công nghiệp tăng ổn định tại vùng đồng bằng."
        for i in range(1, 21)
    )
    doc2 = " ".join(
        f"Chương trình chuyển đổi số giai đoạn {i} hỗ trợ doanh nghiệp địa phương mở rộng hạ tầng dữ liệu."
        for i in range(1, 21)
    )
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    p = make_docx(tmp_path / "input" / "M55001.docx", ["", doc1, doc2, "", ""])
    ws = FileWorkspace(cfg.work_dir, p)
    st = ws.load_state()
    units_data = step_inspect(ws, cfg, st)
    renderer = PromptRenderer(cfg.prompts_dir)

    class OversizedExtractClient(BaseClient):
        model = "fake-extract"

        def __init__(self, c):
            super().__init__(c)
            self.calls = 0

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls += 1
            # Cố tình chọn 16/20 câu mỗi văn bản (~80% tổng số từ, vượt xa trần 50%)
            return LLMResult(
                data={
                    "selections": [
                        {"doc": 1, "ids": list(range(1, 17))},
                        {"doc": 2, "ids": list(range(1, 17))},
                    ],
                    "note": "Chọn nhiều câu.",
                },
                text="{}",
                usage={},
                duration_s=0.1,
                model=self.model,
            )

    client1 = OversizedExtractClient(cfg)
    step_extract(ws, units_data, client1, renderer, cfg, st)
    assert client1.calls == 1, "Extract vượt 50% phải được cắt tỉa cục bộ ngay lần 1, không gọi lại AI."
    ext = st["extract"]
    assert ext["trimmed_local"] is True
    assert 0.10 <= ext["compress"] <= 0.50
    assert ext["selections"]["1"] and ext["selections"]["2"]
    assert ext["selections"]["1"] == sorted(ext["selections"]["1"])
    assert ext["selections"]["2"] == sorted(ext["selections"]["2"])

    # Trường hợp 2: AI chọn 47.5% (đạt chuẩn cứng <= 50%, chỉ vượt ngưỡng mềm 45%) -> KHÔNG retry
    class SoftHighExtractClient(BaseClient):
        model = "fake-soft"

        def __init__(self, c):
            super().__init__(c)
            self.calls = 0

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls += 1
            # Chọn 10 câu văn bản 1 + 9 câu văn bản 2 = 19/40 câu (~47.5%)
            return LLMResult(
                data={
                    "selections": [
                        {"doc": 1, "ids": list(range(1, 11))},
                        {"doc": 2, "ids": list(range(1, 10))},
                    ],
                    "note": "47.5%",
                },
                text="{}",
                usage={},
                duration_s=0.1,
                model=self.model,
            )

    client2 = SoftHighExtractClient(cfg)
    st2 = ws.load_state()
    step_extract(ws, units_data, client2, renderer, cfg, st2)
    assert client2.calls == 1, "Extract ở mức ~47.5% (<= 50%) không được ép retry vì ngưỡng mềm 45%."
    assert st2["extract"]["trimmed_local"] is False
    assert 0.45 < st2["extract"]["compress"] <= 0.50


def test_bug_055_geval_heuristic_ignores_extract_errors_and_avoids_useless_abstract_retry(tmp_path, make_docx):
    """BUG-055: Lỗi ở bước extract (như compress_high, rouge2_low, suspicious_file) tuyệt đối không
    được trừ điểm vào estimate_geval_heuristic của abstract hay ép _generate_abstract_loop chạy lại."""
    from tomtat.checks import needs_retry, run_checks
    from tomtat.llm.base import BaseClient, LLMResult
    from tomtat.pipeline import step_abstract, step_inspect
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import assemble_extract

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    sents = [
        f"Ngày {i} tháng 6 năm 2026, nhóm nghiên cứu y học công bố phác đồ điều trị dinh dưỡng mới giúp ổn định chỉ số đường huyết."
        for i in range(1, 13)
    ]
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    p = make_docx(tmp_path / "input" / "S55002.docx", ["", " ".join(sents), "", ""])
    ws = FileWorkspace(cfg.work_dir, p)
    st = ws.load_state()
    units_data = step_inspect(ws, cfg, st)

    # Cố tình dựng extract bị compress_high (9/12 câu = 75% > 50%)
    oversized_ext, _ = assemble_extract(units_data, {1: list(range(1, 10))})
    good_abs = (
        "Nhóm nghiên cứu y học công bố phác đồ điều trị dinh dưỡng mới trong tháng 6 năm 2026 "
        "nhằm giúp ổn định chỉ số đường huyết cho người bệnh. Phác đồ được triển khai liên tục "
        "qua nhiều ngày với kết quả ghi nhận rõ rệt về cải thiện chỉ số đường huyết và độ an toàn "
        "trong thực hành lâm sàng nghiên cứu y học hiện nay tại các cơ sở điều trị chuyên khoa."
    )
    chk = run_checks(units_data, "khoa học", oversized_ext, good_abs, cfg)
    assert any(i.code == "compress_high" and i.target == "extract" for i in chk.errors)
    assert not any(i.code == "geval_low" for i in chk.errors)
    assert chk.metrics["geval_est"] >= 4.25
    assert needs_retry(chk, cfg, target="abstract") is False

    # Chạy step_abstract trên extract bị lỗi compress_high -> chỉ gọi AI ĐÚNG 1 LẦN
    st["label"] = {"value": "khoa học", "confidence": "cao"}
    st["extract"] = {"selections": {"1": list(range(1, 10))}, "text": oversized_ext, "words": chk.metrics["extract_words"]}

    class GoodAbstractClient(BaseClient):
        model = "fake-abs"

        def __init__(self, c):
            super().__init__(c)
            self.calls = 0

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            self.calls += 1
            return LLMResult(
                data={"abstract": good_abs, "note": "ok"},
                text="{}",
                usage={},
                duration_s=0.1,
                model=self.model,
            )

    client = GoodAbstractClient(cfg)
    step_abstract(ws, units_data, client, PromptRenderer(cfg.prompts_dir), cfg, st)
    assert client.calls == 1, "Abstract hợp lệ không được chạy lại chỉ vì extract bị compress_high."


def test_bug_055_compact_prompts_merged_source_label_sampling_and_skip_oversized_prev(tmp_path, make_docx):
    """BUG-055:
    1) source_text_for_label giữ nguyên bài ngắn và rút gọn bài dài (đầu+giữa+cuối).
    2) annotated_source_text gộp extract đánh dấu `【...】` trên source_text (tránh dán lặp 2 lần ở abstract & judge),
       fallback khi sửa tay extract hoặc văn bản gốc sẵn có `【`/`】`, và clean_abstract_text gỡ `【`/`】` nếu LLM lỡ chép.
    3) Retry abstract KHÔNG nhồi `previous_abstract` khi bản nháp cũ dài > 90% bản trích chọn (tránh phình prompt & lặp dài),
       nhưng vẫn giữ `previous_abstract` khi bản nháp cũ chỉ vượt nhẹ (<= 90%).
    4) Import trực tiếp `tomtat.units` trong tiến trình mới không gây circular ImportError.
    """
    import subprocess
    import sys
    from tomtat.checks import clean_abstract_text
    from tomtat.llm.base import BaseClient, LLMResult
    from tomtat.pipeline import step_abstract, step_inspect, step_judge, step_label
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import (
        annotated_source_text,
        assemble_extract,
        source_text,
        source_text_for_label,
    )

    # 1. Không còn circular import khi import tomtat.units đầu tiên
    proc = subprocess.run(
        [sys.executable, "-c", "from tomtat.units import trim_extract_selections, annotated_source_text, source_text_for_label; print('OK')"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0 and "OK" in proc.stdout, f"Circular import regression:\n{proc.stderr}"

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }

    # Tạo văn bản dài ~2400 từ (120 câu x 20 từ) để kiểm chứng rút gọn label & gộp source
    long_sents = [
        f"Mục nghiên cứu số {i} phân tích chi tiết cơ chế dinh dưỡng cân bằng ngũ cốc nguyên cám và rau củ sạch tự nhiên."
        for i in range(1, 121)
    ]
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    p = make_docx(tmp_path / "input" / "S55003.docx", ["", " ".join(long_sents), "", "Gợi ý biên soạn rất ngắn."])
    ws = FileWorkspace(cfg.work_dir, p)
    st = ws.load_state()
    units_data = step_inspect(ws, cfg, st)

    # Kiểm tra rút gọn label
    full_src = source_text(units_data)
    sampled_src = source_text_for_label(units_data, max_words_per_doc=600)
    assert len(sampled_src) < len(full_src) * 0.45
    assert "lược bớt" in sampled_src
    assert "Mục nghiên cứu số 1 " in sampled_src
    assert "Mục nghiên cứu số 120 " in sampled_src

    # Kiểm tra gộp annotated_source_text và fallback
    sel = {1: list(range(1, 41))}
    ext_txt, _ = assemble_extract(units_data, sel)
    merged = annotated_source_text(units_data, sel, extract_text=ext_txt)
    assert "【" in merged and "】" in merged
    assert len(merged) < len(full_src) + len(ext_txt)
    assert annotated_source_text(units_data, sel, extract_text="Nội dung đã sửa tay khác hoàn toàn.") == ""

    # Kiểm tra clean_abstract_text gỡ dấu đánh dấu nếu không có trong nguồn
    assert clean_abstract_text("Tóm tắt 【ý chính】 rất gọn.", n_docs=1, preserve_source="Văn bản gốc bình thường.") == "Tóm tắt ý chính rất gọn."
    assert clean_abstract_text("Giữ 【ký hiệu gốc】.", n_docs=1, preserve_source="Gốc có 【ký hiệu gốc】.") == "Giữ 【ký hiệu gốc】."

    # Kiểm tra prompt thực tế của step_label, step_abstract (lần 1 > 90% -> lần 2 bỏ prev_abstract), step_judge
    renderer = PromptRenderer(cfg.prompts_dir)
    captured: list[tuple[str, int, str]] = []

    class CaptureClient(BaseClient):
        model = "fake-cap"

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            captured.append((step, attempt, prompt))
            if step == "label":
                return LLMResult(
                    data={"label": "khoa học", "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}], "confidence": "cao", "reason": "ok"},
                    text="{}", usage={}, duration_s=0.1, model=self.model,
                )
            if step == "abstract":
                if attempt == 1:
                    # Cố tình trả về quá dài (> 110% extract) ở lần 1
                    oversized = " ".join(long_sents[:50])
                    return LLMResult(data={"abstract": oversized, "note": "too long"}, text="{}", usage={}, duration_s=0.1, model=self.model)
                concise = " ".join(long_sents[:22])
                return LLMResult(data={"abstract": concise, "note": "concise"}, text="{}", usage={}, duration_s=0.1, model=self.model)
            return LLMResult(
                data={"issues": [], "summary": "Tốt.", "relevance": 4.5, "coherence": 4.5, "consistency": 4.5, "fluency": 4.5},
                text="{}", usage={}, duration_s=0.1, model=self.model,
            )

    cap_client = CaptureClient(cfg)
    step_label(ws, units_data, cap_client, renderer, cfg, st)
    st["extract"] = {"selections": {"1": sel[1]}, "text": ext_txt, "words": len(ext_txt.split())}
    step_abstract(ws, units_data, cap_client, renderer, cfg, st)
    step_judge(ws, units_data, cap_client, renderer, cfg, st, allow_rewrite=False)

    label_prompt = [pr for s, _, pr in captured if s == "label"][0]
    assert "lược bớt" in label_prompt

    abs_prompts = [(att, pr) for s, att, pr in captured if s == "abstract"]
    assert len(abs_prompts) == 2
    p_att1, p_att2 = abs_prompts[0][1], abs_prompts[1][1]
    assert "VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN" in p_att1
    assert "## TOÀN BỘ VĂN BẢN GỐC" not in p_att1
    assert "Bản nháp trước (để bạn sửa trực tiếp):" not in p_att2
    assert "VIẾT LẠI NGẮN GỌN TỪ ĐẦU" in p_att2

    judge_prompt = [pr for s, _, pr in captured if s == "judge"][0]
    assert "VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN" in judge_prompt
    assert "## BẢN TRÍCH CHỌN\n" not in judge_prompt


def test_bug_058_abstract_compress_only_retry_and_rescue_pass_brings_long_doc_under_70_percent(
    tmp_path, make_docx
):
    """BUG-058:
    1) prompts/abstract.md nêu rõ cách đếm theo tiếng (âm tiết) và hướng dẫn gom nhóm cho bài >= 1500 tiếng.
    2) Khi lần 1 trả về bản bám nguồn tốt (không bartscore_low) nhưng vượt 70% trong khoảng <= 90%,
       lần 2 bật chế độ compress_only (KHÔNG gửi lại merged_source khổng lồ, chỉ nén bản nháp) và đạt <= 70%.
    3) Khi lần 1 > 90% (giữ bất biến BUG-055: bỏ bản cũ viết lại từ đầu) và lần 2 vẫn còn 71%–135%
       (nhưng bám nguồn tốt), kích hoạt đúng 1 nhịp nén cứu hộ compress_only (attempt 3) để đưa B/T <= 70%.
    """
    from tomtat.llm.base import BaseClient, LLMResult
    from tomtat.pipeline import step_abstract, step_inspect
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import assemble_extract

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    # Dựng bài dài ~3600 từ (180 câu x 20 từ), trích chọn 80 câu = ~1600 từ (>= 1500)
    sents = [
        f"Trợ phương số {i} hướng dẫn cách chế biến gạo lứt muối mè cùng thảo mộc thiên nhiên giúp cân bằng âm dương cơ thể."
        for i in range(1, 181)
    ]
    p = make_docx(tmp_path / "input" / "S87115.docx", ["", " ".join(sents), "", ""])
    ws = FileWorkspace(cfg.work_dir, p)
    st = ws.load_state()
    units_data = step_inspect(ws, cfg, st)
    sel = {1: list(range(1, 81))}
    ext_txt, _ = assemble_extract(units_data, sel)
    st["label"] = {"value": "khoa học", "confidence": "cao"}
    st["extract"] = {"selections": {"1": sel[1]}, "text": ext_txt, "words": len(ext_txt.split())}
    renderer = PromptRenderer(cfg.prompts_dir)

    # Case 1: att=1 dài ~80% (64/80 câu) -> att=2 phải dùng compress_only (bỏ merged_source) và đạt <= 70%
    prompts_c1: list[tuple[int, str]] = []

    class CompressOnAttempt2Client(BaseClient):
        model = "fake-c1"

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            prompts_c1.append((attempt, prompt))
            if attempt == 1:
                return LLMResult(data={"abstract": "\n".join(sents[:64]), "note": "80%"}, text="{}", model=self.model)
            return LLMResult(data={"abstract": "\n".join(sents[:44]), "note": "55%"}, text="{}", model=self.model)

    step_abstract(ws, units_data, CompressOnAttempt2Client(cfg), renderer, cfg, st)
    assert len(prompts_c1) == 2
    p1, p2 = prompts_c1[0][1], prompts_c1[1][1]
    assert "tiếng (âm tiết)" in p1
    assert "LƯU Ý BÀI RẤT DÀI" in p1
    assert "VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN" in p1
    assert "CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP" in p2
    assert "VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN" not in p2
    assert "## TOÀN BỘ VĂN BẢN GỐC" not in p2
    assert len(p2) < len(p1)
    assert st["checks"]["ok"] is True
    assert st["checks"]["metrics"]["ratio"] <= 0.70

    # Case 2: att=1 dài ~95% (> 90%, giữ BUG-055 viết lại từ đầu), att=2 vẫn ~80% -> att=3 cứu hộ compress_only -> đạt <= 70%
    st2 = ws.load_state()
    st2["label"] = {"value": "khoa học", "confidence": "cao"}
    st2["extract"] = {"selections": {"1": sel[1]}, "text": ext_txt, "words": len(ext_txt.split())}
    prompts_c2: list[tuple[int, str]] = []

    class RescuePassClient(BaseClient):
        model = "fake-c2"

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            prompts_c2.append((attempt, prompt))
            if attempt == 1:
                return LLMResult(data={"abstract": "\n".join(sents[:76]), "note": "95%"}, text="{}", model=self.model)
            if attempt == 2:
                return LLMResult(data={"abstract": "\n".join(sents[:64]), "note": "80%"}, text="{}", model=self.model)
            return LLMResult(data={"abstract": "\n".join(sents[:42]), "note": "52.5%"}, text="{}", model=self.model)

    step_abstract(ws, units_data, RescuePassClient(cfg), renderer, cfg, st2)
    assert [att for att, _ in prompts_c2] == [1, 2, 3]
    assert "VIẾT LẠI NGẮN GỌN TỪ ĐẦU" in prompts_c2[1][1]
    assert "CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP" in prompts_c2[2][1]
    assert "VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN" not in prompts_c2[2][1]
    assert st2["checks"]["ok"] is True
    assert st2["checks"]["metrics"]["ratio"] <= 0.70


def test_bug_058_editor_geval_null_judge_displays_heuristic_not_zero_ai():
    """BUG-058: Khi state.judge === null, ô #m-geval phải hiển thị điểm ước lượng `(tạm tính)`,
    tuyệt đối không hiển thị sai `0.00 (AI)` do phép so sánh `null !== undefined`."""
    import shutil
    import subprocess
    import textwrap

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").resolve().as_uri()
    script = textwrap.dedent(f"""\
    import assert from "node:assert/strict";

    function makeEl(id = "") {{
      const el = {{
        id, value: "", textContent: "", innerHTML: "", disabled: false,
        dataset: {{}}, style: {{}}, children: [],
        appendChild(ch) {{ this.children.push(ch); }},
        classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
        addEventListener() {{}},
        querySelectorAll() {{ return []; }},
      }};
      return el;
    }}

    const els = new Map();
    for (const id of [
      "m-total", "m-ext", "ext-word-inline", "m-compress", "m-abs", "abs-word-inline",
      "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio", "m-edit-cov",
      "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve"
    ]) {{
      els.set(id, makeEl(id));
    }}

    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: () => [],
    }};
    globalThis.window = {{}};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderChecks }} = await import("{modules_dir}/editor.js");

    store.CURRENT_STEM = "S87115";
    store.CURRENT_STATE = {{ stem: "S87115", judge: null }};
    renderChecks({{
      metrics: {{ total_words: 9826, extract_words: 4395, abstract_words: 3613, geval_est: 4.2 }},
      issues: [],
      n_errors: 2,
    }});
    assert.equal(els.get("m-geval").textContent, "4.20 (tạm tính)");

    store.CURRENT_STATE = {{ stem: "S87115", judge: {{ average: 4.65 }} }};
    renderChecks({{
      metrics: {{ total_words: 9826, extract_words: 4395, abstract_words: 2400, geval_est: 4.65 }},
      issues: [],
      n_errors: 0,
    }});
    assert.equal(els.get("m-geval").textContent, "4.65 (AI)");
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert proc.returncode == 0, f"Node test BUG-058 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_062_split_sentences_handles_emoji_bullets_and_missing_space():
    from tomtat.textutil import split_sentences

    # 1. Trường hợp thực tế trong ảnh: dấu chấm + khoảng trắng + emoji dính chữ hoa
    sample_emoji = (
        "Khi mình uống nước ép rau (rõ rệt nhất là rau dền, bó xôi, cải rổ) nếu mình nhai "
        "khoảng 5 phát là thấy nước trong miệng đang loãng vậy mà sệt dần lại, béo béo. "
        "🔶Protein: Thật ra cơ thể hok cần nhiều đạm như sách y học chính thống đưa ra "
        "(vì trường y được nuôi bởi những ông lớn nào thì bạn đã biết rồi đấy) ."
    )
    sents = split_sentences(sample_emoji)
    assert len(sents) == 2
    assert sents[0].endswith("béo béo.")
    assert sents[1].startswith("🔶Protein:")

    # 2. Gạch đầu dòng, hashtag, markdown sau dấu kết câu
    assert split_sentences("Dùng thuốc từ 14 đến 18 giờ. - Lựa chọn một PPI khác thay thế.") == [
        "Dùng thuốc từ 14 đến 18 giờ.",
        "- Lựa chọn một PPI khác thay thế.",
    ]
    assert split_sentences("Hề hề, đây nè. #Phòng_sinh_gia_đình các mom hỏi em.") == [
        "Hề hề, đây nè.",
        "#Phòng_sinh_gia_đình các mom hỏi em.",
    ]
    assert split_sentences("Bao lâu thì trứng rụng? - Ảnh minh họa: Internet.") == [
        "Bao lâu thì trứng rụng?",
        "- Ảnh minh họa: Internet.",
    ]
    # Số thứ tự đầu mục + markdown KHÔNG bị tách sau số thứ tự
    assert split_sentences("1. **Ngậm thức ăn lâu**: dễ gây sâu răng.") == [
        "1. **Ngậm thức ăn lâu**: dễ gây sâu răng.",
    ]

    # 3. Thiếu dấu cách sau dấu chấm trước chữ hoa đầu câu mới
    assert split_sentences("Nó ảnh hưởng sức khỏe của bạn.Môi nứt nẻ là dấu hiệu đáng lưu ý.") == [
        "Nó ảnh hưởng sức khỏe của bạn.",
        "Môi nứt nẻ là dấu hiệu đáng lưu ý.",
    ]
    assert split_sentences("Hấp thu từ ánh sáng mặt trời.Chỉ cần tiếp xúc nhẹ mỗi sáng.") == [
        "Hấp thu từ ánh sáng mặt trời.",
        "Chỉ cần tiếp xúc nhẹ mỗi sáng.",
    ]

    # 4. Không tách nhầm viết tắt, tên miền, URL, số thập phân, lỗi gõ chữ thường
    for keep_one in [
        "Tại TP.HCM, PGS.TS. Nguyễn Văn A. công bố báo cáo.",
        "Xem thêm tại VnExpress.Net hoặc https://google.com/TestPage ngay hôm nay.",
        "Đặc bi.ệt là vào mùa hè với tỉ lệ 18,5% và 3.5 lần.",
        "Tuy nhiên... nhiều vấn đề còn bỏ ngỏ!",
    ]:
        assert len(split_sentences(keep_one)) == 1, f"Tách nhầm câu: {keep_one}"


def test_bug_062_check_extract_no_false_mid_cut_on_complete_sentence_in_merged_unit():
    from tomtat.checks.core import CheckResult
    from tomtat.checks.extract_checks import check_extract
    from tomtat.config import load_config

    cfg = load_config()
    merged_text = (
        "Khi mình uống nước ép rau thấy sệt dần lại, béo béo. "
        "🔶Protein: Thật ra cơ thể không cần nhiều đạm như sách y học đưa ra."
    )
    data = {
        "docs": [
            {
                "n": 1,
                "words": 30,
                "units": [
                    {"id": 1, "para": 1, "text": merged_text, "words": 30},
                ],
            }
        ],
        "budget": {
            "total_words": 30,
            "extract_min": 3,
            "extract_max": 15,
            "extract_target_low": 6,
            "extract_target_high": 14,
            "extract_target_mid": 10,
        },
    }

    # Giữ nguyên câu đầu tiên (kết thúc bằng dấu chấm hợp lệ) -> status='ok', không lỗi/cảnh báo
    res_ok = CheckResult()
    check_extract(data, "Khi mình uống nước ép rau thấy sệt dần lại, béo béo.", cfg, res_ok)
    assert all(i.code != "mid_cut" for i in res_ok.issues)
    assert res_ok.extract_sentences[0]["status"] == "ok"

    # Theo BUG-096 (yêu cầu người dùng): cho phép chỉ trích chọn phần ý chính trong câu (đúng ranh giới từ)
    # mà không báo cảnh báo mid_cut (đánh dấu status='partial'); cắt cụt giữa từ vẫn phải báo lỗi not_verbatim.
    res_partial = CheckResult()
    check_extract(data, "Khi mình uống nước ép rau thấy sệt dần lại", cfg, res_partial)
    assert all(i.code not in ("mid_cut", "not_verbatim", "out_of_order") for i in res_partial.issues)
    assert res_partial.extract_sentences[0]["status"] == "partial"

    res_midword = CheckResult()
    check_extract(data, "Khi mình uống nước ép rau thấy sệt dần l", cfg, res_midword)
    assert any(i.code == "not_verbatim" for i in res_midword.errors)


def test_bug_062_manual_split_unit_and_resplit_from_docx_preserve_draft_and_api(tmp_path):
    from docx import Document

    from tomtat.config import load_config
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace
    from tomtat.web.app import create_app

    inp = tmp_path / "input"
    out = tmp_path / "output"
    wrk = tmp_path / "work"
    inp.mkdir()
    out.mkdir()
    wrk.mkdir()

    # Tạo file .docx mẫu chứa đoạn có emoji sau dấu chấm và câu quên viết hoa
    docx_path = inp / "S99062.docx"
    doc = Document()
    tbl = doc.add_table(rows=4, cols=1)
    tbl.rows[0].cells[0].text = "Tóm tắt nội dung về nước ép rau và đạm."
    tbl.rows[1].cells[0].text = (
        "Câu mở đầu rất rõ ràng về dinh dưỡng. "
        "Khi uống nước ép rau thấy béo béo. 🔶Protein: Cơ thể không cần quá nhiều đạm. "
        "Câu kết thúc mang thông điệp cân bằng. rất dễ áp dụng hằng ngày."
    )
    tbl.rows[2].cells[0].text = "Khi uống nước ép rau thấy béo béo."
    tbl.rows[3].cells[0].text = "Nước ép rau tạo cảm giác béo."
    doc.save(str(docx_path))

    cfg = load_config()
    cfg["paths"] = {"input": str(inp), "output": str(out), "work": str(wrk)}
    svc = FileService(cfg)

    # 1. Inspect bằng bộ tách câu mới -> câu có 🔶Protein đã tự tách thành 2 câu
    ws, st, units = svc.inspect_file(docx_path)
    texts = [u["text"] for u in units["docs"][0]["units"]]
    assert any(t.endswith("béo béo.") for t in texts)
    assert any(t.startswith("🔶Protein:") for t in texts)

    # 2. Giả lập units.json cũ (gộp câu béo béo + 🔶Protein) kèm bản nháp đã lưu
    old_units = {
        **units,
        "docs": [
            {
                "n": 1,
                "row": 1,
                "words": 38,
                "units": [
                    {"id": 1, "para": 1, "text": "Câu mở đầu rất rõ ràng về dinh dưỡng.", "words": 9},
                    {
                        "id": 2,
                        "para": 1,
                        "text": "Khi uống nước ép rau thấy béo béo. 🔶Protein: Cơ thể không cần quá nhiều đạm.",
                        "words": 16,
                    },
                    {
                        "id": 3,
                        "para": 1,
                        "text": "Câu kết thúc mang thông điệp cân bằng. rất dễ áp dụng hằng ngày.",
                        "words": 13,
                    },
                ],
            }
        ],
    }
    ws.save_units(old_units)
    st["label"]["value"] = "báo chí"
    st["extract"]["selections"] = {"1": [2, 3]}
    st["extract"]["text"] = (
        "Khi uống nước ép rau thấy béo béo. 🔶Protein: Cơ thể không cần quá nhiều đạm."
    )
    st["abstract"]["text"] = "Nước ép rau thấy béo, cơ thể không cần nhiều đạm."
    ws.save_state(st)

    app = create_app(cfg)
    client = app.test_client()

    # 3. Gọi API tách câu thủ công trên unit [3] (câu quên viết hoa "rất dễ áp dụng")
    u3_text = old_units["docs"][0]["units"][2]["text"]
    split_pos = u3_text.index("rất dễ")
    resp_split = client.post(
        "/api/file/S99062/units/split",
        json={"doc": 1, "unit_id": 3, "split_pos": split_pos},
    )
    assert resp_split.status_code == 200
    body_split = resp_split.get_json()
    assert body_split["ok"] is True
    assert body_split["new_unit_ids"] == [3, 4]
    u_after_split = body_split["units"]["docs"][0]["units"]
    assert len(u_after_split) == 4
    assert u_after_split[2]["text"] == "Câu kết thúc mang thông điệp cân bằng."
    assert u_after_split[3]["text"] == "rất dễ áp dụng hằng ngày."
    # Unit [3] vốn đang được chọn -> giữ chọn cả [3] và [4], không mất [2]
    assert body_split["state"]["extract"]["selections"]["1"] == [2, 3, 4]

    # 4. Gọi API resplit từ file .docx gốc -> tự tách câu 🔶Protein và ánh xạ lại selections, giữ nguyên bản nháp
    resp_resplit = client.post("/api/file/S99062/units/resplit", json={})
    assert resp_resplit.status_code == 200
    body_rs = resp_resplit.get_json()
    assert body_rs["ok"] is True
    rs_units = body_rs["units"]["docs"][0]["units"]
    assert any(u["text"].startswith("🔶Protein:") for u in rs_units)
    assert body_rs["state"]["extract"]["text"] == (
        "Khi uống nước ép rau thấy béo béo. 🔶Protein: Cơ thể không cần quá nhiều đạm."
    )
    assert body_rs["state"]["abstract"]["text"] == "Nước ép rau thấy béo, cơ thể không cần nhiều đạm."
    # Selections tự ánh xạ sang 2 unit mới khớp nguyên văn với extract.text
    matched_ids = body_rs["state"]["extract"]["selections"]["1"]
    matched_texts = [u["text"] for u in rs_units if u["id"] in matched_ids]
    assert any(t.endswith("béo béo.") for t in matched_texts)
    assert any(t.startswith("🔶Protein:") for t in matched_texts)


def test_bug_068_find_foreign_script_chars_detects_cjk_hangul_cyrillic_and_preserves_source():
    """BUG-068: find_foreign_script_chars phải bắt đúng ký tự ngoại lai (chữ Hán/Trung `脑`,
    chữ Hàn `압`, chữ Cyrillic/Nga `гора`, chữ Nhật, dấu câu CJK) không có trong văn bản gốc,
    nhưng không báo nhầm tiếng Việt có dấu, ký hiệu toán học/emoji, hoặc ký tự vốn có trong bản gốc."""
    from tomtat.textutil import find_foreign_script_chars

    src = (
        "Theo Tổ chức Y tế thế giới (WHO), tai biến mạch máu não (đột quỵ) gây mất chức năng của não. "
        "Người bệnh cao huyết áp và đái tháo đường cần kiểm soát liều 50 μg mỗi ngày."
    )

    # 1. Tiếng Việt chuẩn + ký hiệu thông dụng -> không báo lỗi
    clean_vi = (
        "Theo WHO, tai biến mạch máu não (đột quỵ) gây mất chức năng não; "
        "người cao huyết áp, đái tháo đường cần dùng 50 µg/ngày ở nhiệt độ 20–25°C (±1°C)."
    )
    assert find_foreign_script_chars(clean_vi, preserve_source=src) == []

    # 2. Lọt chữ Hán/Trung (`脑`, như S86485)
    cjk_hits = find_foreign_script_chars(
        "Tai biến mạch máu脑 (đột quỵ) gây mất chức năng của脑.",
        preserve_source=src,
    )
    assert len(cjk_hits) == 1
    assert "'脑'" in cjk_hits[0] and "Hán/Trung" in cjk_hits[0]

    # 3. Lọt chữ Hàn (`압`, như S86168) và chữ Cyrillic (`гора`, như S86144)
    mix_hits = find_foreign_script_chars(
        "Bệnh mãn tính như cao huyết압 và đái thгора đái tháo đường.",
        preserve_source=src,
    )
    assert any("'압'" in h and "Hàn" in h for h in mix_hits)
    assert any("'гора'" in h and "Cyrillic" in h for h in mix_hits)

    # 4. Lọt dấu câu CJK toàn giác không có trong bản gốc
    punct_hits = find_foreign_script_chars("Đột quỵ não，cần khám ngay。", preserve_source=src)
    assert len(punct_hits) == 2
    assert all("dấu câu CJK" in h for h in punct_hits)

    # 5. Nếu bản gốc thực sự có chữ ngoại lai (vd tên riêng/thuật ngữ), được phép giữ lại
    src_with_cjk = "Thành phố Bắc Kinh (北京) công bố báo cáo mới về biến thể α."
    assert find_foreign_script_chars("Bắc Kinh (北京) nêu rõ biến thể α.", preserve_source=src_with_cjk) == []


def test_bug_068_checks_pipeline_and_prompt_block_and_retry_foreign_script(tmp_path):
    """BUG-068:
    1) check_abstract/run_checks phải báo ERROR `foreign_script` (target='abstract') khi bản biên soạn
       chứa ký tự Trung/Hàn/Cyrillic không có trong bản gốc, kích hoạt needs_retry và chặn duyệt.
    2) step_abstract phải tự động thử lại khi lần 1 lọt ký tự Trung Quốc (`脑`), gửi phản hồi lỗi cụ thể
       và lưu bản biên soạn tiếng Việt sạch ở lần 2.
    3) Prompt system.md, abstract.md, judge.md phải có chỉ dẫn cấm trộn ký tự ngoại lai.
    """
    from pathlib import Path
    from tomtat.checks import needs_retry, retry_feedback, run_checks
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_abstract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["abstract"]["max_attempts"] = 2

    extract_text = (
        "Theo Tổ chức Y tế thế giới (WHO), tai biến mạch máu não còn được gọi là đột quỵ não, "
        "là hội chứng lâm sàng đặc trưng bởi sự mất cấp tính chức năng của não, tồn tại quá 24 giờ "
        "hoặc tử vong trước 24 giờ, không do nguyên nhân chấn thương. "
        "Đột quỵ nhồi máu xảy ra khi động mạch não bị hẹp hoặc tắc, làm giảm trầm trọng lưu lượng tuần hoàn "
        "tại vùng não bị tổn thương, gây hoại tử và rối loạn chức năng thần kinh khu trú."
    )
    units_data = {
        "file": "S86485.docx",
        "docs": [
            {
                "n": 1,
                "units": [
                    {"id": 1, "para": 0, "text": extract_text, "words": len(extract_text.split())},
                ],
            }
        ],
        "budget": {
            "total_words": 250,
            "extract_min": 25,
            "extract_max": 125,
            "extract_target_low": 50,
            "extract_target_high": 112,
            "extract_target_mid": 82,
        },
        "query": "",
        "ai_abstract": "",
    }

    bad_abs = (
        "Theo Tổ chức Y tế thế giới (WHO), tai biến mạch máu脑 là sự mất cấp tính chức năng của脑 "
        "quá 24 giờ, không do chấn thương. Đột quỵ nhồi máu xảy ra khi động mạch脑 bị hẹp hoặc tắc, "
        "gây hoại tử và rối loạn chức năng vùng脑 bị tổn thương."
    )
    good_abs = (
        "Theo Tổ chức Y tế thế giới (WHO), tai biến mạch máu não là sự mất cấp tính chức năng của não "
        "quá 24 giờ, không do chấn thương. Đột quỵ nhồi máu xảy ra khi động mạch não bị hẹp hoặc tắc, "
        "gây hoại tử và rối loạn chức năng vùng não bị tổn thương."
    )

    # 1. Kiểm tra cơ học phải báo ERROR `foreign_script` và kích hoạt retry
    chk_bad = run_checks(units_data, "khoa học", extract_text, bad_abs, cfg)
    foreign_errs = [i for i in chk_bad.errors if i.code == "foreign_script"]
    assert len(foreign_errs) == 1
    assert foreign_errs[0].target == "abstract"
    assert "'脑'" in foreign_errs[0].message
    assert needs_retry(chk_bad, cfg, target="abstract") is True
    fb = retry_feedback(chk_bad, cfg, target="abstract")
    assert any("脑" in msg and "ngoại lai" in msg for msg in fb)

    chk_good = run_checks(units_data, "khoa học", extract_text, good_abs, cfg)
    assert not any(i.code == "foreign_script" for i in chk_good.errors)

    # 2. Pipeline step_abstract phải tự retry khi lần 1 lọt `脑` và chọn bản sạch lần 2
    ws = FileWorkspace(tmp_path / "work", "S86485")
    st = {
        "file": "S86485.docx",
        "stem": "S86485",
        "status": "dang_xu_ly",
        "label": {"value": "khoa học"},
        "extract": {"text": extract_text, "selections": {"1": [1]}},
        "abstract": {},
    }
    ws.save_state(st)

    seen_prompts: list[str] = []

    class _LeakThenCleanClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_prompts.append(prompt)
            if len(seen_prompts) == 1:
                return LLMResult(text="", data={"abstract": bad_abs, "note": "attempt 1"}, model="gemini-3.6-flash", usage={})
            return LLMResult(text="", data={"abstract": good_abs, "note": "attempt 2"}, model="gemini-3.6-flash", usage={})

    renderer = PromptRenderer(Path("prompts"))
    step_abstract(ws, units_data, _LeakThenCleanClient(), renderer, cfg, st)

    assert len(seen_prompts) == 2
    assert "脑" in seen_prompts[1]
    assert "脑" not in st["abstract"]["text"]
    assert "não" in st["abstract"]["text"]
    assert not any(i["code"] == "foreign_script" for i in st["checks"]["issues"])

    # 3. Kiểm tra hợp đồng prompt
    for p_name in ("system.md", "abstract.md", "judge.md"):
        content = (Path("prompts") / p_name).read_text(encoding="utf-8")
        assert "ngoại lai" in content, f"{p_name} thiếu chỉ dẫn cấm ký tự ngoại lai"


def test_prompts_omit_ai_suggestions(tmp_path):
    """Đảm bảo 2 hàng gợi ý của AI cũ (ai_extract, ai_abstract) không còn được đưa vào prompt gửi LLM."""
    from pathlib import Path
    from tomtat.config import load_config
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import step_abstract, step_extract, step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import compute_budget

    cfg = load_config(Path("config.yaml"))
    renderer = PromptRenderer(Path("prompts"))

    sentinel_ext = "SENTINEL_AI_EXTRACT_KHONG_DUOC_GUI"
    sentinel_abs = "SENTINEL_AI_ABSTRACT_KHONG_DUOC_GUI"

    for p_name in ("label_extract.md", "extract.md", "abstract.md"):
        raw = (Path("prompts") / p_name).read_text(encoding="utf-8")
        assert "ai_extract" not in raw, f"{p_name} vẫn còn tham chiếu ai_extract"
        assert "ai_abstract" not in raw, f"{p_name} vẫn còn tham chiếu ai_abstract"

    src_text = " ".join(f"Câu nghiên cứu khoa học số {i} nêu dữ liệu thực nghiệm chi tiết về môi trường." for i in range(1, 15))
    units_data = {
        "file": "S99901.docx",
        "stem": "S99901",
        "query": "",
        "ai_extract": sentinel_ext,
        "ai_abstract": sentinel_abs,
        "docs": [
            {
                "n": 1,
                "words": len(src_text.split()),
                "units": [
                    {"id": i, "para": 0, "text": f"Câu nghiên cứu khoa học số {i} nêu dữ liệu thực nghiệm chi tiết về môi trường.", "words": 16}
                    for i in range(1, 15)
                ],
            }
        ],
        "budget": compute_budget(14 * 16, cfg),
    }

    ws = FileWorkspace(tmp_path / "work", "S99901")
    st = {"file": "S99901.docx", "stem": "S99901", "status": "dang_xu_ly", "label": {}, "extract": {}, "abstract": {}}
    ws.save_state(st)

    captured: dict[str, str] = {}

    class _CapClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            captured[step] = prompt
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={"label": "khoa học", "per_doc": [], "confidence": "cao", "reason": "ok", "selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5]}], "note": ""},
                    model="fake",
                    usage={},
                )
            if step == "extract":
                return LLMResult(text="", data={"selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5]}], "note": ""}, model="fake", usage={})
            return LLMResult(
                text="",
                data={"abstract": "Các câu nghiên cứu khoa học nêu dữ liệu thực nghiệm chi tiết về môi trường.", "note": ""},
                model="fake",
                usage={},
            )

    client = _CapClient()
    step_label_and_extract(ws, units_data, client, renderer, cfg, st)
    step_extract(ws, units_data, client, renderer, cfg, st)
    step_abstract(ws, units_data, client, renderer, cfg, st)

    for step_name in ("label_extract", "extract", "abstract"):
        assert step_name in captured
        assert sentinel_ext not in captured[step_name]
        assert sentinel_abs not in captured[step_name]


def test_bug_069_trim_extract_selections_preserves_active_section_headings():
    """BUG-069: trim_extract_selections không được cắt rụng đề mục ngắn (vd '2. Trà xanh', '6. Nước râu ngô')
    khi các câu nội dung bên dưới đề mục đó vẫn đang được chọn."""
    from tomtat.config import load_config
    from tomtat.textutil import count_words
    from tomtat.units import (
        assemble_extract,
        build_units,
        compute_budget,
        detect_doc_section_headings,
        trim_extract_selections,
    )

    cfg = load_config()
    paras = [
        "Hôm nay chia sẻ với cả nhà bí quyết nấu các loại nước có mùi vị thơm ngon để uống đủ hai lít nước mỗi ngày.",
    ]
    topics = [
        ("1. Nước dừa", "nước dừa ngọt ấm không độc giúp tăng cường khí lực và bổ sung điện giải tự nhiên cho cơ thể mỗi ngày"),
        ("2. Trà xanh", "hàm lượng EGCG trong trà xanh giúp chống oxy hóa giảm mệt mỏi căng thẳng và hỗ trợ thanh lọc độc tố làn da"),
        ("3. Nước cam, chanh", "cam chanh có tác dụng sinh tân dịch cải thiện tình trạng khô khát trừ nhiệt và tăng sức đề kháng hiệu quả"),
        ("4. Vỏ dưa hấu", "vỏ dưa hấu thanh nhiệt giải độc còn vỏ bí đao tiêu sưng viêm rất phù hợp cho người cần bù nước giải khát"),
        ("5. Sắn dây", "bột sắn dây vị ngọt tính bình giải nhiệt giải biểu và chứa isoflavon giúp tăng lượng máu lên não hạ huyết áp"),
        ("6. Râu ngô", "râu ngô vị ngọt tính bình lợi tiểu tiêu thũng thông mật lợi mật có thể nấu chung mía lau lá dứa uống hàng ngày"),
        ("7. Rau má", "rau má vị ngọt tính mát thanh nhiệt giải độc lợi tiểu thường dùng khi sốt mụn nhọt rôm sảy và suy giảm chức năng gan"),
        ("8. Nha đam", "nha đam đường phèn giúp thanh nhiệt giải độc làm đẹp da và hỗ trợ làm dịu cơ thể trong những ngày thời tiết oi bức"),
    ]
    for title, desc in topics:
        paras.append(title)
        paras.append(
            f"Theo kinh nghiệm dân gian, {desc}. "
            f"Bạn có thể chuẩn bị nguyên liệu tươi sạch rồi đun sôi nhẹ để {desc}. "
            f"Nhiều gia đình duy trì thói quen nấu thức uống này hàng tuần vì chi phí bình dân và dễ làm tại nhà."
        )

    units = build_units(paras)
    total = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total, "units": units}],
        "budget": compute_budget(total, cfg),
        "query": "",
        "ai_extract": "",
    }
    heading_ids, _, heading_desc = detect_doc_section_headings(units)
    assert len(heading_ids) == 8

    # Chọn toàn bộ 8 tiêu đề + 2 câu/mục (> 50% tổng số từ) -> kích hoạt trim_extract_selections
    all_ids = [u["id"] for u in units]
    b = data["budget"]
    trimmed_sel, trimmed = trim_extract_selections(
        data,
        {1: all_ids},
        max_words=b["extract_max"],
        target_words=b["extract_target_high"],
        min_words=b["extract_min"],
    )
    assert trimmed is True
    text, _ = assemble_extract(data, trimmed_sel)
    assert count_words(text) <= b["extract_max"]

    kept = set(trimmed_sel[1])
    for hid, bodies in heading_desc.items():
        if bodies & kept:
            assert hid in kept, f"Đề mục id={hid} bị cắt mất dù vẫn còn câu nội dung được chọn!"


def test_bug_069_ensure_extract_headings_restores_missing_headings_and_skips_toc_and_false_positives():
    """BUG-069: ensure_extract_headings tự bổ sung đề mục bị AI bỏ sót (kể cả đề mục lồng nhau),
    nhưng không bắt nhầm mục lục phẳng (TOC) hay cụm 'Điều trị'/'Điều hòa' không có số thứ tự."""
    from tomtat.units import build_units, detect_doc_section_headings, ensure_extract_headings

    paras = [
        "Mục lục bài viết",
        "1. Khái niệm",
        "2. Nguyên nhân",
        "3. Cách phòng ngừa",
        "4. Tài liệu tham khảo",
        "Đây là đoạn mở đầu giới thiệu chung về sức khỏe cộng đồng trong mùa hè nắng nóng.",
        "I. Nguyên nhân chính",
        "1. Do thời tiết",
        "Nhiệt độ tăng cao kéo dài làm cơ thể mất nước nhanh chóng và dễ mệt mỏi.",
        "2. Do thói quen sinh hoạt",
        "Nhiều người quên uống đủ nước khi làm việc căng thẳng trong phòng điều hòa.",
        "II. Biện pháp phòng ngừa",
        "Điều trị rối loạn điện giải tại nhà",
        "Cần bổ sung nước từng ngụm nhỏ kết hợp nghỉ ngơi hợp lý.",
    ]
    units = build_units(paras)
    heading_ids, unit_ancestors, _ = detect_doc_section_headings(units)
    by_text = {u["text"]: u["id"] for u in units}

    # Mục lục phẳng (4 dòng 1..4 liền nhau) KHÔNG được nhận làm đề mục cha
    for toc_line in ("1. Khái niệm", "2. Nguyên nhân", "3. Cách phòng ngừa", "4. Tài liệu tham khảo"):
        assert by_text[toc_line] not in heading_ids
    # Đoạn mở đầu sau TOC không bị dính cha là '4. Tài liệu tham khảo'
    intro_id = by_text["Đây là đoạn mở đầu giới thiệu chung về sức khỏe cộng đồng trong mùa hè nắng nóng."]
    assert intro_id not in unit_ancestors

    # 'Điều trị rối loạn điện giải tại nhà' không có số sau 'Điều' -> không bắt nhầm
    assert by_text["Điều trị rối loạn điện giải tại nhà"] not in heading_ids

    # Các đề mục thật I., 1., 2. được nhận diện đúng
    assert by_text["I. Nguyên nhân chính"] in heading_ids
    assert by_text["1. Do thời tiết"] in heading_ids
    assert by_text["2. Do thói quen sinh hoạt"] in heading_ids

    # Giả sử AI chỉ chọn câu thân bài dưới mục '2. Do thói quen sinh hoạt' mà quên cả 'I.' và '2.'
    body2_id = by_text["Nhiều người quên uống đủ nước khi làm việc căng thẳng trong phòng điều hòa."]
    data = {"docs": [{"n": 1, "row": 1, "words": sum(u["words"] for u in units), "units": units}]}
    fixed, changed = ensure_extract_headings(data, {1: [body2_id]})
    assert changed is True
    assert by_text["I. Nguyên nhân chính"] in fixed[1]
    assert by_text["2. Do thói quen sinh hoạt"] in fixed[1]
    assert body2_id in fixed[1]


def test_bug_069_check_extract_warns_missing_section_heading_and_pipeline_repairs(tmp_path):
    """BUG-069: check_extract cảnh báo missing_section_heading khi thiếu tiêu đề mục;
    step_extract & step_label_and_extract tự phục hồi đề mục và prompt giữ nguyên quy tắc."""
    from pathlib import Path
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import step_extract, step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import assemble_extract, build_units, compute_budget

    cfg = load_config()
    paras = [
        "1. Nước dừa",
        "Nước dừa ngọt ấm không độc giúp tăng cường khí lực và giải nhiệt hiệu quả trong mùa nắng nóng.",
        "Uống nước dừa tươi điều độ giúp bổ sung khoáng chất tự nhiên cho cơ thể mỗi ngày.",
        "2. Trà xanh",
        "Trà xanh chứa hàm lượng EGCG chống oxy hóa mạnh giúp giảm mệt mỏi và thanh lọc cơ thể.",
        "Mỗi ngày uống lượng trà xanh vừa phải giúp tỉnh táo và hỗ trợ phòng ngừa bệnh tim mạch.",
        "3. Nước cam chanh",
        "Cam chanh giúp sinh tân dịch cải thiện tình trạng khô khát và tăng cường vitamin C tự nhiên.",
        "Một ly nước cam chanh pha loãng giúp cơ thể nhanh chóng dịu lại sau khi đi nắng về.",
    ]
    units = build_units(paras)
    total = sum(u["words"] for u in units)
    units_data = {
        "file": "S86366_test.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total, "units": units}],
        "budget": compute_budget(total, cfg),
        "ai_extract": "",
        "ai_abstract": "",
    }
    by_text = {u["text"]: u["id"] for u in units}
    body_2 = by_text["Trà xanh chứa hàm lượng EGCG chống oxy hóa mạnh giúp giảm mệt mỏi và thanh lọc cơ thể."]
    body_1 = by_text["Nước dừa ngọt ấm không độc giúp tăng cường khí lực và giải nhiệt hiệu quả trong mùa nắng nóng."]
    h1 = by_text["1. Nước dừa"]
    h2 = by_text["2. Trà xanh"]

    # 1) check_extract cảnh báo khi thiếu '2. Trà xanh'
    bad_text, _ = assemble_extract(units_data, {1: [h1, body_1, body_2]})
    res_bad = CheckResult()
    check_extract(units_data, bad_text, cfg, res_bad)
    assert any(iss.code == "missing_section_heading" for iss in res_bad.issues)

    # Khi đã có đủ '2. Trà xanh' thì không còn cảnh báo
    good_text, _ = assemble_extract(units_data, {1: [h1, body_1, h2, body_2]})
    res_good = CheckResult()
    check_extract(units_data, good_text, cfg, res_good)
    assert not any(iss.code == "missing_section_heading" for iss in res_good.issues)

    # 2) step_extract và step_label_and_extract tự phục hồi đề mục bị AI bỏ sót
    ws = FileWorkspace(tmp_path / "work", "S86366_test")
    st = {"file": "S86366_test.docx", "stem": "S86366_test", "status": "dang_xu_ly", "label": {}, "extract": {}, "abstract": {}}
    ws.save_state(st)
    renderer = PromptRenderer(cfg.prompts_dir)

    class _MissingHeadingClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [h1, body_1, body_2]}],
                        "note": "",
                    },
                    model="fake",
                    usage={},
                )
            return LLMResult(
                text="",
                data={"selections": [{"doc": 1, "ids": [h1, body_1, body_2]}], "note": ""},
                model="fake",
                usage={},
            )

    client = _MissingHeadingClient()
    step_label_and_extract(ws, units_data, client, renderer, cfg, st)
    assert h2 in st["extract"]["selections"]["1"]
    assert "2. Trà xanh" in st["extract"]["text"]

    step_extract(ws, units_data, client, renderer, cfg, st)
    assert h2 in st["extract"]["selections"]["1"]
    assert "2. Trà xanh" in st["extract"]["text"]

    # 3) Prompt trích chọn giữ chỉ dẫn không bỏ sót đề mục đánh số
    for rel in ("prompts/extract.md", "prompts/label_extract.md"):
        ptxt = Path(rel).read_text(encoding="utf-8")
        assert "Giữ trọn đề mục đánh số" in ptxt


def test_bug_073_inline_numbered_sequences_trim_ensure_and_emoji_split():
    """BUG-073 (1):
    - `detect_doc_numbered_sequences` và `detect_doc_section_headings` nhận diện đúng đề mục đánh số liền câu
      (vd `1. Giai đoạn sơ sinh - ...`, `2.`, ..., `9.`) kể cả khi dài > 25 từ, kết thúc bằng `.` và chung đoạn với gạch đầu dòng con.
    - `ensure_extract_headings` tự khôi phục câu mở đầu `1. Giai đoạn sơ sinh...` khi chỉ chọn gạch đầu dòng mồ côi `- Tiêm vắc-xin phòng bệnh Lao...`.
    - Khi AI (vd `gemini-3.5-flash-lite`) chọn gần hết cả bài (> 90%), `trim_extract_selections` tỉa câu phụ trước
      và giữ nguyên vẹn đủ 9 mục mở đầu `1.`..`9.` trong ngưỡng `<= 50%` (không còn bỏ mất `1.`, `2.`, `6.`).
    - `split_sentences` không tách rời emoji + số thứ tự (`🌼1.`, `✅ 2.`), và `ensure_extract_headings` vẫn khôi phục
      cả số trần lẫn tiêu đề ghép cặp trên `units.json` cũ kiểu `S85981`.
    """
    from tomtat.config import load_config
    from tomtat.textutil import count_words, split_sentences
    from tomtat.units import (
        assemble_extract,
        detect_doc_numbered_sequences,
        detect_doc_section_headings,
        ensure_extract_headings,
        find_extract_numbered_sequence_gaps,
        trim_extract_selections,
    )

    cfg = load_config()
    data, anchors = _make_bug_073_vaccine_doc_data(cfg)
    units = data["docs"][0]["units"]

    # 1) Nhận diện đúng chuỗi 1..9 và quan hệ cha-con của mục 1 -> Lao
    seqs = detect_doc_numbered_sequences(units)
    assert len(seqs) == 1
    assert [it["num"] for it in seqs[0]] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    h_ids, unit_ancestors, _ = detect_doc_section_headings(units)
    assert anchors["m1"] in h_ids
    assert anchors["m1"] in unit_ancestors.get(anchors["lao"], [])

    # 2) ensure_extract_headings khôi phục câu mở đầu 1. khi chỉ chọn gạch đầu dòng mồ côi Lao + 3..9
    orphan_sel = {1: [anchors["lao"], anchors["m3"], anchors["m4"], anchors["m5"]]}
    repaired, ch = ensure_extract_headings(data, orphan_sel)
    assert ch is True
    assert anchors["m1"] in repaired[1]

    # 3) Giả lập flash-lite chọn gần hết cả bài (95%) -> trim_extract_selections phải giữ trọn 1..9 (<= 50%)
    all_content_ids = [u["id"] for u in units[1:]]
    b = data["budget"]
    trimmed, did_trim = trim_extract_selections(
        data,
        {1: all_content_ids},
        max_words=b["extract_max"],
        target_words=b["extract_target_high"],
        min_words=b["extract_min"],
    )
    assert did_trim is True
    txt, _ = assemble_extract(data, trimmed)
    assert count_words(txt) <= b["extract_max"]
    for k in range(1, 10):
        assert anchors[f"m{k}"] in trimmed[1], f"Mục {k}. bị cắt mất khi trim_extract_selections!"
    assert find_extract_numbered_sequence_gaps(data, trimmed, max_words=b["extract_max"]) == []

    # 4) split_sentences giữ liền emoji + số thứ tự đầu câu (S85981 / S86062 / S86408)
    s1 = split_sentences("🌼1. Lựa chọn thực phẩm lành mạnh - Ăn uống hợp lý. - Nên ăn ít muối.")
    assert s1 == ["🌼1. Lựa chọn thực phẩm lành mạnh - Ăn uống hợp lý.", "- Nên ăn ít muối."]
    s2 = split_sentences("✅ 2. Kiểm soát cân nặng trong thai kỳ. Theo dõi đều đặn.")
    assert s2 == ["✅ 2. Kiểm soát cân nặng trong thai kỳ.", "Theo dõi đều đặn."]

    # 5) Với units.json cũ đã lỡ tách "🌼3." thành đơn vị riêng, ensure_extract_headings vẫn khôi phục cả "🌼3." và câu dẫn cùng đoạn
    legacy_units = [
        {"id": 1, "para": 1, "text": "🌼1.", "words": 1},
        {"id": 2, "para": 1, "text": "Lựa chọn thực phẩm lành mạnh - Ăn đủ nhóm chất.", "words": 9},
        {"id": 3, "para": 2, "text": "🌼2.", "words": 1},
        {"id": 4, "para": 2, "text": "Kiểm soát tăng cân trong thai kỳ.", "words": 7},
        {"id": 5, "para": 3, "text": "🌼3.", "words": 1},
        {"id": 6, "para": 3, "text": "Hạn chế sử dụng muối - Giảm ăn mặn cho thai phụ.", "words": 11},
        {"id": 7, "para": 3, "text": "- Nên sử dụng dưới 5g muối/ngày.", "words": 6},
    ]
    legacy_data = {"docs": [{"n": 1, "row": 1, "words": 42, "units": legacy_units}], "query": ""}
    fixed_legacy, ch_legacy = ensure_extract_headings(legacy_data, {1: [7]})
    assert ch_legacy is True
    assert 5 in fixed_legacy[1] and 6 in fixed_legacy[1] and 7 in fixed_legacy[1]


def test_bug_073_check_extract_warns_numbered_sequence_gap_and_avoids_false_positives():
    """BUG-073 (2):
    - `check_extract` phát đồng thời `missing_section_heading` (gạch đầu dòng mồ côi) và `numbered_sequence_gap`
      khi bản trích chọn bỏ sót mục 1., 2., 6. và bắt đầu từ mục 3. (tái hiện đúng lỗi ảnh chụp S86170).
    - Bản trích chọn đủ mạch 1..9 sạch 0 lỗi, 0 cảnh báo.
    - Không báo oan khi chính văn bản gốc gõ thiếu số (vd 1..6 rồi 8), hoặc các số năm/thập phân/mục lục phẳng (TOC).
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.units import assemble_extract, build_units, compute_budget

    cfg = load_config()
    data, anchors = _make_bug_073_vaccine_doc_data(cfg)

    # 1) Bản lỗi kiểu S86170 v002: có gạch đầu dòng Lao (thuộc 1.), bỏ 1., 2., 6., bắt đầu từ 3.
    broken_ids = [
        anchors["lao"],
        anchors["m3"],
        anchors["m4"],
        anchors["m5"],
        anchors["m7"],
        anchors["m8"],
        anchors["m9"],
    ]
    broken_txt, _ = assemble_extract(data, {1: broken_ids})
    res_bad = CheckResult()
    check_extract(data, broken_txt, cfg, res_bad)
    codes_bad = {i.code: i.message for i in res_bad.issues}
    assert "missing_section_heading" in codes_bad
    assert "numbered_sequence_gap" in codes_bad
    assert "3." in codes_bad["numbered_sequence_gap"]
    assert "1." in codes_bad["numbered_sequence_gap"]
    assert "2." in codes_bad["numbered_sequence_gap"]
    assert "6." in codes_bad["numbered_sequence_gap"]

    # 2) Bản đầy đủ 1..9 -> sạch hoàn toàn
    good_ids = [anchors[f"m{k}"] for k in range(1, 10)] + [anchors["lao"]]
    good_txt, _ = assemble_extract(data, {1: good_ids})
    res_good = CheckResult()
    check_extract(data, good_txt, cfg, res_good)
    assert not any(i.code in ("missing_section_heading", "numbered_sequence_gap") for i in res_good.issues)

    # 3) Không báo oan khi chính văn bản gốc có lỗi đánh số bỏ qua 7. (1, 2, 3, 4, 5, 6, 8) hoặc năm/thập phân
    typo_paras = [
        "Năm 2025. Kinh tế tăng trưởng ổn định 6.5% so với cùng kỳ năm trước.",
        "1. Phòng chống ung thư giúp giảm tác hại gốc tự do đối với tế bào khỏe mạnh.",
        "2. Hỗ trợ tiêu hóa nhờ hàm lượng chất xơ dồi dào có lợi cho đường ruột.",
        "3. Giúp xương chắc khỏe nhờ bổ sung khoáng chất boron và vitamin K tự nhiên.",
        "4. Cải thiện sức khỏe tim mạch nhờ hàm lượng kali và axit oleic lành mạnh.",
        "5. Phòng ngừa các bệnh về mắt với nhiều chất chống oxy hóa thiết yếu.",
        "6. Giảm nguy cơ trầm cảm nhờ cung cấp folate cần thiết cho hệ thần kinh.",
        "8. Hỗ trợ giảm cân hiệu quả khi kết hợp chế độ dinh dưỡng cân bằng khoa học.",
        "Đoạn kết tổng hợp thêm một số lưu ý bảo quản trái cây tươi ngon tại nhà lâu ngày hơn nữa.",
        "Nhiều gia đình duy trì thói quen bổ sung trái cây tươi sạch mỗi ngày để nâng cao đề kháng tự nhiên.",
    ]
    t_units = build_units(typo_paras)
    t_total = sum(u["words"] for u in t_units)
    t_data = {
        "docs": [{"n": 1, "row": 1, "words": t_total, "units": t_units}],
        "budget": compute_budget(t_total, cfg),
        "query": "",
    }
    # Chọn đúng các mục 1, 2, 3, 4, 5, 6, 8 (không thiếu mục nào có thật trong gốc)
    sel_ids = [u["id"] for u in t_units if u["text"][0].isdigit()]
    t_txt, _ = assemble_extract(t_data, {1: sel_ids})
    res_typo = CheckResult()
    check_extract(t_data, t_txt, cfg, res_typo)
    assert not any(i.code == "numbered_sequence_gap" for i in res_typo.issues)


def test_bug_073_pipeline_auto_repairs_skipped_opening_items_and_prompts_contract(tmp_path):
    """BUG-073 (3):
    - Khi AI ở lần 1 (trong cả `step_label_and_extract` và `step_extract`) trực tiếp bỏ sót mục 1., 2. và bắt đầu từ 3.
      (dù tổng số từ <= 50% nên không chạy trim), pipeline tự động gọi lượt sửa kèm phản hồi chỉ rõ mục bị thiếu
      và khôi phục đủ mạch 1..9.
    - Prompt `prompts/extract.md` và `prompts/label_extract.md` giữ nguyên quy tắc `Giữ trọn đề mục đánh số`,
      nhắc rõ không bỏ mất mục 1., 2. và giữ cấu trúc doc-first.
    """
    from pathlib import Path
    from tomtat.config import load_config
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import step_extract, step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["extract"]["max_attempts"] = 2
    data, anchors = _make_bug_073_vaccine_doc_data(cfg)
    renderer = PromptRenderer(cfg.prompts_dir)

    broken_ids = [anchors["m3"], anchors["m4"], anchors["m5"], anchors["m7"], anchors["m8"], anchors["m9"]]
    repaired_ids = [anchors[f"m{k}"] for k in range(1, 10)] + [anchors["lao"]]

    # 1) step_label_and_extract: lượt 1 bỏ 1., 2., 6. -> tự gọi step_extract kèm retry_message chỉ rõ 1., 2., 6.
    ws1 = FileWorkspace(tmp_path / "work", "S73001")
    st1 = {"file": "S73001.docx", "stem": "S73001", "status": "dang_xu_ly", "label": {}, "extract": {}, "abstract": {}}
    ws1.save_state(st1)
    seen_prompts_1: list[tuple[str, str]] = []

    class _RepairFromCombinedClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_prompts_1.append((step, prompt))
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": broken_ids}],
                        "note": "Bỏ sót 1, 2, 6",
                    },
                    model="fake-lite",
                    usage={},
                )
            return LLMResult(
                text="",
                data={"selections": [{"doc": 1, "ids": repaired_ids}], "note": "Đã bổ sung đủ 1..9"},
                model="fake-lite",
                usage={},
            )

    step_label_and_extract(ws1, data, _RepairFromCombinedClient(), renderer, cfg, st1)
    assert [s for s, _ in seen_prompts_1] == ["label_extract", "extract"]
    repair_prompt = seen_prompts_1[1][1]
    assert "1." in repair_prompt and "2." in repair_prompt and "3." in repair_prompt
    for k in range(1, 10):
        assert anchors[f"m{k}"] in st1["extract"]["selections"]["1"]

    # 2) step_extract độc lập: attempt 1 bỏ 1., 2., 6. -> attempt 2 nhận feedback và sửa đủ 1..9
    ws2 = FileWorkspace(tmp_path / "work", "S73002")
    st2 = {"file": "S73002.docx", "stem": "S73002", "status": "dang_xu_ly", "label": {"value": "khoa học"}, "extract": {}, "abstract": {}}
    ws2.save_state(st2)
    seen_ext_prompts: list[tuple[int, str]] = []

    class _RepairExtractOnlyClient:
        def generate_json(self, step, system, prompt, schema, *, attempt=1, **kwargs):
            seen_ext_prompts.append((attempt, prompt))
            if attempt == 1:
                return LLMResult(text="", data={"selections": [{"doc": 1, "ids": broken_ids}], "note": "att1"}, model="fake-lite", usage={})
            return LLMResult(text="", data={"selections": [{"doc": 1, "ids": repaired_ids}], "note": "att2"}, model="fake-lite", usage={})

    step_extract(ws2, data, _RepairExtractOnlyClient(), renderer, cfg, st2)
    assert [att for att, _ in seen_ext_prompts] == [1, 2]
    assert "bắt đầu từ mục 3." in seen_ext_prompts[1][1]
    for k in range(1, 10):
        assert anchors[f"m{k}"] in st2["extract"]["selections"]["1"]

    # 3) Hợp đồng prompt extract.md & label_extract.md
    for rel in ("prompts/extract.md", "prompts/label_extract.md"):
        ptxt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert "Giữ trọn đề mục đánh số" in ptxt
        assert "bắt đầu bản trích chọn từ `3.`" in ptxt
        assert ptxt.index("{{ units_listing }}") < ptxt.index("# NHIỆM VỤ")


def test_bug_075_find_foreign_latin_words_detects_bilingual_slash_paren_and_standalone_without_false_positives():
    """BUG-075: find_foreign_latin_words phải bắt chính xác các dạng rò rỉ tiếng Anh/song ngữ
    của gemini-3.6-flash (`brain/não`, `não/brain`, `brain/trọng lượng não`, `brain (não)`,
    `tụ dịch trong brain`, đầu câu `Brain đóng vai trò...`) khi không có trong bản gốc,
    đồng thời đạt 0% báo nhầm trên tiếng Việt, thuật ngữ/tên riêng có trong bản gốc,
    từ viết tắt IN HOA, đơn vị đo gạch chéo, từ mượn thông dụng và URL."""
    from tomtat.textutil import (
        _COMMON_ENGLISH_LEAK_WORDS,
        _is_vietnamese_syllable,
        find_foreign_latin_words,
    )

    # 0. Bất biến từ điển: không một từ nào trong danh sách chặn trùng âm tiết tiếng Việt
    collisions = [w for w in _COMMON_ENGLISH_LEAK_WORDS if _is_vietnamese_syllable(w)]
    assert collisions == [], f"Từ trùng âm tiết tiếng Việt: {collisions}"

    src = (
        "Các nhà điều tra tại Đại học Vienna ở Áo khám phá giả thuyết tình trạng ứ sắt trong não (BIO) "
        "do suy giảm thiamine (vitamin B1) gây phá vỡ hàng rào máu não (BBB) ở bệnh nhân AUD và ARD. "
        "Nghiên cứu fMRI ghi nhận tích tụ sắt ở thể vân, globus pallidus và nhân răng tiểu não. "
        "Chụp CT hoặc MRI giúp loại trừ u não. Tạp chí Popular Science cũng nhắc đến chế độ ăn 400g rau/ngày."
    )

    # 1. Văn bản tiếng Việt chuẩn + thuật ngữ/tên riêng/viết tắt/đơn vị đo/từ mượn/URL -> 0 lỗi
    clean_vi = (
        "Các nhà nghiên cứu tại Đại học Vienna (Áo) đặt giả thuyết thiếu thiamine (vitamin B1) làm phá vỡ "
        "hàng rào máu não (BBB), gây tình trạng ứ sắt trong não (BIO) ở bệnh nhân AUD/ARD và không lung tung. "
        "Chụp CT/MRI và fMRI cho thấy tích tụ sắt ở globus pallidus, đồng thời theo Popular Science nên ăn "
        "400g rau/ngày, tăng 10-15 cm/năm, tránh lây virus/vi khuẩn, hạn chế purin (thúc đẩy bệnh gout) "
        "và xem thêm tại https://medscape.com/brain/news."
    )
    assert find_foreign_latin_words(clean_vi, preserve_source=src) == []

    # 2. Bắt dạng song ngữ gạch chéo `brain/não` (S86131, S86470), `não/brain`, `brain/trọng` (S86322)
    h_slash = find_foreign_latin_words(
        "Sự suy giảm thiamine gây tích tụ sắt trong brain/não (BIO) và giảm trọng lượng brain/trọng lượng não.",
        preserve_source=src,
    )
    assert any("'brain/não'" in h and "song ngữ gạch chéo" in h for h in h_slash)
    assert any("'brain/trọng'" in h and "song ngữ gạch chéo" in h for h in h_slash)

    h_rev = find_foreign_latin_words("Rối loạn điều hòa sắt trong não/brain ở người bệnh.", preserve_source=src)
    assert len(h_rev) == 1 and "'não/brain'" in h_rev[0]

    # 3. Bắt dạng song ngữ ngoặc `brain (não)` (S86366) và `não (brain)`
    h_paren = find_foreign_latin_words(
        "Chất isoflavon giúp tăng lượng máu lên brain (não) và giảm huyết áp.",
        preserve_source=src,
    )
    assert len(h_paren) == 1 and "'brain (não)'" in h_paren[0] and "song ngữ ngoặc" in h_paren[0]

    h_paren_rev = find_foreign_latin_words("Tổn thương vùng não (brain) do thiếu máu.", preserve_source=src)
    assert len(h_paren_rev) == 1 and "'não (brain)'" in h_paren_rev[0]

    # 4. Bắt từ tiếng Anh phổ thông đứng riêng không có trong bản gốc (`trong brain` như S86269, hoặc đầu câu `Brain`)
    h_stand = find_foreign_latin_words(
        "Cần chụp MRI để loại trừ u não hoặc tụ dịch trong brain trước khi xác định bệnh.",
        preserve_source=src,
    )
    assert len(h_stand) == 1 and "'brain'" in h_stand[0] and "tiếng Anh ngoài bản gốc" in h_stand[0]

    h_sent_start = find_foreign_latin_words("Brain dễ bị tổn thương khi thiếu thiamine.", preserve_source=src)
    assert len(h_sent_start) == 1 and "'Brain'" in h_sent_start[0]

    # 5. Nếu bản gốc THỰC SỰ chứa chữ `brain` (vd tên bài tiếng Anh có từ `brain`), KHÔNG báo lỗi oan
    src_with_brain = src + " Bài gốc có tiêu đề: Brain Iron Overload in AUD."
    assert find_foreign_latin_words("Tình trạng Brain Iron Overload liên quan đến não.", preserve_source=src_with_brain) == []

    # 6. Tên riêng viết hoa giữa câu (vd "Tiến sĩ Heart") không bị báo nhầm
    assert find_foreign_latin_words("Theo Tiến sĩ Heart, bệnh nhân cần nghỉ ngơi.", preserve_source=src) == []


def test_bug_075_check_abstract_pipeline_retry_compress_and_memory_filter_block_foreign_words(tmp_path):
    """BUG-075:
    1) check_abstract/run_checks phải phát ERROR `foreign_word` (`target='abstract'`) khi lọt `brain/não`,
       `brain (não)`, `trong brain`, kích hoạt needs_retry và chặn duyệt/xuất `.docx`.
    2) Khi nháp 1 vừa vượt trần B/T > 70% vừa lọt `brain/não` (y hệt S86131), vòng nén `compress_only`
       lần 2 PHẢI nhận được phản hồi lỗi `foreign_word` để xóa sạch `brain/não`.
    3) format_style_memory PHẢI lọc bỏ mẫu lịch sử cũ chứa `brain/não` hoặc chữ Hán `脑` khỏi prompt.
    4) Prompts system.md, abstract.md (cả 2 nhánh), judge.md đều phải cấm trộn từ tiếng Anh / song ngữ `brain/não`.
    """
    from pathlib import Path
    from tomtat.checks import needs_retry, retry_feedback, run_checks
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.memory import format_style_memory, record_approved_sample
    from tomtat.pipeline import step_abstract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["abstract"]["max_attempts"] = 2

    extract_text = (
        "Sự thiếu hụt vitamin B1 là nguyên nhân chính dẫn đến chứng sa sút trí tuệ do rượu (ARD). "
        "Các nhà điều tra tại Đại học Vienna ở Áo đã khám phá giả thuyết sự tích tụ sắt trong não "
        "do sự phá vỡ hàng rào máu não (BBB) với sự suy giảm thiamine do uống rượu ở bệnh nhân rối loạn "
        "sử dụng rượu (AUD). Một số bằng chứng nêu lên khả năng tình trạng ứ sắt trong não (BIO) đóng "
        "vai trò trong suy giảm nhận thức và sự suy giảm thiamine có ở 80% bệnh nhân AUD là kích thích "
        "chính đối với BIO. Nghiên cứu trên động vật thấy sự thiếu hụt thiamine làm phá vỡ BBB khiến não "
        "dễ tổn thương do tích tụ sắt, vì vậy hướng tiếp cận hợp lý là đánh giá thuốc thải sắt hoặc bổ sung thiamine."
    )
    units_data = {
        "file": "S86131.docx",
        "docs": [
            {
                "n": 1,
                "units": [
                    {"id": 1, "para": 0, "text": extract_text, "words": len(extract_text.split())},
                ],
            }
        ],
        "budget": {
            "total_words": 400,
            "extract_min": 40,
            "extract_max": 200,
            "extract_target_low": 80,
            "extract_target_high": 180,
            "extract_target_mid": 132,
        },
        "query": "",
        "ai_abstract": "",
    }

    # Bản nháp 1 vừa dài > 70% T (~78%) vừa lọt `brain/não` (tái hiện đúng S86131)
    bad_overlong_abs = (
        "Sự thiếu hụt vitamin B1 là nguyên nhân chính dẫn đến chứng sa sút trí tuệ do rượu (ARD). "
        "Các nhà điều tra tại Đại học Vienna ở Áo nêu giả thuyết sự suy giảm thiamine do uống rượu "
        "làm phá vỡ hàng rào máu não (BBB), dẫn đến tình trạng ứ sắt trong brain/não (BIO) ở bệnh nhân "
        "rối loạn sử dụng rượu (AUD). Sự suy giảm thiamine xuất hiện ở 80% bệnh nhân AUD và được xem "
        "là kích thích chính đối với BIO. Nghiên cứu trên động vật cũng ghi nhận thiếu thiamine làm phá vỡ "
        "hàng rào máu não BBB khiến não dễ tổn thương do tích tụ sắt và gây suy giảm nhận thức."
    )
    good_clean_abs = (
        "Sự thiếu hụt vitamin B1 (thiamine) là nguyên nhân chính gây sa sút trí tuệ do rượu (ARD). "
        "Các nhà nghiên cứu tại Đại học Vienna (Áo) đặt giả thuyết thiếu thiamine (có ở 80% bệnh nhân AUD) "
        "làm phá vỡ hàng rào máu não (BBB), gây tình trạng ứ sắt trong não (BIO) và suy giảm nhận thức. "
        "Hướng tiếp cận hợp lý là đánh giá thuốc thải sắt hoặc bổ sung thiamine."
    )

    # 1. check_abstract phải phát ERROR `foreign_word` và kích hoạt needs_retry
    chk_bad = run_checks(units_data, "khoa học", extract_text, bad_overlong_abs, cfg)
    fw_errs = [i for i in chk_bad.errors if i.code == "foreign_word"]
    assert len(fw_errs) == 1
    assert fw_errs[0].target == "abstract"
    assert "'brain/não'" in fw_errs[0].message
    assert chk_bad.ok is False
    assert needs_retry(chk_bad, cfg, target="abstract") is True
    fb = retry_feedback(chk_bad, cfg, target="abstract")
    assert any("brain/não" in m and "tiếng Anh" in m for m in fb)

    chk_good = run_checks(units_data, "khoa học", extract_text, good_clean_abs, cfg)
    assert not any(i.code == "foreign_word" for i in chk_good.errors)

    # 2. step_abstract: lần 1 vượt 70% + dính `brain/não` -> lần 2 compress_only PHẢI mang theo lỗi `brain/não`
    ws = FileWorkspace(tmp_path / "work", "S86131")
    st = {
        "file": "S86131.docx",
        "stem": "S86131",
        "status": "dang_xu_ly",
        "label": {"value": "khoa học"},
        "extract": {"text": extract_text, "selections": {"1": [1]}},
        "abstract": {},
    }
    ws.save_state(st)
    seen_prompts: list[str] = []

    class _LeakCompressThenCleanClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_prompts.append(prompt)
            if len(seen_prompts) == 1:
                return LLMResult(text="", data={"abstract": bad_overlong_abs, "note": "att1"}, model="gemini-3.6-flash", usage={})
            return LLMResult(text="", data={"abstract": good_clean_abs, "note": "att2"}, model="gemini-3.6-flash", usage={})

    renderer = PromptRenderer(Path("prompts"))
    step_abstract(ws, units_data, _LeakCompressThenCleanClient(), renderer, cfg, st)

    assert len(seen_prompts) == 2
    assert "CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP" in seen_prompts[1]
    assert "brain/não" in seen_prompts[1]
    assert "trộn từ tiếng Anh" in seen_prompts[1]
    assert "brain" not in st["abstract"]["text"].lower()
    assert not any(i["code"] == "foreign_word" for i in st["checks"]["issues"])

    # 3. Bộ nhớ tự học `format_style_memory` phải lọc bỏ mẫu bẩn chứa `brain/não` hoặc `脑`
    mem_dir = tmp_path / "mem_work"
    mem_dir.mkdir()
    dirty_st = {"stem": "S86131", "label": {"value": "khoa học"}, "abstract": {"text": bad_overlong_abs}}
    clean_st = {"stem": "S85060", "label": {"value": "khoa học"}, "abstract": {"text": good_clean_abs}}
    dirty_cjk_st = {"stem": "S86485", "label": {"value": "khoa học"}, "abstract": {"text": good_clean_abs.replace("não", "脑")}}
    record_approved_sample(mem_dir, units_data, dirty_st, "khoa học", extract_text, bad_overlong_abs)
    record_approved_sample(mem_dir, {**units_data, "file": "S86485.docx"}, dirty_cjk_st, "khoa học", extract_text, good_clean_abs.replace("não", "脑"))
    record_approved_sample(mem_dir, {**units_data, "file": "S85060.docx"}, clean_st, "khoa học", extract_text, good_clean_abs)

    style_mem = format_style_memory(mem_dir, "khoa học", query_text=extract_text, exclude_stem="S99999")
    assert "S85060" in style_mem
    assert "brain/não" not in style_mem
    assert "脑" not in style_mem
    assert "S86131" not in style_mem
    assert "S86485" not in style_mem

    # 4. Hợp đồng prompt: cả system.md, abstract.md (2 nhánh) và judge.md đều cấm `brain/não`
    for rel in ("prompts/system.md", "prompts/abstract.md", "prompts/judge.md"):
        txt = Path(rel).read_text(encoding="utf-8")
        assert "brain/não" in txt, f"{rel} thiếu cảnh báo cấm viết song ngữ brain/não"
    abs_prompt = Path("prompts/abstract.md").read_text(encoding="utf-8")
    assert abs_prompt.count("brain/não") >= 3, "prompts/abstract.md phải nhắc cấm brain/não ở cả nhánh thường lẫn nhánh rút gọn"


def test_bug_083_style_change_marks_only_abstract_and_judge_stale_never_extract(tmp_path, monkeypatch):
    """BUG-083 (1):
    - `STALE_DEPENDENTS["label"] == ("abstract", "judge")` (tuyệt đối không gồm `"extract"`).
    - Khi đổi phong cách thủ công (`/save` auto_save=True hoặc create_version=True) hoặc qua `AI: Gán nhãn lại`
      (`only_step="label"`):
      1) File mới chỉ có `label` + `extract` (chưa có `abstract` / `judge`) -> `stale_steps == []`, `stale_reason is None`.
      2) File đã có `extract` + `abstract` (không có `judge`) -> `stale_steps == ["abstract"]` (KHÔNG gồm `"extract"`).
      3) File đã có `extract` + `abstract` + `judge` -> `stale_steps == ["abstract", "judge"]` (KHÔNG gồm `"extract"`).
    - Bấm chạy lại `from_abstract` sau khi đổi phong cách thủ công: giữ nguyên nguyên văn `extract` cũ,
      không gọi `label`/`extract`, gọi `abstract` với phong cách mới và xóa sạch `stale_steps`.
    - Ngược lại, `only_step="inspect"` (tách lại câu từ file gốc) VẪN phải đánh dấu `["extract", "abstract"]`
      (và `"judge"` nếu có) vì `extract` thực sự phụ thuộc vào `inspect`.
    """
    import copy
    from tomtat.llm import MockClient
    from tomtat.pipeline import STALE_DEPENDENTS, process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    assert STALE_DEPENDENTS["label"] == ("abstract", "judge")
    assert "extract" not in STALE_DEPENDENTS["label"]
    assert STALE_DEPENDENTS["inspect"] == ("extract", "abstract", "judge")

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)

    class SwitchableLabelClient(MockClient):
        def __init__(self, c, forced_label: str | None = None):
            super().__init__(c)
            self.forced_label = forced_label
            self.seen_styles: list[tuple[str, str]] = []

        def _mock_label(self, ctx, attempt):
            res = super()._mock_label(ctx, attempt)
            if self.forced_label:
                res["label"] = self.forced_label
                for p in res.get("per_doc") or []:
                    p["label"] = self.forced_label
            return res

        def generate_json(self, step, system, prompt, schema, **kwargs):
            ctx = kwargs.get("context") or {}
            if step == "abstract":
                self.seen_styles.append((step, str(ctx.get("style") or "")))
            return super().generate_json(step, system, prompt, schema, **kwargs)

    ws = FileWorkspace(cfg.work_dir, inp)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. File chỉ mới có label + extract (chưa có abstract / judge): đổi phong cách không được báo stale
    cli_le = SwitchableLabelClient(cfg)
    process_file(inp, cfg, cli_le, only_step="label_extract")
    st_le = ws.load_state()
    style_0 = st_le["label"]["value"]
    style_1 = "chính luận" if style_0 != "chính luận" else "khoa học"
    assert st_le["extract"]["text"] and not st_le["abstract"]["text"]

    r_no_abs = tc.post(
        "/api/file/M54629/save",
        json={
            "style": style_1,
            "extract": st_le["extract"]["text"],
            "abstract": "",
            "auto_save": True,
        },
    )
    assert r_no_abs.status_code == 200
    assert r_no_abs.get_json()["state"]["stale_steps"] == []
    assert r_no_abs.get_json()["state"]["stale_reason"] is None

    relabel_only_le = SwitchableLabelClient(cfg, forced_label=style_0)
    out_relabel_le = process_file(inp, cfg, relabel_only_le, only_step="label")
    assert out_relabel_le["state"]["stale_steps"] == []
    assert out_relabel_le["state"]["stale_reason"] is None

    # 2. Chạy đủ pipeline để có extract + abstract (judge=None)
    process_file(inp, cfg, SwitchableLabelClient(cfg), force=True, restart=True)
    st_full = ws.load_state()
    orig_style = st_full["label"]["value"]
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"
    orig_extract_text = st_full["extract"]["text"]
    assert st_full["stale_steps"] == []

    # 2a. Đổi phong cách thủ công (auto_save=True) -> chỉ stale ['abstract']
    r_man = tc.post(
        "/api/file/M54629/save",
        json={
            "style": alt_style,
            "extract": orig_extract_text,
            "abstract": st_full["abstract"]["text"],
            "auto_save": True,
        },
    )
    assert r_man.status_code == 200
    d_man = r_man.get_json()
    assert d_man["state"]["stale_steps"] == ["abstract"]
    assert "extract" not in d_man["state"]["stale_steps"]
    assert orig_style in (d_man["state"]["stale_reason"] or "")
    assert alt_style in (d_man["state"]["stale_reason"] or "")

    # 2b. Bấm chạy nối tiếp từ Biên soạn (from_abstract) -> giữ nguyên extract, không gọi label/extract, xóa sạch stale
    spy_abs = SwitchableLabelClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_abs)
    r_fabs = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "from_abstract",
            "style": alt_style,
            "extract": orig_extract_text,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_fabs.status_code == 200
    d_fabs = r_fabs.get_json()
    assert d_fabs["ok"] is True
    assert "label" not in spy_abs.calls
    assert "extract" not in spy_abs.calls
    assert "abstract" in spy_abs.calls
    assert ("abstract", alt_style) in spy_abs.seen_styles
    assert d_fabs["state"]["extract"]["text"] == orig_extract_text
    assert d_fabs["state"]["stale_steps"] == []
    assert d_fabs["state"]["stale_reason"] is None

    # 3. Khi đã có judge: đổi phong cách thủ công (và qua AI: Gán nhãn lại) chỉ đánh dấu ['abstract', 'judge']
    st_j = ws.load_state()
    st_j["judge"] = {"average": 4.5, "relevance": 4.5, "coherence": 4.5, "consistency": 4.5, "fluency": 4.5}
    ws.save_state(st_j)
    ws.save_draft_version(copy.deepcopy(st_j), source="user", note="Mốc có judge")

    r_man_j = tc.post(
        "/api/file/M54629/save",
        json={
            "style": orig_style,
            "extract": st_j["extract"]["text"],
            "abstract": st_j["abstract"]["text"],
            "auto_save": False,
        },
    )
    assert r_man_j.status_code == 200
    assert r_man_j.get_json()["state"]["stale_steps"] == ["abstract", "judge"]

    relabel_j = SwitchableLabelClient(cfg, forced_label=alt_style)
    out_relabel_j = process_file(inp, cfg, relabel_j, only_step="label")
    assert out_relabel_j["label_changed"] is True
    assert out_relabel_j["state"]["stale_steps"] == ["abstract", "judge"]

    # 4. Chạy only_step='inspect' vẫn phải đánh dấu đủ ['extract', 'abstract', 'judge']
    out_insp = process_file(inp, cfg, SwitchableLabelClient(cfg), only_step="inspect")
    assert out_insp["state"]["stale_steps"] == ["extract", "abstract", "judge"]


def test_bug_083_frontend_label_change_prompt_highlights_only_abstract_and_hides_from_extract():
    """BUG-083 (2): Giao diện Web khi đổi phong cách (stale_steps=['abstract'] hoặc ['abstract', 'judge']):
    - Không highlight thẻ `2. Bản trích chọn` (`#card-extract` không có `.card-stale`, `#stale-badge-extract` ẩn).
    - Highlight thẻ `3. Bản biên soạn` (`#card-abstract` có `.card-stale`, `#stale-badge-abstract` hiện).
    - Hiển thị khung gợi ý `#label-stale-prompt` nêu rõ Bản trích chọn có thể giữ nguyên, chỉ cung cấp nút
      `from_abstract` + `Giữ nguyên (không sửa)` và KHÔNG hiển thị nút `from_extract`.
    - Toast `applyRerunOutcome` khi `step='label'` đổi nhãn chỉ nhắc `Bản biên soạn` (không nhắc `Bản trích chọn`).
    """
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (web_dir / "static" / "modules").resolve().as_uri()
    script = textwrap.dedent(f"""\
    import assert from "node:assert/strict";

    function makeClassList() {{
      return {{
        _set: new Set(),
        add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
        remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
        toggle(x, force) {{
          if (force === undefined) {{
            if (this._set.has(x)) this._set.delete(x);
            else this._set.add(x);
          }} else if (force) this._set.add(x);
          else this._set.delete(x);
        }},
        contains(x) {{ return this._set.has(x); }},
      }};
    }}

    function makeEl(id = "") {{
      const el = {{
        id, value: "", textContent: "", innerHTML: "", disabled: false,
        dataset: {{}}, style: {{}},
        addEventListener() {{}},
        removeAttribute() {{}},
        querySelectorAll() {{ return []; }},
      }};
      el.classList = makeClassList();
      return el;
    }}

    const els = new Map();
    for (const id of [
      "suspicious-review-banner", "card-extract", "stale-badge-extract",
      "card-abstract", "stale-badge-abstract", "judge-card", "stale-badge-judge",
      "flags-box", "label-stale-prompt", "abstract-stale-prompt", "sel-style",
      "txt-extract", "txt-abstract", "btn-approve", "btn-save", "btn-rollback-prev",
      "cur-version-badge", "version-dirty-badge", "versions-count", "versions-count-btn",
      "btn-stop-file-ai", "cur-status", "batch-progress", "btn-stop-batch", "btn-run-pending", "toast"
    ]) {{
      els.set(id, makeEl(id));
    }}
    els.get("label-stale-prompt").classList.add("hidden");
    els.get("abstract-stale-prompt").classList.add("hidden");

    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: () => [],
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ applyRerunOutcome, renderFlagsAndStale }} = await import("{modules_dir}/editor.js");

    // 1. Đổi phong cách khi có abstract + judge -> chỉ đánh dấu abstract & judge, không đánh dấu card-extract
    els.get("sel-style").value = "chính luận";
    store.CURRENT_STEM = "M54629";
    store.CURRENT_STATE = {{
      stem: "M54629",
      label: {{ value: "chính luận" }},
      flags: [],
      stale_steps: ["abstract", "judge"],
      stale_reason: "Nhãn phong cách đã thay đổi từ 'báo chí - công luận' sang 'chính luận'",
    }};
    renderFlagsAndStale();

    assert.equal(els.get("card-extract").classList.contains("card-stale"), false);
    assert.equal(els.get("stale-badge-extract").classList.contains("hidden"), true);
    assert.equal(els.get("card-abstract").classList.contains("card-stale"), true);
    assert.equal(els.get("stale-badge-abstract").classList.contains("hidden"), false);
    assert.equal(els.get("judge-card").classList.contains("card-stale"), true);
    assert.equal(els.get("stale-badge-judge").classList.contains("hidden"), false);
    assert.equal(els.get("label-stale-prompt").classList.contains("hidden"), false);
    assert.equal(els.get("abstract-stale-prompt").classList.contains("hidden"), true);

    const html = els.get("label-stale-prompt").innerHTML;
    assert.ok(html.includes('data-stale-rerun="from_abstract"'));
    assert.ok(html.includes('data-stale-dismiss="1"'));
    assert.ok(!html.includes('data-stale-rerun="from_extract"'));
    assert.ok(html.includes("không phụ thuộc phong cách"));

    // 2. Toast khi step='label' đổi nhãn chỉ nhắc Bản biên soạn (+ Điểm G-Eval), không nhắc Bản trích chọn
    applyRerunOutcome("M54629", "label", "Gán nhãn", {{
      label_changed: true,
      previous_label: "báo chí - công luận",
      new_label: "chính luận",
      state: {{ label: {{ value: "chính luận" }}, stale_steps: ["abstract"] }},
    }});
    const toastTxt = els.get("toast").textContent;
    assert.ok(toastTxt.includes("Bản biên soạn"));
    assert.ok(!toastTxt.includes("Bản trích chọn"));
    """)

    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert res.returncode == 0, f"Node test failed:\n{res.stderr}\n{res.stdout}"


def test_bug_085_find_improper_abbreviations_detects_vietnamese_slang_and_novel_without_false_positives():
    """BUG-085: find_improper_abbreviations phải bắt chính xác 4 lớp từ viết tắt phi chuẩn trong bản biên soạn:
    (1) mẫu báo chí/hành chính/chức danh rút gọn (SN 1989, Công ty CP, H.Long Thành, Q.1, Tp Hà nội, GS/PGS.TS/BS, ĐH/BV, vd:),
    (2) viết tắt chính trị/quốc gia/tổ chức tiếng Việt (CS, VN, ĐCSVN, CSVN như S100019; ĐCSTQ, ĐBQH, BCH, HĐQT, NXB, XSKT, HTX, TNTP, GD&TĐ),
    (3) viết tắt khẩu ngữ/tin nhắn (ko, đc, dc, cty, sđt, mng, mn, đ/c, đ/v),
    (4) từ viết tắt IN HOA mới tinh AI tự tạo không có trong văn bản gốc;
    đồng thời đạt 0% báo nhầm trên viết tắt quốc tế/chuẩn thông dụng có trong bản gốc (USD, GDP, EU, FBI, WHO, CEO, MRI, CT,
    TP.HCM, Công ty TNHH), số hiệu văn bản (238/2019/EIB/NQ-HĐQT), viết tắt tổ chức dài đã giải nghĩa trong bài
    (Đảng Cộng sản Trung Quốc (ĐCSTQ)), tên đệm người nước ngoài (Tibor P. Nagy Jr., Washington, D.C.), bút danh (NVL),
    mã hiệu (MH17, DS-2019), Computer Science (CS), số La Mã và URL/email."""
    from tomtat.textutil import (
        _CONTEXT_IMPROPER_VI_ABBREVS,
        _STRICT_IMPROPER_VI_ABBREVS,
        _is_vietnamese_syllable,
        find_improper_abbreviations,
    )

    # 0. Bất biến từ điển: không một mã viết tắt IN HOA trần nào được trùng âm tiết tiếng Việt
    #    (tránh báo nhầm câu/tiêu đề viết IN HOA như "TRỞ THÀNH TƯ VẤN VIÊN BẢO HIỂM")
    all_upper_keys = list(_STRICT_IMPROPER_VI_ABBREVS) + list(_CONTEXT_IMPROPER_VI_ABBREVS)
    vi_collisions = [k for k in all_upper_keys if k.isalpha() and _is_vietnamese_syllable(k)]
    assert vi_collisions == [], f"Mã viết tắt trùng âm tiết tiếng Việt: {vi_collisions}"

    # 1. Tái hiện chính xác trường hợp thực tế S100019.docx (ngay cả khi bản gốc cũng chứa CS, VN, ĐCSVN, CSVN)
    src_s100019 = (
        "Chế độ CS luôn tìm cách tước đoạt nhân phẩm. Ở VN thì luật pháp được vận dụng để phục vụ lợi ích của ĐCSVN. "
        "Nhà nước CS chuyên lợi dụng nguyên tắc này. Chế độ độc tài như CSVN sợ hai quyền này nhất."
    )
    abs_s100019 = (
        "Một là, xã hội tôn trọng nhân phẩm từng cá nhân, trong khi chế độ CS bị cho là tìm cách tước đoạt nhân phẩm. "
        "Hai là, dân chủ tôn trọng bình đẳng, trái nhận định luật pháp ở VN phục vụ lợi ích của ĐCSVN. "
        "Ba là, khác nhà nước CS bị cáo buộc lợi dụng nguyên tắc này. "
        "Năm là, quyền tự do bị cho là bị chế độ độc tài như CSVN đàn áp."
    )
    hits_19 = find_improper_abbreviations(abs_s100019, preserve_source=src_s100019)
    joined_19 = "\n".join(hits_19)
    for tok, full in (("CS", "Cộng sản"), ("VN", "Việt Nam"), ("ĐCSVN", "Đảng Cộng sản Việt Nam"), ("CSVN", "Cộng sản Việt Nam")):
        assert f"'{tok}'" in joined_19 and full in joined_19, f"Phải bắt '{tok}' -> '{full}', nhận được: {hits_19}"

    # Khi đã viết đầy đủ -> 0 lỗi
    clean_s100019 = (
        "Một là, xã hội tôn trọng nhân phẩm từng cá nhân, trong khi chế độ Cộng sản bị cho là tìm cách tước đoạt nhân phẩm. "
        "Hai là, dân chủ tôn trọng bình đẳng, trái nhận định luật pháp ở Việt Nam phục vụ lợi ích của Đảng Cộng sản Việt Nam. "
        "Ba là, khác nhà nước Cộng sản bị cáo buộc lợi dụng nguyên tắc này. "
        "Năm là, quyền tự do bị cho là bị chế độ độc tài như Cộng sản Việt Nam đàn áp."
    )
    assert find_improper_abbreviations(clean_s100019, preserve_source=src_s100019) == []

    # 2. Mẫu báo chí / hành chính / chức danh rút gọn & tổ chức chưa giải nghĩa
    journal_text = (
        "Anh Nguyễn Viết Thanh (SN 1989) ở H.Long Thành và Q.1, làm tại Công ty CP Minh Phát, "
        "được UBND Tp Hà Nội khen thưởng. GS Hoàng Chí Bảo, PGS.TS. Trần Minh và BS. Nguyễn An từ BV Bạch Mai "
        "cùng sinh viên ĐH Bách khoa trao đổi với ĐBQH Phạm Phú Quốc, BCH Đảng bộ tỉnh, Chủ tịch HĐQT Công ty XSKT, "
        "HTX Sức sống xanh, Đội TNTP Hồ Chí Minh, NXB Folio và Báo GD&TĐ (vd: quy trình mới)."
    )
    h_jour = find_improper_abbreviations(journal_text, preserve_source=journal_text, max_items=25)
    joined_j = "\n".join(h_jour)
    for expected in (
        "'SN 1989'", "'Công ty CP'", "'H.Long Thành'", "'Q.1'", "'Tp Hà'", "'GS'", "'PGS.TS.'",
        "'BS.'", "'BV Bạch'", "'ĐH Bách'", "'ĐBQH'", "'BCH'", "'HĐQT'", "'XSKT'", "'HTX'",
        "'TNTP'", "'NXB'", "'GD&TĐ'", "'vd:'",
    ):
        assert expected in joined_j, f"Thiếu phát hiện {expected} trong: {h_jour}"

    # 3. Viết tắt khẩu ngữ / tin nhắn / gạch chéo
    slang_text = "Bài viết cho rằng ko thể giải quyết đc nếu cty không cung cấp sđt và đ/c cho mng biết dc hay đ/v."
    h_slang = find_improper_abbreviations(slang_text, preserve_source=slang_text, max_items=15)
    joined_s = "\n".join(h_slang)
    for tok in ("'ko'", "'đc'", "'cty'", "'sđt'", "'đ/c'", "'mng'", "'dc'", "'đ/v'"):
        assert tok in joined_s, f"Thiếu phát hiện viết tắt khẩu ngữ {tok} trong: {h_slang}"

    # 4. Lớp 4: AI tự ý bịa từ viết tắt IN HOA mới không có trong bản gốc (vd tự rút 'Ủy ban nhân dân' -> 'UBND', 'Chính phủ' -> 'CP')
    src_full = "Ủy ban nhân dân tỉnh và Ngân hàng Nhà nước phối hợp triển khai gói tín dụng mới."
    abs_ai_invented = "UBND tỉnh và NHNN phối hợp triển khai gói tín dụng mới."
    h_novel = find_improper_abbreviations(abs_ai_invented, preserve_source=src_full)
    joined_n = "\n".join(h_novel)
    assert "'UBND'" in joined_n and "'NHNN'" in joined_n, f"Phải bắt viết tắt mới AI tự tạo: {h_novel}"

    # 5. KHÔNG báo nhầm (0% false positive) các trường hợp hợp lệ trong tiếng Việt chuẩn
    src_valid = (
        "Tại TP.HCM, Công ty TNHH Xuất nhập khẩu Thiên Nhiên Việt thu 300 tỉ USD, tăng trưởng GDP 7%, "
        "hợp tác với EU, WHO, FBI, CEO của GE và quỹ SSI Research theo chuẩn KPI, SWOT, BOT và F&B. "
        "Ngày 22/05/2019 ban hành Nghị quyết số 238/2019/EIB/NQ-HĐQT về bệnh viện chụp MRI và CT. "
        "Theo truyền thông Đảng Cộng sản Trung Quốc (ĐCSTQ), cơ quan truyền thông ĐCSTQ thông báo tình hình Đại hội XIII. "
        "Mỹ bổ nhiệm ông Tibor P. Nagy Jr. làm việc tại Washington, D.C. về vụ MH17, mẫu đơn DS-2019 và bút danh NVL. "
        "Ngành khoa học máy tính hay Computer Science (CS) tại https://vnexpress.net/vn/cs-news và liên hệ info@vn.org."
    )
    assert find_improper_abbreviations(src_valid, preserve_source=src_valid) == []

    # Dòng tiêu đề / câu viết IN HOA toàn bộ tiếng Việt (kể cả có chữ `TƯ` trong `TƯ VẤN VIÊN`) không bị bắt nhầm
    abs_caps_heading = (
        "TRƯỚC KHI TRỞ THÀNH TƯ VẤN VIÊN BẢO HIỂM, BẠN HÃY NHỚ KỸ 10 ĐIỀU NÀY!\n"
        "CUA CẬY CÀNG, CÁ CẬY VÂY VÀ NẠN ẢO TƯỞNG QUYỀN LỰC\n"
        "Bài viết phân tích thực trạng xã hội."
    )
    assert find_improper_abbreviations(abs_caps_heading, preserve_source=abs_caps_heading) == []
    # Nhưng `TƯ` đứng riêng xen giữa văn bản chữ thường (vd `Hội nghị TƯ Đảng`) vẫn phải bị bắt là viết tắt `Trung ương`
    h_tu = find_improper_abbreviations("Hội nghị TƯ Đảng bàn phương hướng phát triển.", preserve_source="Hội nghị TƯ Đảng.")
    assert any("'TƯ'" in x and "Trung ương" in x for x in h_tu), f"Phải bắt 'TƯ' viết tắt Trung ương: {h_tu}"


def test_bug_085_check_abstract_pipeline_retry_compress_memory_and_prompts_block_abbreviations(tmp_path):
    """BUG-085:
    1) check_abstract/run_checks phải phát ERROR `improper_abbreviation` (`target='abstract'`) khi bản biên soạn
       chứa viết tắt phi chuẩn như `CS`, `VN`, `ĐCSVN`, `CSVN`, kích hoạt `needs_retry` và chặn duyệt/xuất `.docx`.
    2) Khi nháp 1 vừa vượt trần B/T > 70% vừa dính viết tắt `CS`/`VN`/`ĐCSVN`/`CSVN`, vòng nén `compress_only`
       lần 2 trong `step_abstract` PHẢI nhận được phản hồi lỗi `improper_abbreviation` và sửa sạch ở lần 2.
    3) `format_style_memory` PHẢI lọc bỏ mẫu lịch sử cũ chứa viết tắt phi chuẩn (`SN 1980`, `CS`, `VN`, `ĐCSVN`...)
       khỏi prompt biên soạn.
    4) Prompts `system.md`, `abstract.md` (cả nhánh thường & `compress_only`, vẫn giữ doc-first `LCP < 250`),
       và `judge.md` đều phải cấm rõ viết tắt tùy tiện và yêu cầu viết đầy đủ.
    """
    from pathlib import Path
    from tomtat.checks import needs_retry, retry_feedback, run_checks
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.memory import format_style_memory, record_approved_sample
    from tomtat.pipeline import step_abstract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["abstract"]["max_attempts"] = 2

    extract_text = (
        "NHỮNG TÍNH CHẤT CƠ BẢN CỦA MỘT NỀN DÂN CHỦ\n"
        "1. Xã hội phải tôn trọng nhân phẩm của từng cá nhân, bất kể địa vị và lai lịch. "
        "Chế độ CS luôn tìm cách tước đoạt nhân phẩm để biến người dân thành công cụ sản xuất và phục tòng chế độ.\n"
        "2. Tôn trọng sự bình đẳng giữa các công dân. Dân chủ bảo đảm tất cả mọi công dân đều được luật pháp đối xử bình đẳng. "
        "Ở VN thì luật pháp, kể cả Hiến pháp, được vận dụng để phục vụ lợi ích của ĐCSVN.\n"
        "3. Dân chủ được vận hành trên cơ bản là thiểu số phải phục tòng đa số, nhưng ý kiến và quyền lợi của thiểu số luôn được tôn trọng. "
        "Nhà nước CS chuyên lợi dụng nguyên tắc này bằng cách nhân danh nhân dân để áp đặt chính sách.\n"
        "5. Quyền tự do cá nhân được phổ cập và tôn trọng tối đa, gồm tự do tư tưởng và tự do phát biểu. "
        "Chế độ độc tài như CSVN sợ hai quyền này nhất nên sẵn sàng dùng điều luật mơ hồ để đàn áp người chống đối."
    )
    units_data = {
        "file": "S100019.docx",
        "docs": [
            {
                "n": 1,
                "units": [
                    {"id": 1, "para": 0, "text": extract_text, "words": len(extract_text.split())},
                ],
            }
        ],
        "budget": {
            "total_words": 500,
            "extract_min": 50,
            "extract_max": 250,
            "extract_target_low": 100,
            "extract_target_high": 225,
            "extract_target_mid": 165,
        },
        "query": "",
        "ai_abstract": "",
    }

    # Nháp 1 vừa vượt trần B/T > 70% (~78%, nằm trong dải 70%-90% để đi nhánh compress_only) vừa lọt CS, VN, ĐCSVN, CSVN
    bad_overlong_abs = (
        "Văn bản bàn về những tính chất cơ bản của nền dân chủ với bốn luận điểm đối chiếu. "
        "Một là, xã hội phải tôn trọng nhân phẩm của từng cá nhân bất kể địa vị và lai lịch, trong khi chế độ CS bị cho là tìm cách tước đoạt nhân phẩm để biến người dân thành công cụ sản xuất. "
        "Hai là, dân chủ tôn trọng bình đẳng giữa các công dân và mọi người đều được luật pháp đối xử bình đẳng, trái nhận định luật pháp ở VN phục vụ lợi ích của ĐCSVN. "
        "Ba là, thiểu số phục tòng đa số nhưng ý kiến, quyền lợi thiểu số vẫn được tôn trọng, khác cáo buộc nhà nước CS lợi dụng nguyên tắc này. "
        "Bốn là, tự do tư tưởng và tự do phát biểu bị cho là bị chế độ độc tài như CSVN đàn áp."
    )
    good_clean_abs = (
        "Bàn về các tính chất cơ bản của nền dân chủ, văn bản nêu bốn luận điểm đối chiếu. "
        "Một là, xã hội tôn trọng nhân phẩm từng cá nhân bất kể địa vị, lai lịch, trái với cáo buộc chế độ Cộng sản tìm cách tước đoạt nhân phẩm. "
        "Hai là, mọi công dân được luật pháp đối xử bình đẳng, khác nhận định luật pháp tại Việt Nam phục vụ lợi ích của Đảng Cộng sản Việt Nam. "
        "Ba là, thiểu số phục tòng đa số nhưng vẫn được tôn trọng quyền lợi, khác cáo buộc nhà nước Cộng sản lợi dụng nguyên tắc này. "
        "Bốn là, tự do tư tưởng và tự do phát biểu được tôn trọng tối đa, bị cho là bị chế độ độc tài như Cộng sản Việt Nam đàn áp."
    )

    # 1. check_abstract phát ERROR improper_abbreviation và kích hoạt needs_retry
    chk_bad = run_checks(units_data, "chính luận", extract_text, bad_overlong_abs, cfg)
    ab_errs = [i for i in chk_bad.errors if i.code == "improper_abbreviation"]
    assert len(ab_errs) == 1
    assert ab_errs[0].target == "abstract"
    assert "'CS'" in ab_errs[0].message and "'VN'" in ab_errs[0].message
    assert "'ĐCSVN'" in ab_errs[0].message and "'CSVN'" in ab_errs[0].message
    assert chk_bad.ok is False
    assert needs_retry(chk_bad, cfg, target="abstract") is True
    fb = retry_feedback(chk_bad, cfg, target="abstract")
    assert any("viết tắt" in m and "Việt Nam" in m for m in fb)

    chk_good = run_checks(units_data, "chính luận", extract_text, good_clean_abs, cfg)
    assert not any(i.code == "improper_abbreviation" for i in chk_good.errors)

    # 2. step_abstract: lần 1 vượt 70% + dính viết tắt -> lần 2 compress_only PHẢI mang theo lỗi improper_abbreviation
    ws = FileWorkspace(tmp_path / "work", "S100019")
    st = {
        "file": "S100019.docx",
        "stem": "S100019",
        "status": "dang_xu_ly",
        "label": {"value": "chính luận"},
        "extract": {"text": extract_text, "selections": {"1": [1]}},
        "abstract": {},
    }
    ws.save_state(st)
    seen_prompts: list[str] = []

    class _AbbrevCompressThenCleanClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_prompts.append(prompt)
            if len(seen_prompts) == 1:
                return LLMResult(text="", data={"abstract": bad_overlong_abs, "note": "att1"}, model="gemini-3.8-flash", usage={})
            return LLMResult(text="", data={"abstract": good_clean_abs, "note": "att2"}, model="gemini-3.8-flash", usage={})

    renderer = PromptRenderer(Path("prompts"))
    step_abstract(ws, units_data, _AbbrevCompressThenCleanClient(), renderer, cfg, st)

    assert len(seen_prompts) == 2
    assert "CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP" in seen_prompts[1]
    assert "viết tắt" in seen_prompts[1]
    assert "'ĐCSVN'" in seen_prompts[1]
    assert not any(i["code"] == "improper_abbreviation" for i in st["checks"]["issues"])
    assert "Đảng Cộng sản Việt Nam" in st["abstract"]["text"]

    # 3. Bộ nhớ tự học `format_style_memory` phải lọc bỏ mẫu lịch sử cũ chứa viết tắt phi chuẩn
    mem_dir = tmp_path / "mem_work"
    mem_dir.mkdir()
    dirty_st = {"stem": "S100019", "label": {"value": "chính luận"}, "abstract": {"text": bad_overlong_abs}}
    clean_st = {"stem": "S100099", "label": {"value": "chính luận"}, "abstract": {"text": good_clean_abs}}
    record_approved_sample(mem_dir, units_data, dirty_st, "chính luận", extract_text, bad_overlong_abs)
    record_approved_sample(mem_dir, {**units_data, "file": "S100099.docx"}, clean_st, "chính luận", extract_text, good_clean_abs)

    style_mem = format_style_memory(mem_dir, "chính luận", query_text=extract_text, exclude_stem="S99999")
    assert "S100099" in style_mem
    assert "S100019" not in style_mem
    abs_section = style_mem.split("**Bản biên soạn chuẩn đã duyệt:**", 1)[1]
    assert "ĐCSVN" not in abs_section
    assert "CSVN" not in abs_section
    assert "Đảng Cộng sản Việt Nam" in abs_section

    # 4. Hợp đồng prompt: system.md, abstract.md (cả 2 nhánh) và judge.md đều cấm viết tắt phi chuẩn và giữ LCP < 250
    for rel in ("prompts/system.md", "prompts/abstract.md", "prompts/judge.md"):
        txt = Path(rel).read_text(encoding="utf-8")
        assert "ĐCSVN" in txt and "viết tắt" in txt, f"{rel} thiếu quy định cấm viết tắt phi chuẩn"
    abs_prompt = Path("prompts/abstract.md").read_text(encoding="utf-8")
    assert abs_prompt.count("ĐCSVN") >= 3, "prompts/abstract.md phải cấm viết tắt phi chuẩn ở cả nhánh thường lẫn nhánh rút gọn"

    targets = {"direction": "shorter", "short_max": 120, "short_low": 80, "short_high": 100}
    docs_mock = [{"n": 1, "units": []}]
    p1 = renderer.render(
        "abstract.md", style="chính luận", docs=docs_mock, extract="Nội dung A duy nhất khác biệt hoàn toàn.",
        extract_words=80, targets=targets, ratio_limit=0.7, style_guide="", merged_source="Văn bản A rất riêng biệt.",
    )
    p2 = renderer.render(
        "abstract.md", style="chính luận", docs=docs_mock, extract="Nội dung B hoàn toàn khác văn bản kia.",
        extract_words=80, targets=targets, ratio_limit=0.7, style_guide="", merged_source="Văn bản B chẳng giống chút nào.",
    )
    lcp = 0
    for a, b in zip(p1, p2):
        if a != b:
            break
        lcp += 1
    assert lcp < 250, f"prompts/abstract.md phá vỡ doc-first LCP < 250 (lcp={lcp})"


def test_bug_087_reactionary_content_guidelines_in_prompts_skills_and_doc_first_lcp():
    """BUG-087: Mọi tầng hướng dẫn/prompt/schema/skill biên soạn và chấm điểm PHẢI khóa đủ 4 quy tắc
    xử lý văn bản phản động, xuyên tạc, chống phá chế độ (S99735.docx), đồng thời giữ nguyên
    bất biến doc-first LCP < 250 (BUG-059) ở cả hai nhánh của prompts/abstract.md và prompts/judge.md."""
    from tomtat.prompts import ABSTRACT_SCHEMA, JUDGE_SCHEMA, PromptRenderer

    # 1. Toàn bộ tài liệu hướng dẫn lõi phải chứa đủ 4 nhóm quy tắc
    full_rule_files = [
        "prompts/system.md",
        "prompts/abstract.md",
        "prompts/styles/chinh-luan.md",
        ".agents/skills/tomtat-batch/SKILL.md",
    ]
    required_phrases = [
        "phản động",
        "xuyên tạc lịch sử",
        "ngôi thứ ba",
        "tuột",
        "Một là",
        "xuyên tạc rằng",
        "quy chụp",
        "quy kết chủ quan",
        "cáo buộc phiến diện",
        "gán ghép",
        "cổ súy",
        "lập luận rằng",
        "ngoặc kép",
        "chế độ toàn trị",
        "độc quyền chân lý",
        "ách độc tài",
        "BARTScore",
        "self-check",
    ]
    for rel in full_rule_files:
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        for phrase in required_phrases:
            assert phrase in txt, f"{rel} thiếu quy tắc BUG-087 ('{phrase}')"

    # 2. Style guides khác dễ gặp nội dung chống phá (báo chí, sinh hoạt) và judge/distill_rules
    for rel in (
        "prompts/styles/bao-chi.md",
        "prompts/styles/sinh-hoat.md",
        "prompts/judge.md",
    ):
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        for phrase in ("phản động", "tuột", "xuyên tạc rằng", "quy chụp", "ngoặc kép", "chế độ toàn trị"):
            assert phrase in txt, f"{rel} thiếu nhắc quy tắc xử lý nội dung phản động ('{phrase}')"

    distill_txt = (PROJECT_ROOT / "prompts/distill_rules.md").read_text(encoding="utf-8")
    assert "phản động" in distill_txt and "ngôi thứ ba" in distill_txt

    # 3. JSON Schema (ABSTRACT_SCHEMA & JUDGE_SCHEMA) cũng phải phản ánh rõ
    assert "phản động" in ABSTRACT_SCHEMA["properties"]["note"]["description"]
    assert "tuột" in JUDGE_SCHEMA["properties"]["issues"]["description"]
    assert "phản động" in JUDGE_SCHEMA["properties"]["issues"]["description"]

    # 4. Cả hai nhánh (thường & compress_only) của prompts/abstract.md đều phải chứa quy tắc & giữ doc-first LCP < 250
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    docs_mock = [{"n": 1, "words": 200}]
    targets = {"direction": "shorter", "short_max": 120, "short_low": 80, "short_high": 100}
    cinfo = {
        "prev_words": 150,
        "prev_pct": "85.0",
        "excess_words": 30,
        "goal_low": 80,
        "goal_high": 100,
        "cut_pct": 35,
        "line_count": 4,
        "avg_words_per_line": 37,
    }
    style_guide_cl = renderer.style_guide("chính luận")

    def _lcp_len(a: str, b: str) -> int:
        n = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            n += 1
        return n

    doc_a = "Hồ sơ độc lập A về quy hoạch hạ tầng đô thị miền Trung năm 2026."
    doc_b = "Hồ sơ độc lập B về nghiên cứu giống lúa chịu mặn tại đồng bằng sông Cửu Long."

    # 4a. Nhánh thường của abstract.md
    ab_norm_a = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_a,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract="",
        compress_only=False,
        compress_info=None,
        learned_style_memory="",
        query="",
        source_text=doc_a,
        merged_source=f"【{doc_a}】",
    )
    ab_norm_b = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_b,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract="",
        compress_only=False,
        compress_info=None,
        learned_style_memory="",
        query="",
        source_text=doc_b,
        merged_source=f"【{doc_b}】",
    )
    assert _lcp_len(ab_norm_a, ab_norm_b) < 250, "abstract.md (nhánh thường) phá vỡ doc-first LCP < 250"
    for phrase in ("Bước kiểm tra trước khi biên soạn", "xuyên tạc rằng", "chế độ toàn trị", "self-check"):
        assert phrase in ab_norm_a, f"abstract.md (nhánh thường) thiếu '{phrase}'"

    # 4b. Nhánh compress_only của abstract.md
    ab_comp_a = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_a,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract=doc_a,
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        source_text="",
        merged_source="",
    )
    ab_comp_b = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_b,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract=doc_b,
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        source_text="",
        merged_source="",
    )
    assert _lcp_len(ab_comp_a, ab_comp_b) < 250, "abstract.md (nhánh compress_only) phá vỡ doc-first LCP < 250"
    for phrase in ("tuột", "xuyên tạc rằng", "chế độ toàn trị", "self-check"):
        assert phrase in ab_comp_a, f"abstract.md (nhánh compress_only) thiếu '{phrase}'"

    # 4c. judge.md vẫn giữ doc-first LCP < 250 và có đủ tiêu chí kiểm tra nội dung phản động
    jg_a = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=style_guide_cl,
        docs=docs_mock,
        query="",
        extract=doc_a,
        abstract=f"Tóm tắt A: {doc_a}",
        abstract_words=20,
        source_text=doc_a,
        merged_source=f"【{doc_a}】",
    )
    jg_b = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=style_guide_cl,
        docs=docs_mock,
        query="",
        extract=doc_b,
        abstract=f"Tóm tắt B: {doc_b}",
        abstract_words=20,
        source_text=doc_b,
        merged_source=f"【{doc_b}】",
    )
    assert _lcp_len(jg_a, jg_b) < 250, "judge.md phá vỡ doc-first LCP < 250"
    for phrase in ("phản động", "tuột", "xuyên tạc rằng", "ngoặc kép", "bịa thêm luận điểm phản bác"):
        assert phrase in jg_a, f"judge.md thiếu tiêu chí chấm '{phrase}'"


def test_bug_095_check_extract_glued_unpunctuated_same_para_units_no_newlines():
    """BUG-095 (1):
    - `assemble_extract` PHẢI giữ nguyên các đơn vị cùng đoạn trên 1 dòng (không tự chèn `\n`)
      để giữ nguyên bố cục đoạn văn giống văn bản gốc.
    - `check_extract` PHẢI phân rã và xác minh đúng nguyên văn cho dãy đơn vị nhảy cóc dính liền
      (không dấu chấm hoặc sau dấu chấm là chữ thường), không báo `not_verbatim`/`out_of_order`/`mid_cut`,
      và điền đầy đủ `matched_units` + từng câu `status='ok'` trong `extract_sentences`.
    - Hỗ trợ đúng cả trường hợp câu lặp giống hệt nhau trong nguồn (chọn đúng vị trí sau) và
      dừng tại dấu kết câu hợp lệ trong một đơn vị gộp nối tiếp với đơn vị chữ thường (BUG-062).
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.units import assemble_extract, compute_budget

    cfg = load_config()
    data = _build_bug_095_single_para_data(cfg)
    assert len(data["docs"][0]["units"]) == 10
    assert all(u["para"] == 1 for u in data["docs"][0]["units"])

    # 1. Chọn nhảy cóc + xen kẽ đoạn liền kề: [3, 5, 6, 7, 9, 10] -> ghép thành 1 dòng không có '\n'
    chosen = [3, 5, 6, 7, 9, 10]
    ext_text, _ = assemble_extract(data, {1: chosen})
    assert "\n" not in ext_text, "assemble_extract không được tự thêm xuống dòng trong cùng đoạn"

    res = CheckResult()
    check_extract(data, ext_text, cfg, res)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res.issues), (
        f"Bản trích chọn nguyên văn bị báo lỗi giả: {[i.code + ':' + i.message for i in res.issues]}"
    )
    assert [u["id"] for u in res.matched_units] == chosen
    assert len(res.extract_sentences) == len(chosen)
    assert all(s["status"] == "ok" for s in res.extract_sentences)

    # 2. Đơn vị trùng lặp y hệt trong nguồn (u[1] == u[6]): chọn [3, 6] vẫn khớp đúng vị trí sau [6]
    dup_units = [
        {"id": 1, "para": 1, "text": "kết quả thực tế cho thấy tiến bộ rõ rệt", "words": 9},
        {"id": 2, "para": 1, "text": "một đoạn giải thích phụ không cần giữ lại", "words": 9},
        {"id": 3, "para": 1, "text": "nội dung trọng tâm về chuyển đổi số quốc gia", "words": 10},
        {"id": 4, "para": 1, "text": "chi tiết minh họa bổ sung cho bài viết", "words": 9},
        {"id": 5, "para": 1, "text": "kết quả thực tế cho thấy tiến bộ rõ rệt", "words": 9},
    ]
    dup_total = sum(u["words"] for u in dup_units)
    dup_data = {
        "docs": [{"n": 1, "row": 1, "words": dup_total, "units": dup_units}],
        "budget": compute_budget(dup_total, cfg),
    }
    dup_ext, _ = assemble_extract(dup_data, {1: [3, 5]})
    assert "\n" not in dup_ext
    res_dup = CheckResult()
    check_extract(dup_data, dup_ext, cfg, res_dup)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res_dup.issues)
    assert [u["id"] for u in res_dup.matched_units] == [3, 5]

    # 3. Đơn vị gộp có dấu kết câu hợp lệ (BUG-062) nối tiếp câu chữ thường cùng dòng
    merged_units = [
        {
            "id": 1,
            "para": 1,
            "text": "Khi uống nước ép rau thấy sệt dần lại, béo béo. Protein thực vật hòa tan trong hỗn hợp.",
            "words": 19,
        },
        {"id": 2, "para": 1, "text": "đoạn giữa bị lược bỏ hoàn toàn", "words": 7},
        {"id": 3, "para": 1, "text": "vậy nên người dùng cần pha loãng trước khi uống", "words": 10},
    ]
    m_total = sum(u["words"] for u in merged_units)
    m_data = {
        "docs": [{"n": 1, "row": 1, "words": m_total, "units": merged_units}],
        "budget": compute_budget(m_total, cfg),
    }
    m_ext = "Khi uống nước ép rau thấy sệt dần lại, béo béo. vậy nên người dùng cần pha loãng trước khi uống"
    res_m = CheckResult()
    check_extract(m_data, m_ext, cfg, res_m)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res_m.issues)
    assert [u["id"] for u in res_m.matched_units] == [1, 3]


def test_bug_095_check_extract_glued_units_lead_cut_tail_cut_out_of_order_and_strict_not_verbatim():
    """BUG-095 (2): Bảo vệ chặt chẽ nguyên tắc nguyên văn trên dòng dính câu:
    1) Cắt thành phần phụ đầu câu (`lead_cut`) hợp lệ trên 1 câu trong dòng dính -> 0 lỗi, đúng `status='lead_cut'`.
    2) Cắt đuôi ở ranh giới từ trên câu cuối -> `WARNING mid_cut`; cắt cụt giữa từ -> `ERROR not_verbatim`.
    3) Đảo thứ tự câu trên dòng dính -> `ERROR out_of_order` (không báo nhầm `not_verbatim`).
    4) Sửa chữ trong 1 câu, xóa chữ giữa câu, hoặc chèn 1 từ ngoại lai trùng đuôi câu trước ->
       BẮT BUỘC báo `ERROR not_verbatim` và chỉ đúng đoạn lỗi.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.units import assemble_extract

    cfg = load_config()
    data = _build_bug_095_single_para_data(cfg)
    u_map = {u["id"]: u["text"] for u in data["docs"][0]["units"]}
    chosen = [3, 5, 6, 7, 9, 10]
    base_ext, _ = assemble_extract(data, {1: chosen})

    # 1. Cắt thành phần phụ đầu câu ('tóm lại là ') ở câu [5] ngay trên cùng 1 dòng
    lead_ext = base_ext.replace("tóm lại là đất nước Việt Nam", "đất nước Việt Nam", 1)
    res_lead = CheckResult()
    check_extract(data, lead_ext, cfg, res_lead)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res_lead.issues)
    assert [s["status"] for s in res_lead.extract_sentences] == ["ok", "lead_cut", "ok", "ok", "ok", "ok"]
    assert [u["id"] for u in res_lead.matched_units] == chosen

    # 2a. Lược bỏ phần cuối không phải ý chính đúng ranh giới từ trên câu cuối [10] -> hợp lệ (status='partial', 0 lỗi/cảnh báo theo BUG-096)
    tail_word_ext = base_ext[: base_ext.rfind(" với thế mạnh")].rstrip()
    res_tw = CheckResult()
    check_extract(data, tail_word_ext, cfg, res_tw)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res_tw.issues)
    assert res_tw.extract_sentences[-1]["status"] == "partial"

    # 2b. Cắt cụt giữa từ trên câu cuối ('riêng bi') -> ERROR not_verbatim
    tail_midword_ext = base_ext[: base_ext.rfind("ệt .")]
    assert tail_midword_ext.endswith("riêng bi")
    res_tmw = CheckResult()
    check_extract(data, tail_midword_ext, cfg, res_tmw)
    assert any(i.code == "not_verbatim" for i in res_tmw.errors)

    # 3. Đảo thứ tự câu [5] lên trước câu [3] trên cùng 1 dòng -> ERROR out_of_order
    swap_ext = " ".join([u_map[5], u_map[3], u_map[6], u_map[7], u_map[9], u_map[10]])
    res_swap = CheckResult()
    check_extract(data, swap_ext, cfg, res_swap)
    assert any(i.code == "out_of_order" and "những Nhà Văn hóa" in i.message for i in res_swap.errors)
    assert not any(i.code == "not_verbatim" for i in res_swap.errors)

    # 4a. Sửa 1 chữ trong câu [7] -> ERROR not_verbatim chỉ đích danh câu [7] và vẫn khớp các câu đúng xung quanh
    typo_ext = base_ext.replace("chấn chỉnh bộ máy nhà nước", "cải tổ bộ máy nhà nước", 1)
    res_typo = CheckResult()
    check_extract(data, typo_ext, cfg, res_typo)
    assert any(i.code == "not_verbatim" and "sau mười năm cải tổ" in i.message for i in res_typo.errors)
    assert [u["id"] for u in res_typo.matched_units] == [3, 5, 6, 9, 10]

    # 4b. Chèn 1 từ lạ ('nước') trùng đúng từ cuối của câu [3] vào trước câu [5] -> KHÔNG được lọt qua
    halluc_ext = " ".join([u_map[3], "nước", u_map[5], u_map[6], u_map[7], u_map[9], u_map[10]])
    res_hal = CheckResult()
    check_extract(data, halluc_ext, cfg, res_hal)
    assert any(i.code == "not_verbatim" for i in res_hal.errors)

    # 4c. Chèn cụm 2 từ ngoại lai ('đất nước') giữa 2 câu -> vẫn bị chặn ERROR not_verbatim (ngưỡng >= 3 từ)
    halluc2_ext = " ".join([u_map[3], "đất nước", u_map[5], u_map[6], u_map[7], u_map[9], u_map[10]])
    res_h2 = CheckResult()
    check_extract(data, halluc2_ext, cfg, res_h2)
    assert any(i.code == "not_verbatim" for i in res_h2.errors)


def test_bug_096_partial_sentence_extract_schema_prompts_units_pipeline_and_agent_batch(tmp_path):
    """BUG-096 (1):
    - `EXTRACT_SCHEMA` & `LABEL_EXTRACT_SCHEMA` hỗ trợ trường tùy chọn `excerpts` (giữ `required: ['doc', 'ids']`).
    - `prompts/extract.md` & `prompts/label_extract.md` hướng dẫn rõ nguyên tắc chỉ chọn phần ý chính trong câu
      (và giữ trọn câu khi hợp lý), đồng thời giữ nguyên doc-first LCP < 250 (`BUG-059`), đề mục đánh số
      (`BUG-069`/`BUG-073`) và `user_note` (`BUG-074`).
    - `normalize_excerpts`, `assemble_extract`, `annotated_source_text`, `trim_extract_selections`,
      `step_label_and_extract`, `step_extract`, và `scripts/agent_batch.py` hoạt động nhất quán, an toàn nguyên văn
      (tự lùi về trọn câu nếu AI gõ lệch ký tự trong `spans`).
    """
    import importlib.util
    from docx import Document

    from tomtat.checks import run_checks
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_extract, step_label_and_extract
    from tomtat.prompts import EXTRACT_SCHEMA, LABEL_EXTRACT_SCHEMA, PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import (
        annotated_source_text,
        assemble_extract,
        compute_budget,
        normalize_excerpts,
        trim_extract_selections,
    )

    # 1. Schema giữ tương thích ngược và bổ sung optional `excerpts`
    for schema in (EXTRACT_SCHEMA, LABEL_EXTRACT_SCHEMA):
        sel_item = schema["properties"]["selections"]["items"]
        assert sel_item["required"] == ["doc", "ids"]
        assert "excerpts" in sel_item["properties"]
        exc_item = sel_item["properties"]["excerpts"]["items"]
        assert exc_item["required"] == ["id", "spans"]

    # 2. Hợp đồng prompt extract.md & label_extract.md (doc-first + đề mục + nguyên tắc chọn phần ý chính)
    for rel in ("prompts/extract.md", "prompts/label_extract.md"):
        ptxt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert "Không nhất thiết phải chọn cả câu" in ptxt
        assert "excerpts" in ptxt
        assert "Giữ trọn đề mục đánh số" in ptxt
        assert "bắt đầu bản trích chọn từ `3.`" in ptxt
        assert ptxt.index("{{ units_listing }}") < ptxt.index("# NHIỆM VỤ")
        assert "user_note" in ptxt

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Hôm qua tại Hà Nội, Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025, như nhiều chuyên gia từng bàn luận rất lâu trước đó.",
            "words": 29,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Một số ý kiến bên lề cho rằng thời tiết mùa này khá đẹp để tổ chức sự kiện ngoài trời.",
            "words": 20,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Mục tiêu trọng tâm là đẩy mạnh đầu tư công, bên cạnh nhiều ví dụ minh họa rườm rà khác, và chuyển đổi số quốc gia.",
            "words": 26,
        },
        {
            "id": 4,
            "para": 2,
            "text": "Ngân hàng Nhà nước giữ ổn định tỷ giá và kiểm soát lạm phát dưới 4,5%.",
            "words": 16,
        },
        {
            "id": 5,
            "para": 2,
            "text": "Các địa phương cũng tổ chức nhiều hoạt động giao lưu văn nghệ chào mừng nhân dịp cuối năm.",
            "words": 19,
        },
        {
            "id": 6,
            "para": 2,
            "text": "Doanh nghiệp tư nhân được hỗ trợ tiếp cận tín dụng xanh với lãi suất ưu đãi.",
            "words": 17,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "file": "S99096.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }

    # 3. normalize_excerpts + assemble_extract + annotated_source_text
    raw_sel = [
        {
            "doc": 1,
            "ids": [1, 3, 4],
            "excerpts": [
                {"id": 1, "spans": ["Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025"]},
                {"id": 3, "spans": ["Mục tiêu trọng tâm là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."]},
            ],
        }
    ]
    exc_map, warns = normalize_excerpts(data, raw_sel)
    assert warns == []
    assert exc_map == {
        1: {
            1: ["Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025"],
            3: ["Mục tiêu trọng tâm là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."],
        }
    }
    ext_txt, per_doc_w = assemble_extract(data, raw_sel)
    assert ext_txt == (
        "Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025 "
        "Mục tiêu trọng tâm là đẩy mạnh đầu tư công và chuyển đổi số quốc gia.\n"
        "Ngân hàng Nhà nước giữ ổn định tỷ giá và kiểm soát lạm phát dưới 4,5%."
    )
    assert per_doc_w[1] == len(ext_txt.split())
    # annotated_source_text chỉ bọc đúng các span đã chọn trong 【...】
    merged = annotated_source_text(data, {1: [1, 3, 4]}, extract_text=ext_txt, excerpts=exc_map)
    assert "Hôm qua tại Hà Nội, 【Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025】, như nhiều chuyên gia" in merged
    assert "【Mục tiêu trọng tâm là đẩy mạnh đầu tư công】, bên cạnh nhiều ví dụ minh họa rườm rà khác, 【và chuyển đổi số quốc gia.】" in merged
    assert "【Ngân hàng Nhà nước giữ ổn định tỷ giá và kiểm soát lạm phát dưới 4,5%.】" in merged

    # 4. Nếu AI gõ sai chính tả hoặc cắt cụt giữa từ trong `excerpts` -> tự lùi an toàn về chọn trọn câu
    bad_sel = [
        {
            "doc": 1,
            "ids": [1, 4],
            "excerpts": [
                {"id": 1, "spans": ["Chính phủ công bố kế hoạch tăng trưởng 99%"]},
                {"id": 4, "spans": ["Ngân hàng Nhà nước giữ ổn đ"]},
            ],
        }
    ]
    bad_exc, bad_warns = normalize_excerpts(data, bad_sel)
    assert bad_exc == {}
    assert len(bad_warns) == 2
    fallback_txt, _ = assemble_extract(data, bad_sel)
    assert units[0]["text"] in fallback_txt and units[3]["text"] in fallback_txt

    # 5. trim_extract_selections tính đúng số từ của excerpts (không cắt nhầm khi excerpts đã nằm gọn <= max_words)
    trimmed_sel, changed = trim_extract_selections(data, {1: [1, 3, 4]}, max_words=55, excerpts=exc_map)
    assert changed is False and trimmed_sel == {1: [1, 3, 4]}

    # 6. End-to-end step_label_and_extract & step_extract + run_checks sạch 0 lỗi 0 cảnh báo
    inp_dir = tmp_path / "input"
    wrk_dir = tmp_path / "work"
    inp_dir.mkdir()
    wrk_dir.mkdir()
    docx_path = inp_dir / "S99096.docx"
    doc = Document()
    tbl = doc.add_table(rows=4, cols=1)
    tbl.rows[0].cells[0].text = ""
    tbl.rows[1].cells[0].text = " ".join(u["text"] for u in units[:3]) + "\n" + " ".join(u["text"] for u in units[3:])
    tbl.rows[2].cells[0].text = ext_txt
    tbl.rows[3].cells[0].text = ""
    doc.save(docx_path)

    cfg["paths"] = {
        "input": str(inp_dir),
        "output": str(tmp_path / "output"),
        "work": str(wrk_dir),
        "prompts": str(PROJECT_ROOT / "prompts"),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    ws = FileWorkspace(wrk_dir, docx_path)
    st = ws.default_state()
    data["ai_extract"] = ext_txt
    ws.save_units(data)
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")

    class _PartialExtractClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "label_extract":
                return LLMResult(
                    data={
                        "label": "báo chí - công luận",
                        "per_doc": [{"doc": 1, "label": "báo chí - công luận", "reason": "tin thời sự"}],
                        "confidence": "cao",
                        "reason": "tin kinh tế",
                        "selections": raw_sel,
                        "note": "Chọn phần ý chính câu 1, 3 và trọn câu 4.",
                    },
                    text="{}",
                    usage={},
                    duration_s=0.1,
                    model="mock-partial",
                )
            return LLMResult(
                data={"selections": raw_sel, "note": "Chọn phần ý chính câu 1, 3 và trọn câu 4."},
                text="{}",
                usage={},
                duration_s=0.1,
                model="mock-partial",
            )

    # BUG-133: step_label_and_extract / step_extract tự bảo toàn dấu kết câu "." khi trích 1 phần bỏ vế phụ cuối câu
    expected_pipeline_ext = (
        "Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025. "
        "Mục tiêu trọng tâm là đẩy mạnh đầu tư công và chuyển đổi số quốc gia.\n"
        "Ngân hàng Nhà nước giữ ổn định tỷ giá và kiểm soát lạm phát dưới 4,5%."
    )
    step_label_and_extract(ws, data, _PartialExtractClient(), renderer, cfg, st)
    assert st["extract"]["text"] == expected_pipeline_ext
    assert st["extract"]["excerpts"]["1"]["1"] == ["Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025", "."]
    chk_le = run_checks(data, "báo chí - công luận", st["extract"]["text"], "", cfg)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in chk_le.issues)
    assert [u["id"] for u in chk_le.matched_units] == [1, 3, 4]

    st2 = ws.default_state()
    step_extract(ws, data, _PartialExtractClient(), renderer, cfg, st2)
    assert st2["extract"]["text"] == expected_pipeline_ext
    assert st2["extract"]["excerpts"]["1"]["3"] == ["Mục tiêu trọng tâm là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."]

    # 7. scripts/agent_batch.py hỗ trợ trường `excerpts` và qua --strict không cảnh báo mid_cut
    spec_mod = importlib.util.spec_from_file_location("agent_batch_mod", PROJECT_ROOT / "scripts" / "agent_batch.py")
    assert spec_mod and spec_mod.loader
    ab_mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(ab_mod)
    apply_res = ab_mod.apply_results(
        cfg,
        {
            "S99096": {
                "style": "báo chí - công luận",
                "confidence": "cao",
                "label_reason": "Tin tức kinh tế thời sự.",
                "selections": {"1": [1, 3, 4]},
                "excerpts": {
                    "1": {
                        "1": ["Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025"],
                        "3": ["Mục tiêu trọng tâm là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."],
                    }
                },
                "abstract": "Chính phủ đặt kế hoạch tăng trưởng kinh tế 8% năm 2025, đẩy mạnh đầu tư công, chuyển đổi số và kiểm soát lạm phát dưới 4,5%.",
            }
        },
        strict=True,
    )
    assert apply_res["saved"] == 1 and apply_res["failed"] == 0, f"agent_batch apply failed: {apply_res}"


def test_bug_096_check_extract_partial_clauses_and_ui_copy_contract():
    """BUG-096 (2):
    - `check_extract` chấp nhận (0 lỗi, 0 `mid_cut`) mọi kiểu trích lọc phần ý chính nguyên văn đúng ranh giới từ:
      phần đầu, phần giữa, phần cuối, 2 vế cách nhau trong cùng 1 câu (kể cả khi trùng từ nối 'và'), và nối nhiều
      vế trên cùng 1 dòng (không cần dấu chấm/xuống dòng, kể cả bỏ dấu phẩy sau vế đầu).
    - Vẫn chặn tuyệt đối: đổi chữ/sai chính tả, cắt cụt giữa từ, chèn từ lạ 1–2 từ, và đảo thứ tự vế (`out_of_order`).
    - Giao diện `index.html` và `editor.js` cập nhật thông điệp hỗ trợ `status='partial'`.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.units import compute_budget

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Hôm qua tại Hà Nội, Chính phủ công bố kế hoạch tăng trưởng 8%, vượt xa nhiều dự báo trước đó.",
            "words": 20,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Chương trình nhấn mạnh phát triển hạ tầng và mở rộng đường cao tốc vùng núi và chuyển đổi số quốc gia.",
            "words": 22,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Ngân hàng Nhà nước cam kết ổn định tỷ giá trong cả năm 2025.",
            "words": 14,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    # 1. Lấy phần giữa câu [1] (bỏ cả đầu 'Hôm qua tại Hà Nội,' và cuối ', vượt xa...'),
    #    cộng 2 vế không liền nhau trong câu [2] có trùng từ nối 'và' ('phát triển hạ tầng' + 'và chuyển đổi số quốc gia.'),
    #    cộng trọn câu [3] — tất cả trên 1 dòng không xuống dòng
    glued_partial = (
        "Chính phủ công bố kế hoạch tăng trưởng 8% "
        "Chương trình nhấn mạnh phát triển hạ tầng và chuyển đổi số quốc gia. "
        "Ngân hàng Nhà nước cam kết ổn định tỷ giá trong cả năm 2025."
    )
    res_ok = CheckResult()
    check_extract(data, glued_partial, cfg, res_ok)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in res_ok.issues), (
        f"Trích lọc phần ý chính hợp lệ bị báo lỗi: {[(i.code, i.message) for i in res_ok.issues]}"
    )
    assert [u["id"] for u in res_ok.matched_units] == [1, 2, 3]
    assert any(s["status"] == "partial" for s in res_ok.extract_sentences)

    # 2. Đảo thứ tự 2 vế chính trên cùng dòng -> ERROR out_of_order (không báo nhầm not_verbatim)
    swapped_partial = (
        "Chương trình nhấn mạnh phát triển hạ tầng "
        "Chính phủ công bố kế hoạch tăng trưởng 8%"
    )
    res_ooo = CheckResult()
    check_extract(data, swapped_partial, cfg, res_ooo)
    assert any(i.code == "out_of_order" for i in res_ooo.errors)
    assert not any(i.code == "not_verbatim" for i in res_ooo.errors)

    # 3. Sửa 1 chữ trong vế chính -> ERROR not_verbatim
    edited_partial = (
        "Chính phủ công bố kế hoạch tăng trưởng 9% "
        "Chương trình nhấn mạnh phát triển hạ tầng"
    )
    res_edit = CheckResult()
    check_extract(data, edited_partial, cfg, res_edit)
    assert any(i.code == "not_verbatim" for i in res_edit.errors)

    # 4. Cắt cụt giữa từ -> ERROR not_verbatim
    midword_partial = "Chính phủ công bố kế hoạch tăng trư"
    res_mw = CheckResult()
    check_extract(data, midword_partial, cfg, res_mw)
    assert any(i.code == "not_verbatim" for i in res_mw.errors)

    # 5. Hợp đồng giao diện Web UI: bỏ thông điệp cũ chỉ cho cắt đầu câu, hỗ trợ status='partial'
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    editor_js = read_frontend_source("editor")
    assert "xóa bớt thành phần phụ ở đầu câu" not in html
    assert "phần không phải ý chính" in html
    assert 's.status === "partial"' in editor_js


def test_bug_103_check_extract_bullet_prefixed_unit_excerpt_glued_before_emoji_unit():
    """BUG-103 (S92287): Khi một đơn vị gốc mở đầu bằng ký hiệu trang trí/bullet liền chữ (vd `▪️Trong...`,
    `▪️Đây...`), AI trích lọc nguyên văn nội dung bỏ ký hiệu `▪️` và `assemble_extract` ghép liền cùng đoạn
    trước đơn vị tiếp theo bắt đầu bằng emoji (`2️⃣.`, `3️⃣.`), `check_extract` PHẢI nhận diện hợp lệ (`partial`,
    0 lỗi `not_verbatim`) mà vẫn chặn nghiêm mọi hành vi sửa chữ trong trích đoạn."""
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.units import compute_budget

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "1️⃣.Có lẽ sau khi thẩm phán qua đời.",
            "words": 8,
        },
        {
            "id": 2,
            "para": 1,
            "text": "▪️Trong bối cảnh tranh cãi gay gắt, các bên bất chấp quy định do chính họ đặt ra, còn nghị sĩ đối lập tiếp tục phản đối mạnh mẽ.",
            "words": 28,
        },
        {
            "id": 3,
            "para": 1,
            "text": "2️⃣.Hiến pháp không quy định số lượng thẩm phán cho tòa án tối cao, quốc hội thực thi quyền này.",
            "words": 19,
        },
        {
            "id": 4,
            "para": 1,
            "text": "▪️Đây có lẽ là mục tiêu đảng đối lập lưu tâm khi bước vào nhiệm kỳ mới, nơi nhiều chính sách cần được xem xét lại toàn diện.",
            "words": 28,
        },
        {
            "id": 5,
            "para": 1,
            "text": "3️⃣. Liệu tòa án có giữ được tính công minh lâu dài hay không.",
            "words": 13,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    # Ghép nguyên văn trên cùng 1 dòng giống hệt S92287: bỏ bullet `▪️` + bỏ vế đuôi, dính liền trước `2️⃣.` và `3️⃣.`
    extract_ok = (
        "1️⃣.Có lẽ sau khi thẩm phán qua đời. "
        "Trong bối cảnh tranh cãi gay gắt, các bên bất chấp quy định do chính họ đặt ra "
        "2️⃣.Hiến pháp không quy định số lượng thẩm phán cho tòa án tối cao, quốc hội thực thi quyền này. "
        "Đây có lẽ là mục tiêu đảng đối lập lưu tâm khi bước vào nhiệm kỳ mới "
        "3️⃣. Liệu tòa án có giữ được tính công minh lâu dài hay không."
    )
    res_ok = CheckResult()
    check_extract(data, extract_ok, cfg, res_ok)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res_ok.issues), (
        f"Trích đoạn bỏ bullet ▪️ hợp lệ vẫn bị báo lỗi: {[(i.code, i.message) for i in res_ok.issues]}"
    )
    assert [u["id"] for u in res_ok.matched_units] == [1, 2, 3, 4, 5]

    # Sửa 1 từ bên trong trích đoạn bỏ bullet -> vẫn BẮT BUỘC chặn bằng ERROR not_verbatim
    extract_bad = extract_ok.replace("bất chấp quy định", "vượt qua quy định")
    res_bad = CheckResult()
    check_extract(data, extract_bad, cfg, res_bad)
    assert any(i.code == "not_verbatim" for i in res_bad.errors)


def test_bug_107_sensitive_controversial_three_groups_and_vietnam_direct_scope_contract():
    """BUG-107: Mọi tầng hướng dẫn/prompt/schema/skill biên soạn, chấm điểm và đúc kết quy tắc
    PHẢI phân biệt chặt 3 nhóm thông tin/quan điểm nhạy cảm, gây tranh cãi:
    (1) Nhận định/cáo buộc chưa kiểm chứng, nghi tin giả VÀ quan điểm độc hại, gây tranh cãi,
        nhạy cảm hướng về các đối tượng khác KHÔNG phải Việt Nam -> chỉ trình bày trung lập, thận trọng;
    (2) Quan điểm đấu tranh phù hợp chủ trương của Đảng -> giữ nguyên, không chuyển thành trung lập;
    (3) CHỈ quan điểm độc hại, xuyên tạc của các thế lực thù địch, phản động nhắm TRỰC TIẾP vào
        Đảng Cộng sản Việt Nam và Nhà nước Việt Nam mới trình bày phê phán và dẫn ở ngôi thứ ba.
    Đồng thời bảo toàn 100% bất biến doc-first LCP < 250 (BUG-059) và các quy tắc BUG-087."""
    from tomtat.prompts import ABSTRACT_SCHEMA, JUDGE_SCHEMA, PromptRenderer

    # 1. Toàn bộ tài liệu hướng dẫn lõi, style guides, judge, distill_rules, skill & AGENTS.md
    all_rule_files = [
        "prompts/system.md",
        "prompts/abstract.md",
        "prompts/judge.md",
        "prompts/distill_rules.md",
        "prompts/styles/chinh-luan.md",
        "prompts/styles/bao-chi.md",
        "prompts/styles/sinh-hoat.md",
        ".agents/skills/tomtat-batch/SKILL.md",
        "AGENTS.md",
    ]
    for rel in all_rule_files:
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        low = txt.lower()
        for phrase in (
            "không phải việt nam",
            "trung lập, thận trọng",
            "đảng cộng sản việt nam",
            "nhà nước việt nam",
            "chủ trương của đảng",
            "tin giả",
        ):
            assert phrase in low, f"{rel} thiếu quy tắc phạm vi BUG-107 ('{phrase}')"

    # 2. Nhấn mạnh rõ việc KHÔNG chuyển thành trung lập (và sửa lại nếu AI trung lập hóa) ở các file lõi
    for rel in ("prompts/system.md", "prompts/abstract.md", "prompts/styles/chinh-luan.md", ".agents/skills/tomtat-batch/SKILL.md"):
        low = (PROJECT_ROOT / rel).read_text(encoding="utf-8").lower()
        assert "không chuyển thành trung lập" in low, f"{rel} phải nêu rõ không chuyển thành trung lập với quan điểm đấu tranh"
        assert "trung lập hóa" in low, f"{rel} phải nhắc sửa lại nếu AI làm trung lập hóa quan điểm đấu tranh"
        assert "thế lực thù địch" in low, f"{rel} phải nhắc rõ các thế lực thù địch, phản động"

    # 3. JSON Schema (ABSTRACT_SCHEMA & JUDGE_SCHEMA) phải phản ánh đủ 3 nhóm và phạm vi Việt Nam vs ngoài Việt Nam
    ab_note_low = ABSTRACT_SCHEMA["properties"]["note"]["description"].lower()
    jg_issues_low = JUDGE_SCHEMA["properties"]["issues"]["description"].lower()
    for desc_name, desc_low in (("ABSTRACT_SCHEMA.note", ab_note_low), ("JUDGE_SCHEMA.issues", jg_issues_low)):
        for phrase in ("không phải việt nam", "đảng cộng sản việt nam", "nhà nước việt nam", "chủ trương của đảng"):
            assert phrase in desc_low, f"{desc_name} thiếu quy tắc phạm vi BUG-107 ('{phrase}')"
    assert "trung lập, thận trọng" in jg_issues_low

    # 4. Kiểm tra cả 2 nhánh render của prompts/abstract.md (thường & compress_only) và prompts/judge.md
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    docs_mock = [{"n": 1, "words": 200}]
    targets = {"direction": "shorter", "short_max": 120, "short_low": 80, "short_high": 100}
    cinfo = {
        "prev_words": 150,
        "prev_pct": "85.0",
        "excess_words": 30,
        "goal_low": 80,
        "goal_high": 100,
        "cut_pct": 35,
        "line_count": 4,
        "avg_words_per_line": 37,
    }
    style_guide_cl = renderer.style_guide("chính luận")

    def _lcp_len(a: str, b: str) -> int:
        n = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            n += 1
        return n

    doc_a = "Hồ sơ độc lập A về tranh luận bầu cử và chính sách thuế tại châu Âu năm 2026."
    doc_b = "Hồ sơ độc lập B về triển khai chuyển đổi số ngành nông nghiệp vùng Tây Nguyên."

    ab_norm_a = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_a,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract="",
        compress_only=False,
        compress_info=None,
        learned_style_memory="",
        query="",
        source_text=doc_a,
        merged_source=f"【{doc_a}】",
    )
    ab_norm_b = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_b,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract="",
        compress_only=False,
        compress_info=None,
        learned_style_memory="",
        query="",
        source_text=doc_b,
        merged_source=f"【{doc_b}】",
    )
    assert _lcp_len(ab_norm_a, ab_norm_b) < 250, "abstract.md (nhánh thường) phá vỡ doc-first LCP < 250"
    for phrase in ("không phải Việt Nam", "trung lập, thận trọng", "Đảng Cộng sản Việt Nam", "Nhà nước Việt Nam"):
        assert phrase in ab_norm_a, f"abstract.md (nhánh thường) thiếu '{phrase}'"

    ab_comp_a = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_a,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract=doc_a,
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        source_text="",
        merged_source="",
    )
    ab_comp_b = renderer.render(
        "abstract.md",
        style="chính luận",
        docs=docs_mock,
        extract=doc_b,
        extract_words=170,
        targets=targets,
        ratio_limit=0.70,
        style_guide=style_guide_cl,
        retry_errors=[],
        previous_abstract=doc_b,
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        source_text="",
        merged_source="",
    )
    assert _lcp_len(ab_comp_a, ab_comp_b) < 250, "abstract.md (nhánh compress_only) phá vỡ doc-first LCP < 250"
    for phrase in ("không phải Việt Nam", "trung lập, thận trọng", "Đảng Cộng sản Việt Nam", "Nhà nước Việt Nam"):
        assert phrase in ab_comp_a, f"abstract.md (nhánh compress_only) thiếu '{phrase}'"

    jg_a = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=style_guide_cl,
        docs=docs_mock,
        query="",
        extract=doc_a,
        abstract=f"Tóm tắt A: {doc_a}",
        abstract_words=20,
        source_text=doc_a,
        merged_source=f"【{doc_a}】",
    )
    jg_b = renderer.render(
        "judge.md",
        style="chính luận",
        style_guide=style_guide_cl,
        docs=docs_mock,
        query="",
        extract=doc_b,
        abstract=f"Tóm tắt B: {doc_b}",
        abstract_words=20,
        source_text=doc_b,
        merged_source=f"【{doc_b}】",
    )
    assert _lcp_len(jg_a, jg_b) < 250, "judge.md phá vỡ doc-first LCP < 250"
    for phrase in ("KHÔNG phải Việt Nam", "trung lập, thận trọng", "Đảng Cộng sản Việt Nam", "Nhà nước Việt Nam"):
        assert phrase in jg_a, f"judge.md thiếu tiêu chí phạm vi '{phrase}'"


def test_bug_111_infer_excerpts_and_short_numbered_marker_boundary_check():
    """BUG-111 (1):
    - `check_extract` và `infer_excerpts_from_extract` nhận diện chính xác mẩu đánh số mục hợp lệ
      ở đúng ranh giới đầu/cuối đơn vị (vd. '4.' ở cuối unit [3] nối nhảy cóc sang trích đoạn 1 phần
      của unit [5], tương tự S88719) mà KHÔNG báo lỗi giả `not_verbatim`.
    - `infer_excerpts_from_extract` suy diễn đúng toàn bộ `excerpts` từ văn bản trích chọn thuần
      (kể cả trích đầu/giữa/cuối/nhiều vế trong 1 câu) và ghép ngược qua `assemble_extract` khớp 100%.
    - Vẫn chặn tuyệt đối chèn 1–2 từ thường ngoại lai ('nước', 'đất nước') thành `ERROR not_verbatim`
      (bảo toàn bất biến BUG-095 / BUG-096).
    """
    from tomtat.checks import CheckResult, check_extract, infer_excerpts_from_extract
    from tomtat.config import load_config
    from tomtat.units import assemble_extract, compute_budget

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Sau vài lần ngã sấp mặt nhưng tớ xin góp ý vài điều lập nghiệp như sau : 1.",
            "words": 19,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Dốt Toán thì đừng làm doanh nghiệp.",
            "words": 7,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Còn trẻ không nên sống gấp, sức yếu nên sống bầy đàn 4.",
            "words": 13,
        },
        {
            "id": 4,
            "para": 1,
            "text": "Làm kinh doanh truyền thống thì không có ăn đâu vì đối thủ rất nhiều.",
            "words": 15,
        },
        {
            "id": 5,
            "para": 1,
            "text": "Vì thế nên phải có sự khác biệt và sáng tạo để phù hợp điều kiện của mình trong việc duy trì thị phần.",
            "words": 24,
        },
        {
            "id": 6,
            "para": 1,
            "text": "Mục tiêu là đẩy mạnh đầu tư công, bỏ qua nhiều ví dụ rườm rà khác, và chuyển đổi số quốc gia.",
            "words": 22,
        },
        {
            "id": 7,
            "para": 1,
            "text": "Sống đơn giản để tránh họa nhân tai 12 .",
            "words": 9,
        },
        {
            "id": 8,
            "para": 1,
            "text": "Nếu thông thấu ba yếu tố này thì có thể mở doanh nghiệp được rồi.",
            "words": 15,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    raw_sel = {1: [1, 2, 3, 5, 6, 7, 8]}
    raw_exc = {
        1: {
            1: ["tớ xin góp ý vài điều lập nghiệp như sau : 1."],
            3: ["4."],
            5: ["phải có sự khác biệt và sáng tạo để phù hợp điều kiện của mình trong việc duy trì thị phần."],
            6: ["Mục tiêu là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."],
            7: ["12 ."],
        }
    }
    ext_text, words_map = assemble_extract(data, raw_sel, excerpts=raw_exc)

    res = CheckResult()
    check_extract(data, ext_text, cfg, res)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res.issues), (
        f"Bản trích chọn hợp lệ có mẩu đánh số cuối câu bị báo lỗi giả: {[(i.code, i.message) for i in res.issues]}"
    )
    assert [u["id"] for u in res.matched_units] == [1, 2, 3, 5, 6, 7, 8]
    assert res.matched_excerpts == {
        "1": {
            "1": ["tớ xin góp ý vài điều lập nghiệp như sau : 1."],
            "3": ["4."],
            "5": ["phải có sự khác biệt và sáng tạo để phù hợp điều kiện của mình trong việc duy trì thị phần."],
            "6": ["Mục tiêu là đẩy mạnh đầu tư công", "và chuyển đổi số quốc gia."],
            "7": ["12 ."],
        }
    }

    inferred_sel, inferred_exc = infer_excerpts_from_extract(data, ext_text)
    assert inferred_sel == raw_sel
    assert inferred_exc == raw_exc
    rebuilt_text, rebuilt_words = assemble_extract(data, inferred_sel, excerpts=inferred_exc)
    assert rebuilt_text == ext_text
    assert rebuilt_words == words_map

    # Bảo toàn bất biến BUG-095 / BUG-096: chèn 1 từ hoặc 2 từ thường ngoại lai vẫn bị chặn ERROR not_verbatim
    bad_1w = ext_text.replace("Dốt Toán thì đừng làm doanh nghiệp.", "Dốt Toán thì đừng làm doanh nghiệp. nước", 1)
    res_bad1 = CheckResult()
    check_extract(data, bad_1w, cfg, res_bad1)
    assert any(i.code == "not_verbatim" for i in res_bad1.errors)

    bad_2w = ext_text.replace("Dốt Toán thì đừng làm doanh nghiệp.", "Dốt Toán thì đừng làm doanh nghiệp. doanh nghiệp", 1)
    res_bad2 = CheckResult()
    check_extract(data, bad_2w, cfg, res_bad2)
    assert any(i.code == "not_verbatim" for i in res_bad2.errors)


def test_bug_112_punctuation_glued_excerpt_indexing_and_strict_word_boundary():
    """BUG-112:
    - `_UnitMatcherIndex.all_tok_index` và `_iter_transitions` dùng `_index_subtokens` (tách mọi chuỗi
      `isalnum()` liên tiếp, đồng bộ 100% với `_is_word_boundary_match`) để không bỏ sót đơn vị gốc
      khi từ bắt đầu/kết thúc trích đoạn nằm sát dấu câu không khoảng trắng (vd. `Ford…chỉ` ở `S89621`,
      `11.Càng`, `Thứ nhất:phải`, `CHND-Trung Hoa`, `(chỉ ...)`).
    - `_index_boundary_markers` nhận cả mẩu đánh số dính liền ở đầu/cuối đơn vị (`11.Càng`, `mồm.2.`).
    - Bảo toàn tuyệt đối chặn cắt cụt giữa từ, sửa chữ, đảo thứ tự (`out_of_order`) và chèn từ lạ `< 3` từ.
    """
    import shutil
    import subprocess

    from tomtat.checks import CheckResult, check_extract, infer_excerpts_from_extract
    from tomtat.config import load_config
    from tomtat.units import assemble_extract, compute_budget

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Vì thế, một thời gian dài sau thế chiến II, trừ khối Cộng sản, còn hầu hết các quốc gia Anh, Pháp, Đức, Italia, TBN, Australia, Nhật…, mấy đời Tổng Thống Mỹ từ Roosevelt, Truman, Eisenhower, Kennedy.",
            "words": 37,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Johnson, Nixon, Ford…chỉ công nhận Cộng hòa Trung Hoa của Tường Giới Thạch là nhà nước hợp pháp, đại diên cho Trung Quốc trong Thường trực HĐ Bảo an LHQ, có đại sứ ở hàng trăm quốc gia.",
            "words": 38,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Ghi chú thêm:mục tiêu trọng tâm là giữ vững ổn định vĩ mô (kể cả trong bối cảnh biến động toàn cầu).",
            "words": 21,
        },
        {
            "id": 4,
            "para": 1,
            "text": "11.Càng ít nhiễm các thói xấu tính xấu thì càng dễ giữ uy tín lâu dài.",
            "words": 16,
        },
        {
            "id": 5,
            "para": 1,
            "text": "Hai thực thể CHND-Trung Hoa đại lục và Đài Loan cùng tồn tại song song.",
            "words": 15,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    # 1. Exact S89621 case (unit [1] partial + unit [2] partial sau 'Ford…chỉ') + các ca dính ':', '(', '.', '-'
    sel = {1: [1, 2, 3, 4, 5]}
    exc = {
        1: {
            1: ["Vì thế, một thời gian dài sau thế chiến II, trừ khối Cộng sản, còn hầu hết các quốc gia"],
            2: [
                "chỉ công nhận Cộng hòa Trung Hoa của Tường Giới Thạch là nhà nước hợp pháp, đại diên cho Trung Quốc trong Thường trực HĐ Bảo an LHQ, có đại sứ ở hàng trăm quốc gia."
            ],
            3: ["mục tiêu trọng tâm là giữ vững ổn định vĩ mô", "kể cả trong bối cảnh biến động toàn cầu"],
            4: ["Càng ít nhiễm các thói xấu tính xấu thì càng dễ giữ uy tín lâu dài."],
            5: ["Trung Hoa đại lục và Đài Loan cùng tồn tại song song."],
        }
    }
    ext_text, words_map = assemble_extract(data, sel, excerpts=exc)

    res = CheckResult()
    check_extract(data, ext_text, cfg, res)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res.issues), (
        f"Trích đoạn hợp lệ sau dấu câu dính liền bị báo lỗi giả: {[(i.code, i.message) for i in res.issues]}"
    )
    assert [u["id"] for u in res.matched_units] == [1, 2, 3, 4, 5]
    assert res.matched_excerpts == {
        "1": {str(k): v for k, v in exc[1].items()}
    }

    inf_sel, inf_exc = infer_excerpts_from_extract(data, ext_text)
    assert inf_sel == sel
    assert inf_exc == exc
    rebuilt, rebuilt_w = assemble_extract(data, inf_sel, excerpts=inf_exc)
    assert rebuilt == ext_text
    assert rebuilt_w == words_map

    # 2. Mẩu đánh số dính liền đầu câu ('11.' tách khỏi '11.Càng...') nối sang trích đoạn unit [5]
    glued_marker_ext, _ = assemble_extract(
        data,
        {1: [4, 5]},
        excerpts={1: {4: ["11."], 5: ["Trung Hoa đại lục và Đài Loan cùng tồn tại song song."]}},
    )
    res_gm = CheckResult()
    check_extract(data, glued_marker_ext, cfg, res_gm)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res_gm.issues)
    assert [u["id"] for u in res_gm.matched_units] == [4, 5]

    # 3. Các hàng rào âm tính bắt buộc:
    # 3a. Cắt cụt giữa từ ('hỉ công nhận...') -> ERROR not_verbatim
    mid_cut_ext = ext_text.replace("chỉ công nhận Cộng hòa", "hỉ công nhận Cộng hòa", 1)
    res_mc = CheckResult()
    check_extract(data, mid_cut_ext, cfg, res_mc)
    assert any(i.code == "not_verbatim" for i in res_mc.errors)

    # 3b. Đảo thứ tự unit [2] lên trước unit [1] trên cùng dòng -> ERROR out_of_order (không báo nhầm not_verbatim)
    swapped_ext = f"{exc[1][2][0]} {exc[1][1][0]}"
    res_sw = CheckResult()
    check_extract(data, swapped_ext, cfg, res_sw)
    assert any(i.code == "out_of_order" for i in res_sw.errors)
    assert not any(i.code == "not_verbatim" for i in res_sw.errors)

    # 3c. Chèn từ lạ 1 từ ('nước') giữa 2 trích đoạn dính liền -> ERROR not_verbatim
    hal_ext = ext_text.replace("hầu hết các quốc gia chỉ công nhận", "hầu hết các quốc gia nước chỉ công nhận", 1)
    res_hal = CheckResult()
    check_extract(data, hal_ext, cfg, res_hal)
    assert any(i.code == "not_verbatim" for i in res_hal.errors)

    # 4. Frontend highlight `describeUnitDisplay` tô đúng sau 'Ford…chỉ'
    node_exe = shutil.which("node")
    if node_exe:
        modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
        script = f"""
import assert from "node:assert/strict";
const {{ store }} = await import("{modules_dir}/state.js");
const {{ describeUnitDisplay }} = await import("{modules_dir}/editor/excerpt.js");
const u2 = {{
  id: 29,
  text: "Johnson, Nixon, Ford…chỉ công nhận Cộng hòa Trung Hoa là nhà nước hợp pháp.",
  words: 15,
}};
store.SELECTIONS = {{ 1: new Set([29]) }};
store.EXCERPTS = {{ 1: {{ 29: ["chỉ công nhận Cộng hòa Trung Hoa là nhà nước hợp pháp."] }} }};
const d = describeUnitDisplay(1, u2, true);
assert.equal(d.isPartial, true);
assert.equal(d.keptWords, 12);
assert.ok(
  d.textHtml.includes('<span class="unit-excerpt-omitted">Johnson, Nixon, Ford…</span><mark class="unit-excerpt-kept">chỉ công nhận Cộng hòa Trung Hoa là nhà nước hợp pháp.</mark>'),
  `Unexpected textHtml: ${{d.textHtml}}`
);
"""
        proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node BUG-112 check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_114_short_partial_excerpts_same_unit_heading_and_verified_assembly_fastpath():
    """BUG-114:
    1) Lớp 2 (`_UnitMatcherIndex`): Không cần metadata `excerpts` vẫn nhận diện chính xác các trích đoạn
       ngắn 1–2 từ hợp lệ:
       - Tiêu đề ngắn 2 từ ("Đẹp da") + bỏ chú thích ảnh giữa câu + phần ý chính cuối cùng câu [28].
       - Tiêu đề ngắn 2 từ ở đầu đơn vị (kể cả sau bullet "▪️Giảm cân") nối sang đơn vị khác.
       - Đoạn 1–2 từ ở giữa hoặc cuối câu đi cùng đoạn >= 3 từ trong cùng 1 đơn vị.
    2) Lớp 1 (`_try_verify_known_excerpts`): Khi `run_checks` / `check_extract` nhận `(extract_selections,
       extract_excerpts)` và bản ghép từ `normalize_excerpts` + `assemble_extract` khớp nguyên văn 100%
       với `extract`, TUYỆT ĐỐI không bao giờ báo lỗi giả `not_verbatim`/`out_of_order` (kể cả nhiều
       trích đoạn 1 từ hợp lệ ở nhiều câu khác nhau).
    3) Bảo toàn chặt an toàn: sửa dù 1 chữ, đưa `excerpts` giả không nguyên văn, cắt cụt giữa từ,
       đảo thứ tự hoặc chèn từ lạ `< 3` từ PHẢI luôn bị chặn nghiêm bằng `ERROR not_verbatim`/`out_of_order`.
    """
    from tomtat.checks import CheckResult, check_extract, infer_excerpts_from_extract, run_checks
    from tomtat.config import load_config
    from tomtat.units import assemble_extract, compute_budget

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Đẹp da Hàm lượng chất chống oxy hóa trong đậu đỏ rang giúp da sáng, đẹp - Ảnh minh họa: Internet Nước đậu đỏ rang được biết đến là loại thức uống rất tốt cho làn da, giúp loại bỏ các tế bào chết, từ đó làm sạch da, mang đến một làn da trắng sáng nhờ các chất chống oxy hóa tuyệt vời.",
            "words": 63,
        },
        {
            "id": 2,
            "para": 1,
            "text": "▪️Giảm cân - Ảnh minh họa nguồn tổng hợp trên mạng xã hội.",
            "words": 12,
        },
        {
            "id": 3,
            "para": 1,
            "text": "Protein có nhiều trong hạt đậu đỏ rang giúp tăng cảm giác no lâu và hỗ trợ kiểm soát cân nặng hiệu quả.",
            "words": 24,
        },
        {
            "id": 4,
            "para": 1,
            "text": "Ngoài ra nước đậu đỏ rang còn hỗ trợ tiêu hóa rất tốt nhờ lượng chất xơ dồi dào, theo nhiều nghiên cứu, cho sức khỏe.",
            "words": 26,
        },
        {
            "id": 5,
            "para": 1,
            "text": "Các vitamin nhóm B giúp tăng cường trao đổi chất bền bỉ mỗi ngày.",
            "words": 14,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    # 1. Ca chính xác trong ảnh ("Đẹp da" + bỏ chú thích ảnh + "Nước đậu đỏ rang...") — KHÔNG truyền known excerpts
    u1_s1 = "Đẹp da"
    u1_s2 = (
        "Nước đậu đỏ rang được biết đến là loại thức uống rất tốt cho làn da, "
        "giúp loại bỏ các tế bào chết, từ đó làm sạch da, mang đến một làn da trắng sáng "
        "nhờ các chất chống oxy hóa tuyệt vời."
    )
    ext_exact, _ = assemble_extract(data, {1: [1]}, excerpts={1: {1: [u1_s1, u1_s2]}})
    res_plain = CheckResult()
    check_extract(data, ext_exact, cfg, res_plain)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res_plain.issues), (
        f"Ca 'Đẹp da' bị báo lỗi giả: {[(i.code, i.message) for i in res_plain.issues]}"
    )
    assert [u["id"] for u in res_plain.matched_units] == [1]
    assert res_plain.matched_excerpts == {"1": {"1": [u1_s1, u1_s2]}}
    inf_sel, inf_exc = infer_excerpts_from_extract(data, ext_exact)
    assert inf_sel == {1: [1]} and inf_exc == {1: {1: [u1_s1, u1_s2]}}

    # 2. Kết hợp nhiều ca ngắn 1–2 từ cùng dòng (KHÔNG truyền known excerpts):
    #    - [1]: 2 từ đầu ("Đẹp da") + phần cuối trong cùng câu [1]
    #    - [2]: 2 từ sau bullet ("Giảm cân") nối sang câu [3]
    #    - [3]: 1 từ đầu ("Protein") + phần sau trong cùng câu [3]
    #    - [4]: đoạn >= 3 từ + 3 từ cuối ("cho sức khỏe.") / 2 từ cuối ("sức khỏe.") trong cùng câu [4]
    combo_sel = {1: [1, 2, 3, 4]}
    combo_exc = {
        1: {
            1: [u1_s1, u1_s2],
            2: ["Giảm cân"],
            3: ["Protein", "giúp tăng cảm giác no lâu và hỗ trợ kiểm soát cân nặng hiệu quả."],
            4: ["nước đậu đỏ rang còn hỗ trợ tiêu hóa rất tốt", "sức khỏe."],
        }
    }
    ext_combo, _ = assemble_extract(data, combo_sel, excerpts=combo_exc)
    res_combo = CheckResult()
    check_extract(data, ext_combo, cfg, res_combo)
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in res_combo.issues), (
        f"Tổ hợp trích đoạn ngắn hợp lệ bị báo lỗi giả: {[(i.code, i.message) for i in res_combo.issues]}"
    )
    assert [u["id"] for u in res_combo.matched_units] == [1, 2, 3, 4]
    assert res_combo.matched_excerpts == {"1": {str(k): v for k, v in combo_exc[1].items()}}

    # 3. Lớp 1 (verified fast-path qua run_checks): kể cả tổ hợp 1 từ rời nhau trên nhiều câu vẫn đạt 0 lỗi nguyên văn
    tiny_sel = {1: [1, 3, 5]}
    tiny_exc = {1: {1: ["Đẹp"], 3: ["Protein"], 5: ["vitamin"]}}
    ext_tiny, _ = assemble_extract(data, tiny_sel, excerpts=tiny_exc)
    chk_ok = run_checks(
        data,
        "khoa học",
        ext_tiny,
        "",
        cfg,
        extract_selections=tiny_sel,
        extract_excerpts=tiny_exc,
    )
    assert not any(i.code in ("not_verbatim", "out_of_order") for i in chk_ok.issues)
    assert [u["id"] for u in chk_ok.matched_units] == [1, 3, 5]
    assert chk_ok.matched_excerpts == {"1": {"1": ["Đẹp"], "3": ["Protein"], "5": ["vitamin"]}}

    # 3b. Hàng rào bảo mật Lớp 1: sửa dù chỉ 1 chữ trong extract -> KHÔNG được lọt qua fast-path, BẮT BUỘC báo not_verbatim
    chk_tampered = run_checks(
        data,
        "khoa học",
        ext_tiny.replace("vitamin", "vitaminn"),
        "",
        cfg,
        extract_selections=tiny_sel,
        extract_excerpts=tiny_exc,
    )
    assert any(i.code == "not_verbatim" for i in chk_tampered.errors)

    # 3c. Hàng rào bảo mật Lớp 1: excerpts giả không có trong bản gốc -> normalize_excerpts bác bỏ, báo not_verbatim
    chk_fake = run_checks(
        data,
        "khoa học",
        "Đẹp Protein giả_mạo",
        "",
        cfg,
        extract_selections=tiny_sel,
        extract_excerpts={1: {1: ["Đẹp"], 3: ["Protein"], 5: ["giả_mạo"]}},
    )
    assert any(i.code == "not_verbatim" for i in chk_fake.errors)

    # 4. Hàng rào Lớp 2: sửa chữ / chèn từ lạ giữa câu vẫn bị chặn ERROR not_verbatim
    bad_typo = ext_exact.replace("Đẹp da Nước", "Đẹp daa Nước", 1)
    res_typo = CheckResult()
    check_extract(data, bad_typo, cfg, res_typo)
    assert any(i.code == "not_verbatim" for i in res_typo.errors)

    bad_insert = ext_combo.replace("tuyệt vời. Giảm cân", "tuyệt vời. lạ_hoắc Giảm cân", 1)
    res_ins = CheckResult()
    check_extract(data, bad_insert, cfg, res_ins)
    assert any(i.code == "not_verbatim" for i in res_ins.errors)


def test_bug_120_agent_batch_apply_syncs_label_review_flag_and_computed_majority(tmp_path, make_docx):
    """BUG-120: scripts/agent_batch.py apply_results phải đồng bộ LABEL_REVIEW_FLAG và computed_majority.

    - Khi chạy lại file từng có `confidence="trung_binh"` + cờ `LABEL_REVIEW_FLAG` (hoặc cờ mất Thinking cũ)
      sang `confidence="cao"` khớp đa số `per_doc`, phải gỡ sạch cờ khỏi `state.json` và bản nháp mới.
    - Ngược lại, khi gán `confidence="trung_binh"` hoặc `style != computed_majority` (tính theo tổng từ `per_doc`),
      phải tự động gắn `LABEL_REVIEW_FLAG`.
    """
    import importlib.util
    from tomtat.config import load_config
    from tomtat.pipeline import step_inspect
    from tomtat.pipeline.stale import LABEL_REVIEW_FLAG
    from tomtat.state import FileWorkspace, read_json

    inp_dir = tmp_path / "input"
    work_dir = tmp_path / "work"
    out_dir = tmp_path / "output"
    inp_dir.mkdir()
    work_dir.mkdir()
    out_dir.mkdir()

    # Tạo file đa văn bản M99120.docx (VB1 ngắn ~50 từ, VB2 dài ~85 từ)
    docx_path = make_docx(
        inp_dir / "M99120.docx",
        [
            "",
            (
                "Ngày 15 tháng 3 năm 2025 tại Hà Nội, Bộ Công Thương công bố báo cáo xuất khẩu quý đầu năm tăng 12,5% so với cùng kỳ. "
                "Nhiều doanh nghiệp dệt may ghi nhận đơn hàng mới phục hồi mạnh mẽ từ thị trường châu Âu. "
                "Các chuyên gia đánh giá triển vọng thương mại năm nay khá tích cực nhờ chính sách hỗ trợ kịp thời."
            ),
            (
                "Trong những năm tháng công tác ở vùng núi xa xôi, tôi thường nhớ mãi những buổi tối ngồi quây quần bên bếp lửa cùng bà con địa phương. "
                "Mọi người kể cho nhau nghe chuyện mùa màng, chuyện con cái đi học xa nhà với giọng nói mộc mạc chân thành. "
                "Những kỷ niệm đời thường giản dị ấy đã giúp tôi thêm gắn bó với mảnh đất này suốt nhiều năm qua. "
                "Mỗi khi có dịp quay lại thăm bản cũ, tôi đều cảm thấy ấm lòng như được trở về chính ngôi nhà thân quen của mình."
            ),
            "Gợi ý trích chọn AI.",
            "Gợi ý biên soạn AI.",
            "",
            "",
            "",
        ],
    )

    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"] = {
        "input": str(inp_dir),
        "output": str(out_dir),
        "work": str(work_dir),
        "prompts": str(PROJECT_ROOT / "prompts"),
        "report": str(out_dir / "baocao.xlsx"),
    }

    ws = FileWorkspace(work_dir, docx_path)
    st = ws.load_state()
    un = step_inspect(ws, cfg, st)
    st["label"] = {
        "value": "sinh hoạt hằng ngày",
        "model_label": "sinh hoạt hằng ngày",
        "computed_majority": "sinh hoạt hằng ngày",
        "confidence": "trung_binh",
        "reason": "Nhãn cũ chưa chắc chắn.",
        "model_used": "gemini-everyday-help",
        "manual_edited": False,
    }
    st["flags"] = [
        LABEL_REVIEW_FLAG,
        "Thiếu suy luận (Thinking) ở bước Biên soạn — Proxy trả về 0 ký tự suy luận.",
    ]
    ws.save_state(st)

    spec_mod = importlib.util.spec_from_file_location("agent_batch_mod_120", PROJECT_ROOT / "scripts" / "agent_batch.py")
    assert spec_mod and spec_mod.loader
    ab_mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(ab_mod)

    # 1. Áp dụng kết quả mới confidence="cao" khớp đa số từ (VB2 dài hơn -> sinh hoạt hằng ngày): phải gỡ sạch cờ cũ
    res_high = ab_mod.apply_results(
        cfg,
        {
            "M99120": {
                "style": "sinh hoạt hằng ngày",
                "confidence": "cao",
                "label_reason": "Văn bản 2 chiếm đa số số từ theo phong cách sinh hoạt hằng ngày.",
                "per_doc": [
                    {"doc": 1, "label": "báo chí - công luận", "reason": "Tin tức xuất khẩu có mốc ngày tháng."},
                    {"doc": 2, "label": "sinh hoạt hằng ngày", "reason": "Hồi tưởng kỷ niệm đời thường ở ngôi thứ nhất."},
                ],
                "selections": {"1": [1], "2": [1]},
                "abstract": (
                    "Ngày 15 tháng 3 năm 2025 tại Hà Nội, Bộ Công Thương công bố xuất khẩu quý đầu tăng 12,5%.\n\n"
                    "Người viết nhớ mãi những buổi tối quây quần bên bếp lửa cùng bà con vùng núi."
                ),
            }
        },
        strict=True,
    )
    assert res_high["saved"] == 1 and res_high["failed"] == 0, f"apply high failed: {res_high}"
    st1 = ws.load_state()
    assert st1["label"]["confidence"] == "cao"
    assert st1["label"]["computed_majority"] == "sinh hoạt hằng ngày"
    assert LABEL_REVIEW_FLAG not in (st1.get("flags") or [])
    assert not any(str(f).startswith("Thiếu suy luận (Thinking)") for f in (st1.get("flags") or []))
    snap1 = read_json(ws.drafts_dir / f"v{res_high['results'][0]['version']:03d}.json")
    assert snap1 and LABEL_REVIEW_FLAG not in (snap1.get("flags") or [])

    # 2. Khi confidence="trung_binh" -> phải gắn lại LABEL_REVIEW_FLAG
    res_med = ab_mod.apply_results(
        cfg,
        {
            "M99120": {
                "style": "sinh hoạt hằng ngày",
                "confidence": "trung_binh",
                "label_reason": "Giao thoa hai phong cách.",
                "keep_extract": True,
                "abstract": (
                    "Ngày 15 tháng 3 năm 2025 tại Hà Nội, Bộ Công Thương công bố xuất khẩu quý đầu tăng 12,5%.\n\n"
                    "Người viết nhớ mãi những buổi tối quây quần bên bếp lửa cùng bà con vùng núi."
                ),
            }
        },
        strict=True,
    )
    assert res_med["saved"] == 1 and res_med["failed"] == 0, f"apply med failed: {res_med}"
    assert LABEL_REVIEW_FLAG in (ws.load_state().get("flags") or [])

    # 3. Khi confidence="cao" nhưng style != computed_majority -> vẫn phải gắn LABEL_REVIEW_FLAG và lưu đúng computed_majority
    res_mismatch = ab_mod.apply_results(
        cfg,
        {
            "M99120": {
                "style": "báo chí - công luận",
                "confidence": "cao",
                "label_reason": "Thử lệch đa số từ.",
                "per_doc": [
                    {"doc": 1, "label": "báo chí - công luận", "reason": "Bản tin ngắn."},
                    {"doc": 2, "label": "sinh hoạt hằng ngày", "reason": "Hồi tưởng dài hơn."},
                ],
                "keep_extract": True,
                "abstract": (
                    "Ngày 15 tháng 3 năm 2025 tại Hà Nội, Bộ Công Thương công bố xuất khẩu quý đầu tăng 12,5%.\n\n"
                    "Tác giả kể lại kỷ niệm quây quần bên bếp lửa cùng bà con vùng núi xa xôi."
                ),
            }
        },
        strict=True,
    )
    assert res_mismatch["saved"] == 1 and res_mismatch["failed"] == 0, f"apply mismatch failed: {res_mismatch}"
    st3 = ws.load_state()
    assert st3["label"]["computed_majority"] == "sinh hoạt hằng ngày"
    assert st3["label"]["value"] == "báo chí - công luận"
    assert LABEL_REVIEW_FLAG in (st3.get("flags") or [])


def test_bug_126_multi_doc_abstract_preserves_intra_doc_newlines_heals_titles_and_warns_mismatch():
    """BUG-126 (1):
    - `clean_multi_doc_abstract` khi đã có `\\n\\n` phân cách văn bản PHẢI giữ nguyên `\\n` đơn bên trong cùng
      một văn bản (không xé 2 văn bản thành 4 đoạn rời như M6944).
    - Tự ghép cặp `Tiêu đề\\n\\nThân bài` cho từng văn bản (như M6995) thành `Tiêu đề\\nThân bài` mà vẫn bảo toàn
      ngoại lệ 1 tiêu đề chung duy nhất ở đầu bài (như M6876).
    - `check_abstract` báo WARNING `multi_doc_block_mismatch` (không phải ERROR) khi số khối lệch `len(docs)`.
    """
    from tomtat.checks import CheckResult, check_abstract, clean_multi_doc_abstract
    from tomtat.config import load_config

    cfg = load_config()

    # 1. Tái hiện M6944: LLM xuất đúng \n trong từng VB và \n\n giữa 2 VB -> phải giữ đúng 2 khối
    raw_m6944 = (
        "Khoản 3 quy định trách nhiệm của lực lượng vũ trang.\n"
        "Điều 14 quy định trách nhiệm của chính quyền các cấp.\n\n"
        "Mặt trận Tổ quốc Việt Nam thực hiện vai trò nòng cốt.\n"
        "Điều 16 quy định trách nhiệm của các tổ chức chính trị - xã hội."
    )
    cleaned_m6944 = clean_multi_doc_abstract(raw_m6944, n_docs=2)
    blocks_m6944 = cleaned_m6944.split("\n\n")
    assert len(blocks_m6944) == 2
    assert "\n" in blocks_m6944[0] and "\n" in blocks_m6944[1]

    # 2. Tái hiện M6995: mỗi VB bị tách Tiêu đề\n\nThân bài (4 khối cho 2 VB) -> tự ghép về đúng 2 khối
    raw_m6995 = (
        "Biểu dương điển hình thi đua Quyết thắng\n\n"
        "Đại hội ghi nhận các tập thể, cá nhân tiêu biểu hoàn thành xuất sắc nhiệm vụ.\n\n"
        "Đẩy mạnh Phong trào thi đua Quyết thắng\n\n"
        "Các đơn vị cần tiếp tục quán triệt lời kêu gọi thi đua ái quốc và nhân rộng điển hình."
    )
    cleaned_m6995 = clean_multi_doc_abstract(raw_m6995, n_docs=2)
    blocks_m6995 = cleaned_m6995.split("\n\n")
    assert len(blocks_m6995) == 2
    assert blocks_m6995[0].startswith("Biểu dương điển hình thi đua Quyết thắng\nĐại hội ghi nhận")
    assert blocks_m6995[1].startswith("Đẩy mạnh Phong trào thi đua Quyết thắng\nCác đơn vị cần")

    # 3. Ngoại lệ 1 tiêu đề chung duy nhất ở đầu bài (M6876: 3 khối cho 2 VB) -> giữ nguyên & không cảnh báo oan
    shared_title = (
        "Hồ Chí Minh trong lòng bạn bè quốc tế\n\n"
        "Văn bản một nêu nhận định về tấm gương và cống hiến lịch sử của Chủ tịch Hồ Chí Minh.\n\n"
        "Văn bản hai khẳng định vai trò lãnh đạo các cuộc kháng chiến giành độc lập dân tộc."
    )
    cleaned_shared = clean_multi_doc_abstract(shared_title, n_docs=2)
    assert len(cleaned_shared.split("\n\n")) == 3

    data_2 = {
        "docs": [
            {"n": 1, "units": [{"id": 1, "text": "Văn bản một nêu nhận định về tấm gương và cống hiến lịch sử của Chủ tịch Hồ Chí Minh.", "words": 20}]},
            {"n": 2, "units": [{"id": 1, "text": "Văn bản hai khẳng định vai trò lãnh đạo các cuộc kháng chiến giành độc lập dân tộc.", "words": 18}]},
        ],
        "budget": {"total_words": 100, "extract_min": 10, "extract_max": 50, "extract_target_mid": 30},
    }
    ext_dummy = " ".join(u["text"] for d in data_2["docs"] for u in d["units"]) * 2

    res_shared = CheckResult()
    check_abstract(data_2, "chính luận", ext_dummy, cleaned_shared, cfg, res_shared)
    assert not any(i.code == "multi_doc_block_mismatch" for i in res_shared.issues)

    # 4. Tách 4 đoạn thân bài cho 2 văn bản -> báo WARNING multi_doc_block_mismatch (không phải ERROR)
    four_blocks = (
        "Đoạn một thuộc văn bản một.\n\n"
        "Đoạn hai cũng thuộc văn bản một.\n\n"
        "Đoạn ba thuộc văn bản hai.\n\n"
        "Đoạn bốn cũng thuộc văn bản hai."
    )
    res_four = CheckResult()
    check_abstract(data_2, "hành chính - công vụ", ext_dummy, four_blocks, cfg, res_four)
    mm_issues = [i for i in res_four.issues if i.code == "multi_doc_block_mismatch"]
    assert len(mm_issues) == 1
    assert mm_issues[0].level == "warning"

    # 5. Đúng 2 khối sạch (kể cả có \n đơn bên trong) -> không có multi_doc_block_mismatch
    res_ok = CheckResult()
    check_abstract(data_2, "hành chính - công vụ", ext_dummy, cleaned_m6944, cfg, res_ok)
    assert not any(i.code == "multi_doc_block_mismatch" for i in res_ok.issues)


def test_bug_126_ocr_line_unwrap_and_legal_clause_trailing_gap_detection():
    """BUG-126 (2):
    - `unwrap_ocr_line_breaks` + `build_units` tự nối các dòng bị ngắt cứng OCR giữa câu (giữ nguyên văn 100% từ,
      giữ tách dòng trước +/-/Điều/Khoản và tách riêng số trang lẻ), đồng thời `_no_split_after_dot` không cắt rời
      `- Điều 14.` khỏi tên điều.
    - Không làm thay đổi văn bản bình thường không có dấu hiệu ngắt dòng cứng OCR.
    - `detect_doc_numbered_sequences` nhận diện chuỗi `+ Khoản 1..6` dưới `- Điều 14.` và `find_extract_numbered_sequence_gaps`
      / `check_extract` bắt đúng lỗi cắt cụt đuôi khi chỉ chọn Khoản 1–2 và bỏ Khoản 3–6.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.textutil import count_words
    from tomtat.units import (
        assemble_extract,
        build_units,
        compute_budget,
        detect_doc_numbered_sequences,
        find_extract_numbered_sequence_gaps,
        unwrap_ocr_line_breaks,
    )

    cfg = load_config()
    ocr_lines = [
        "+ Khoản 3 được bổ sung mới so với Quy chế 290,",
        "theo đó quy định trách nhiệm của lực lượng vũ",
        "trang trong việc tham gia xây dựng, củng cố hệ thống chính",
        "trị ở cơ sở trong tình hình mới. - Điều 14. Trách nhiệm của chính quyền các",
        "cấp: Kế thừa Điều 16, Điều 27 Quy chế 290, sửa",
        "đổi, bổ sung một số nội dung cho phù hợp. Theo đó:",
        "+ Khoản 1 quy định chung về trách nhiệm của",
        "chính quyền các cấp trong thực hiện chủ trương về dân vận. + Khoản 2 quy định trách nhiệm trong cải cách",
        "hành chính; công khai, minh bạch chính sách, ngân sách nhà nước. + Khoản 3 quy định trách nhiệm trong thực",
        "hiện dân chủ ở cơ sở; tiếp công dân, giải quyết khiếu nại, tố cáo.",
        "117",
        "+ Khoản 4 quy định trách nhiệm trong việc",
        "nâng cao đạo đức công vụ và xử lý tham nhũng, tiêu cực. + Khoản 5 quy định trách nhiệm trong phối hợp",
        "với ban dân vận, Mặt trận Tổ quốc Việt Nam cùng cấp. + Khoản 6 quy định trách nhiệm phân công",
        "chủ tịch Ủy ban nhân dân phụ trách công tác dân vận.",
    ]
    raw_words = sum(count_words(ln) for ln in ocr_lines)
    units = build_units(ocr_lines)
    assert sum(u["words"] for u in units) == raw_words
    assert any(u["text"].startswith("- Điều 14. Trách nhiệm của chính quyền các cấp:") for u in units)
    assert any(u["text"] == "117" for u in units)
    assert len(units) <= 12  # Đã gom các dòng vụn về đúng câu/khoản trọn vẹn

    # Văn bản thường (không ngắt cứng giữa câu) không bị nối gộp oan
    normal_paras = [
        "ĐƠN KIẾN NGHỊ TIẾP XÚC CỬ TRI",
        "Lần 3",
        "Kính gửi: Ban Chấp hành Đảng bộ Thành phố",
        "Tôi tên: Nguyễn Văn A.",
        "Thường trú: Quận 1, Thành phố Hồ Chí Minh.",
    ]
    assert unwrap_ocr_line_breaks(normal_paras) == normal_paras

    # Nhận diện đủ chuỗi Khoản 1..6 và bắt lỗi cắt cụt đuôi khi chỉ chọn Khoản 1–2
    seqs = detect_doc_numbered_sequences(units)
    assert len(seqs) == 1
    assert [it["num"] for it in seqs[0]] == [1, 2, 3, 4, 5, 6]

    data = {
        "docs": [{"n": 1, "row": 1, "words": raw_words, "units": units}],
        "budget": compute_budget(raw_words, cfg),
        "query": "",
    }
    k_ids = {it["num"]: it["uid"] for it in seqs[0]}
    truncated_sel = {1: [k_ids[1], k_ids[2]]}
    gaps = find_extract_numbered_sequence_gaps(data, truncated_sel, max_words=data["budget"]["extract_max"])
    assert len(gaps) == 1
    assert gaps[0]["missing_trailing"] == ["Khoản 3", "Khoản 4", "Khoản 5", "Khoản 6"]
    assert gaps[0]["severe"] is True

    trunc_txt, _ = assemble_extract(data, truncated_sel)
    res_trunc = CheckResult()
    check_extract(data, trunc_txt, cfg, res_trunc, extract_selections=truncated_sel)
    gap_warns = [i for i in res_trunc.issues if i.code == "numbered_sequence_gap"]
    assert len(gap_warns) == 1
    assert "Khoản 3" in gap_warns[0].message and "Khoản 6" in gap_warns[0].message

    # Khi phủ đủ cả 6 khoản (dùng excerpts ngắn gọn) -> hết cảnh báo numbered_sequence_gap
    full_sel = {1: [k_ids[k] for k in range(1, 7)]}
    full_exc = {
        1: {
            k_ids[k]: [f"+ Khoản {k}"]
            for k in range(1, 7)
        }
    }
    full_txt, _ = assemble_extract(data, full_sel, excerpts=full_exc)
    res_full = CheckResult()
    check_extract(data, full_txt, cfg, res_full, extract_selections=full_sel, extract_excerpts=full_exc)
    assert not any(i.code == "numbered_sequence_gap" for i in res_full.issues)


def test_bug_126_judge_extract_ok_consistency_auto_rewrite_and_anti_regression_guard(tmp_path):
    """BUG-126 (3):
    - `JUDGE_SCHEMA` đặt `extract_ok`, `extract_issue`, `issues`, `summary` trước 4 điểm số (bảo toàn BUG-032).
    - `step_judge` khi bật `rewrite_once_if_below=True`:
      (a) Nếu `extract_ok=False` -> tự chạy lại 1 vòng `extract` (kèm `extract_issue`) -> `abstract` -> chấm lại G-Eval.
      (b) Nếu `average >= 4.25` nhưng `consistency <= 4.0` (< `min_consistency=4.25`) -> vẫn tự viết lại 1 vòng `abstract`.
      (c) Anti-regression guard: nếu bản viết lại bị chấm điểm G-Eval thấp hơn bản cũ -> hoàn tác sạch về bản cũ.
    """
    from tomtat.checks import run_checks
    from tomtat.config import load_config
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import step_judge
    from tomtat.prompts import JUDGE_SCHEMA, PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import compute_budget

    # 1. Hợp đồng thứ tự khóa trong JUDGE_SCHEMA (`extract_ok`/`extract_issue` đứng đầu `properties`; `issues`/`summary` trước 4 điểm số)
    score_keys = ("relevance", "coherence", "consistency", "fluency")
    prop_keys = list(JUDGE_SCHEMA["properties"].keys())
    req_keys = list(JUDGE_SCHEMA["required"])
    for pre_k in ("extract_ok", "extract_issue", "issues", "summary"):
        assert pre_k in prop_keys
        for sk in score_keys:
            assert prop_keys.index(pre_k) < prop_keys.index(sk)
    for pre_k in ("issues", "summary"):
        assert pre_k in req_keys
        for sk in score_keys:
            assert req_keys.index(pre_k) < req_keys.index(sk)

    cfg = load_config()
    cfg["judge"]["enabled"] = True
    cfg["judge"]["rewrite_once_if_below"] = True
    cfg["judge"]["min_average"] = 4.25
    cfg["judge"]["min_consistency"] = 4.25
    renderer = PromptRenderer(cfg.prompts_dir)

    u1 = "Điều 14 quy định chính quyền các cấp thực hiện chủ trương dân vận, cải cách hành chính và công khai minh bạch ngân sách nhà nước."
    u2 = "Khoản 3 quy định trách nhiệm thực hiện dân chủ ở cơ sở, tiếp công dân, đối thoại và giải quyết khiếu nại, tố cáo của nhân dân."
    u3 = "Khoản 4 quy định nâng cao đạo đức công vụ, thanh tra, kiểm tra và xử lý tham nhũng, tiêu cực theo thẩm quyền."
    u4 = "Khoản 5 quy định trách nhiệm phối hợp với ban dân vận, Mặt trận Tổ quốc Việt Nam và các tổ chức chính trị - xã hội cùng cấp."
    u5 = "Khoản 6 quy định phân công chủ tịch Ủy ban nhân dân phụ trách công tác dân vận và chỉ đạo thực hiện Quy chế dân chủ cơ sở."
    u6 = "Đây là quy định mới so với Quy chế 290 nhằm tăng cường và bảo đảm vai trò, trách nhiệm của chính quyền các cấp trong tình hình mới."
    units = [
        {"id": idx, "para": idx, "text": txt, "words": len(txt.split())}
        for idx, txt in enumerate((u1, u2, u3, u4, u5, u6), start=1)
    ]
    total_w = sum(u["words"] for u in units)
    units_data = {
        "file": "S12601.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
        "ai_extract": u1 + "\n" + u2,
        "ai_abstract": "",
    }

    def _make_state(stem: str):
        ws = FileWorkspace(tmp_path / "work", stem)
        ext_t = u1
        abs_t = "Điều 14 quy định chính quyền thực hiện dân vận, cải cách hành chính."
        chk = run_checks(units_data, "hành chính - công vụ", ext_t, abs_t, cfg, extract_selections={1: [1]})
        st = {
            "file": f"{stem}.docx",
            "stem": stem,
            "status": "da_co_nhap",
            "flags": [],
            "label": {"value": "hành chính - công vụ", "confidence": "cao"},
            "extract": {"selections": {"1": [1]}, "text": ext_t, "words": len(ext_t.split())},
            "abstract": {"text": abs_t, "words": len(abs_t.split()), "attempts": 1},
            "checks": chk.to_dict(),
        }
        ws.save_state(st)
        return ws, st

    # 2a. extract_ok=False -> gọi extract -> abstract -> judge lại và giữ bản mới tốt hơn
    ws_a, st_a = _make_state("S126A")
    steps_a: list[str] = []

    class _ClientA:
        def __init__(self):
            self.j_calls = 0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            steps_a.append(step)
            if step == "judge":
                self.j_calls += 1
                if self.j_calls == 1:
                    return LLMResult(
                        text="",
                        data={
                            "extract_ok": False,
                            "extract_issue": "Bỏ sót Khoản 3 về dân chủ ở cơ sở.",
                            "issues": ["[Phù hợp] Thiếu nội dung Khoản 3 -> bổ sung."],
                            "summary": "Thiếu Khoản 3.",
                            "relevance": 3.5,
                            "coherence": 4.5,
                            "consistency": 4.5,
                            "fluency": 4.5,
                        },
                        model="edu-judge",
                        usage={},
                    )
                return LLMResult(
                    text="",
                    data={
                        "extract_ok": True,
                        "extract_issue": "",
                        "issues": [],
                        "summary": "Đầy đủ và chính xác.",
                        "relevance": 5.0,
                        "coherence": 5.0,
                        "consistency": 5.0,
                        "fluency": 5.0,
                    },
                    model="edu-judge",
                    usage={},
                )
            if step == "extract":
                assert "Khoản 3" in prompt
                return LLMResult(
                    text="",
                    data={"selections": [{"doc": 1, "ids": [1, 2]}], "note": "Đã bổ sung Khoản 3"},
                    model="pro-main",
                    usage={},
                )
            assert step == "abstract"
            return LLMResult(
                text="",
                data={
                    "abstract": "Điều 14 quy định chính quyền thực hiện dân vận, cải cách hành chính, dân chủ ở cơ sở và tiếp công dân.",
                    "note": "Đã bổ sung Khoản 3",
                },
                model="pro-main",
                usage={},
            )

    step_judge(ws_a, units_data, _ClientA(), renderer, cfg, st_a)
    assert steps_a == ["judge", "extract", "abstract", "judge"]
    assert st_a["extract"]["selections"]["1"] == [1, 2]
    assert st_a["judge"]["extract_ok"] is True
    assert st_a["judge"]["average"] == 5.0
    assert st_a["judge"]["rewritten"] is True

    # 2b. average == 4.25 nhưng consistency == 4.0 (< 4.25) -> vẫn tự sửa 1 vòng abstract (không gọi lại extract)
    ws_b, st_b = _make_state("S126B")
    steps_b: list[str] = []

    class _ClientB:
        def __init__(self):
            self.j_calls = 0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            steps_b.append(step)
            if step == "judge":
                self.j_calls += 1
                if self.j_calls == 1:
                    return LLMResult(
                        text="",
                        data={
                            "extract_ok": True,
                            "extract_issue": "",
                            "issues": ["[Nhất quán] Lệch quan hệ bổ ngữ -> sửa lại đúng gốc."],
                            "summary": "Lệch nhẹ nghĩa ở 1 cụm.",
                            "relevance": 4.5,
                            "coherence": 4.5,
                            "consistency": 4.0,
                            "fluency": 4.0,
                        },
                        model="edu-judge",
                        usage={},
                    )
                return LLMResult(
                    text="",
                    data={
                        "extract_ok": True,
                        "extract_issue": "",
                        "issues": [],
                        "summary": "Chuẩn nghĩa hoàn toàn.",
                        "relevance": 4.5,
                        "coherence": 4.5,
                        "consistency": 5.0,
                        "fluency": 4.5,
                    },
                    model="edu-judge",
                    usage={},
                )
            assert step == "abstract"
            return LLMResult(
                text="",
                data={
                    "abstract": "Điều 14 quy định chính quyền thực hiện dân vận, cải cách hành chính.",
                    "note": "Đã sửa đúng quan hệ nghĩa",
                },
                model="pro-main",
                usage={},
            )

    step_judge(ws_b, units_data, _ClientB(), renderer, cfg, st_b)
    assert steps_b == ["judge", "abstract", "judge"]
    assert st_b["judge"]["consistency"] == 5.0
    assert st_b["judge"]["rewritten"] is True

    # 2c. Anti-regression guard: nếu bản viết lại bị điểm G-Eval thấp hơn -> hoàn tác về bản cũ
    ws_c, st_c = _make_state("S126C")
    orig_abs_c = st_c["abstract"]["text"]

    class _ClientC:
        def __init__(self):
            self.j_calls = 0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "judge":
                self.j_calls += 1
                if self.j_calls == 1:
                    return LLMResult(
                        text="",
                        data={
                            "extract_ok": True,
                            "extract_issue": "",
                            "issues": ["[Nhất quán] Lỗi nhẹ."],
                            "summary": "4.0",
                            "relevance": 4.0,
                            "coherence": 4.0,
                            "consistency": 4.0,
                            "fluency": 4.0,
                        },
                        model="edu-judge",
                        usage={},
                    )
                return LLMResult(
                    text="",
                    data={
                        "extract_ok": True,
                        "extract_issue": "",
                        "issues": ["[Nhất quán] Nặng hơn."],
                        "summary": "3.5",
                        "relevance": 3.5,
                        "coherence": 3.5,
                        "consistency": 3.5,
                        "fluency": 3.5,
                    },
                    model="edu-judge",
                    usage={},
                )
            return LLMResult(
                text="",
                data={"abstract": "Bản viết lại kém hơn nhưng hợp lệ độ dài.", "note": "worse"},
                model="pro-main",
                usage={},
            )

    step_judge(ws_c, units_data, _ClientC(), renderer, cfg, st_c)
    assert st_c["abstract"]["text"] == orig_abs_c
    assert st_c["judge"]["average"] == 4.0
    assert st_c["judge"]["rewritten"] is False


def test_bug_126_prompts_skill_and_ui_contract_preserves_doc_first_lcp():
    """BUG-126 (4): Kiểm tra hợp đồng prompt chống lệch nghĩa khi nén, bố cục đa văn bản,
    phủ đều điều/khoản bằng `excerpts`, hiển thị `extract_issue` trên UI và giữ doc-first LCP < 250 (BUG-059)."""
    from tomtat.prompts import PromptRenderer

    root = PROJECT_ROOT
    renderer = PromptRenderer(root / "prompts")

    sys_txt = (root / "prompts" / "system.md").read_text(encoding="utf-8").lower()
    assert "bảo toàn quan hệ ngữ nghĩa" in sys_txt

    for name in ("extract.md", "label_extract.md"):
        txt = (root / "prompts" / name).read_text(encoding="utf-8").lower()
        assert "không dừng sớm" in txt and "excerpts" in txt and "ocr" in txt

    abs_txt = (root / "prompts" / "abstract.md").read_text(encoding="utf-8").lower()
    assert "chống lệch nghĩa" in abs_txt and "bổ ngữ" in abs_txt
    assert "bên trong cùng một văn bản, tuyệt đối không chèn dòng trống" in abs_txt

    judge_txt = (root / "prompts" / "judge.md").read_text(encoding="utf-8").lower()
    assert "extract_ok" in judge_txt and "extract_issue" in judge_txt
    assert "rút gọn làm lệch quan hệ ngữ nghĩa" in judge_txt

    skill_txt = (root / ".agents" / "skills" / "tomtat-batch" / "SKILL.md").read_text(encoding="utf-8").lower()
    assert "chống lệch nghĩa khi rút gọn" in skill_txt and "không dừng sớm" in skill_txt

    ui_checks = (root / "src" / "tomtat" / "web" / "static" / "modules" / "editor" / "checks.js").read_text(encoding="utf-8")
    assert "extract_ok === false" in ui_checks and "extract_issue" in ui_checks

    # Bảo toàn doc-first LCP < 250 (BUG-059) ở cả hai nhánh abstract.md và judge.md
    t_cfg = {"short_max": 100, "short_low": 65, "short_high": 85}
    p_a = renderer.render(
        "abstract.md",
        style="hành chính - công vụ",
        docs=[{"n": 1, "words": 50}, {"n": 2, "words": 50}],
        extract="E1",
        extract_words=40,
        targets=t_cfg,
        ratio_limit=0.70,
        style_guide="",
        merged_source="=== VĂN BẢN 1 ===\nNội dung bài A rất khác biệt hoàn toàn.\n\n=== VĂN BẢN 2 ===\nNội dung bài A2.",
        source_text="",
    )
    p_b = renderer.render(
        "abstract.md",
        style="hành chính - công vụ",
        docs=[{"n": 1, "words": 50}, {"n": 2, "words": 50}],
        extract="E2",
        extract_words=40,
        targets=t_cfg,
        ratio_limit=0.70,
        style_guide="",
        merged_source="=== VĂN BẢN 1 ===\nVăn bản B nói về quy định hành chính hoàn toàn khác.\n\n=== VĂN BẢN 2 ===\nVăn bản B2.",
        source_text="",
    )
    lcp = 0
    for c1, c2 in zip(p_a, p_b):
        if c1 != c2:
            break
        lcp += 1
    assert lcp < 250, f"abstract.md vi phạm doc-first LCP (BUG-059): lcp={lcp}"


def test_bug_129_judge_extract_flag_never_truncated_and_legacy_expanded(tmp_path, make_docx):
    """BUG-129 (1):
    - `_sync_judge_flags` PHẢI lưu đầy đủ toàn văn `judge.extract_issue` (không cắt cứng `[:220]`
      làm cụt giữa âm tiết như `', cầ'` trên `M6210.docx`).
    - `expand_truncated_judge_extract_flags` (dùng trong `FileService.get_file_detail`, `save_draft`,
      `collect_rows`) và `resolveDisplayFlag` (frontend `editor/core.js`) PHẢI tự động khôi phục
      toàn văn cảnh báo cho các `state.json` cũ từng bị cắt `[:220]`.
    """
    import shutil
    import subprocess

    from tomtat.config import load_config
    from tomtat.pipeline import JUDGE_EXTRACT_FLAG_PREFIX, expand_truncated_judge_extract_flags
    from tomtat.pipeline.steps import _sync_judge_flags
    from tomtat.report import collect_rows
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace

    m6210_issue = (
        "Bản trích chọn đã bao quát đầy đủ các ý trọng tâm của cả hai văn bản, "
        "nhưng còn dính nhiễu số trang sách in/OCR đứng lẻ bên trong vùng đánh dấu trích chọn "
        "ở Văn bản 1 ('đã69 họp') và Văn bản 2 ('chỉ đạo71 tác chiến'), cần xóa bỏ các chữ số này."
    )
    assert len(m6210_issue) > 220

    # 1. _sync_judge_flags giữ trọn vẹn cả chuỗi 244 ký tự lẫn chuỗi rất dài (> 600 ký tự)
    st = {
        "flags": [],
        "judge": {
            "average": 5.0,
            "consistency": 5.0,
            "extract_ok": False,
            "extract_issue": m6210_issue,
        },
    }
    _sync_judge_flags(st, 4.25, 4.25)
    assert st["flags"] == [f"{JUDGE_EXTRACT_FLAG_PREFIX}: {m6210_issue}"]
    assert st["flags"][0].endswith("cần xóa bỏ các chữ số này.")

    long_issue = m6210_issue + " " + ("Chi tiết bổ sung về các khoản bị bỏ sót ở Văn bản 2. " * 10).strip()
    st["judge"]["extract_issue"] = long_issue
    _sync_judge_flags(st, 4.25, 4.25)
    assert st["flags"] == [f"{JUDGE_EXTRACT_FLAG_PREFIX}: {long_issue}"]

    # 2. expand_truncated_judge_extract_flags tự khôi phục state cũ bị cắt [:220]
    legacy_flag = f"{JUDGE_EXTRACT_FLAG_PREFIX}: {m6210_issue[:220]}"
    assert legacy_flag.endswith(", cầ")
    legacy_st = {
        "flags": [legacy_flag, "Cờ cảnh báo khác giữ nguyên."],
        "judge": {"extract_ok": False, "extract_issue": m6210_issue},
    }
    assert expand_truncated_judge_extract_flags(legacy_st) == [
        f"{JUDGE_EXTRACT_FLAG_PREFIX}: {m6210_issue}",
        "Cờ cảnh báo khác giữ nguyên.",
    ]
    # Không đụng cờ khi extract_ok=True hoặc khi hậu tố không phải tiền tố của extract_issue
    assert expand_truncated_judge_extract_flags(
        {"flags": [legacy_flag], "judge": {"extract_ok": True, "extract_issue": m6210_issue}}
    ) == [legacy_flag]
    assert expand_truncated_judge_extract_flags(
        {"flags": [f"{JUDGE_EXTRACT_FLAG_PREFIX}: nội dung khác"], "judge": {"extract_ok": False, "extract_issue": m6210_issue}}
    ) == [f"{JUDGE_EXTRACT_FLAG_PREFIX}: nội dung khác"]

    # 3. FileService.get_file_detail & report.collect_rows trả đủ cảnh báo từ state.json cũ
    cfg = load_config()
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["output"] = str(tmp_path / "output")
    cfg["paths"]["work"] = str(tmp_path / "work")
    (tmp_path / "input").mkdir()
    (tmp_path / "output").mkdir()
    (tmp_path / "work").mkdir()
    docx_path = make_docx(
        tmp_path / "input" / "S99129.docx",
        ["", "Chính phủ ban hành chính sách phát triển kinh tế xã hội bền vững trong năm 2025.", "", "", "", "", ""],
    )
    ws = FileWorkspace(cfg.work_dir, docx_path)
    ws.save_state({
        "file": "S99129.docx",
        "stem": "S99129",
        "source_path": str(docx_path),
        "status": "da_co_nhap",
        "flags": [legacy_flag],
        "label": {"value": "chính luận", "confidence": "cao"},
        "extract": {"selections": {"1": [1]}, "text": "Chính phủ ban hành chính sách phát triển kinh tế xã hội bền vững trong năm 2025.", "words": 16},
        "abstract": {"text": "Chính phủ ban hành chính sách phát triển kinh tế xã hội bền vững.", "words": 13},
        "judge": {"average": 5.0, "consistency": 5.0, "extract_ok": False, "extract_issue": m6210_issue},
    })
    detail = FileService(cfg).get_file_detail("S99129")
    assert detail["state"]["flags"] == [f"{JUDGE_EXTRACT_FLAG_PREFIX}: {m6210_issue}"]
    rows = collect_rows(cfg)
    assert len(rows) == 1 and m6210_issue in rows[0]["warnings"]

    # 4. CSS .flags-box bọc dòng an toàn & frontend core.js resolveDisplayFlag khớp 100%
    layout_css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "styles" / "layout.css").read_text(encoding="utf-8")
    assert "overflow-wrap: anywhere;" in layout_css
    node_exe = shutil.which("node")
    if node_exe:
        modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
        script = f"""
import assert from "node:assert/strict";
const {{ resolveDisplayFlag }} = await import("{modules_dir}/editor/core.js");
const full = {m6210_issue!r};
const prefix = "G-Eval phát hiện Bản trích chọn chưa đạt: ";
const st = {{ judge: {{ extract_ok: false, extract_issue: full }} }};
assert.equal(resolveDisplayFlag(prefix + full.slice(0, 220), st), prefix + full);
assert.equal(resolveDisplayFlag("Cờ khác", st), "Cờ khác");
assert.equal(resolveDisplayFlag(prefix + full.slice(0, 220), {{ judge: {{ extract_ok: true, extract_issue: full }} }}), prefix + full.slice(0, 220));
"""
        proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node BUG-129 core.js check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_129_ocr_glued_word_boundary_excerpts_checker_and_frontend_sync():
    """BUG-129 (2):
    - `is_word_boundary_at` / `is_word_boundary_match` / `index_subtokens` (Python) và `isWordBoundaryAt`
      / `snapRangeToWordBoundaries` (JS `excerpt.js`) hỗ trợ đồng bộ ranh giới từ cho nhiễu OCR dính liền:
      + Chữ + 1..4 số cuối token (`đã|69`, `đạo|71`, `địch|1.`, `hoặc|69`, `cho|63`, `Bộ|1`, `TUẤN|716`).
      + 1..4 số đầu token + từ >= 2 chữ IN HOA hoặc có dấu (`239|KỶ`, `69|họp`, `71|Trải`).
      + Chữ thường + tiêu đề IN HOA dính liền (`tác|KỶ YẾU`, `xây|KỶ YẾU`).
    - Bảo toàn tuyệt đối hàng rào âm tính: KHÔNG cắt giữa từ (`tăng trư`, `hỉ`), giữa số (`195|3`),
      mã ASCII IN HOA (`UBTVQH13`, `B52`, `COVID19`), hậu tố điều khoản/đơn vị (`32a`, `17ha`, `13km`,
      `100 m2`, `50 km2`, `4G`, `5G`), công thức/trộn (`H2O`, `a1b2`), handle/hashtag (`@hùng99`, `#việt2025`),
      từ viết hoa học vị/thương hiệu (`ThS`, `iPhone`, `MacBook`, `iOS`, `macOS`), `out_of_order`, chèn từ lạ.
    """
    import shutil
    import subprocess

    from tomtat.checks import CheckResult, check_extract, infer_excerpts_from_extract
    from tomtat.config import load_config
    from tomtat.textutil import index_subtokens, is_word_boundary_at
    from tomtat.units import annotated_source_text, assemble_extract, compute_budget, normalize_excerpts

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "Tháng 1 năm 1953, Ban Chấp hành Trung ương đã69 họp Hội nghị lần thứ tư.",
            "words": 16,
        },
        {
            "id": 2,
            "para": 1,
            "text": "Trung ương Đảng xác định tư tưởng chỉ đạo71 tác chiến của quân đội ta rất rõ ràng.",
            "words": 18,
        },
        {
            "id": 3,
            "para": 1,
            "text": "87 Trải qua hơn 10 ngày đêm chiến đấu, quân ta tiêu diệt 24 đại đội địch1.",
            "words": 17,
        },
        {
            "id": 4,
            "para": 1,
            "text": "Đồng chí được giao phụ trách công tác Đảng, công tácKỶ YẾU HỘI THẢO KHOA HỌC QUỐC GIA.",
            "words": 18,
        },
        {
            "id": 5,
            "para": 1,
            "text": "PGS.TS. NGUYỄN MINH TUẤN716 trình bày tham luận 239KỶ YẾU tăng cường cho63 Điện Biên Phủ.",
            "words": 16,
        },
        {
            "id": 6,
            "para": 1,
            "text": "Theo Nghị quyết 759/UBTVQH13, Điều 32a quy định diện tích 17ha, cách 13km, phòng 100 m2 và công nghệ 5G do ThS trình bày về B52, COVID19, H2O, iPhone, iOS.",
            "words": 31,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    # 1. Exact M6210 / M6207 / M6136 / M6073 / M6213 / M6209 excerpts -> 0 warnings
    raw_sel = [
        {
            "doc": 1,
            "ids": [1, 2, 3, 4, 5],
            "excerpts": [
                {"id": 1, "spans": ["Tháng 1 năm 1953, Ban Chấp hành Trung ương đã", "họp Hội nghị lần thứ tư."]},
                {"id": 2, "spans": ["Trung ương Đảng xác định tư tưởng chỉ đạo", "tác chiến của quân đội ta rất rõ ràng."]},
                {"id": 3, "spans": ["Trải qua hơn 10 ngày đêm chiến đấu, quân ta tiêu diệt 24 đại đội địch"]},
                {"id": 4, "spans": ["Đồng chí được giao phụ trách công tác Đảng, công tác"]},
                {"id": 5, "spans": ["PGS.TS. NGUYỄN MINH TUẤN", "trình bày tham luận", "tăng cường cho", "Điện Biên Phủ."]},
            ],
        }
    ]
    exc_map, exc_warns = normalize_excerpts(data, raw_sel)
    assert exc_warns == [], f"Unexpected excerpt warnings: {exc_warns}"
    assert sorted(exc_map[1].keys()) == [1, 2, 3, 4, 5]

    ext_text, _ = assemble_extract(data, raw_sel)
    for noise in ("đã69", "đạo71", "địch1", "KỶ YẾU", "TUẤN716", "239", "cho63"):
        assert noise not in ext_text
    assert "Trung ương đã họp Hội nghị" in ext_text
    assert "tư tưởng chỉ đạo tác chiến" in ext_text

    # annotated_source_text đánh dấu tách sạch số trang ra ngoài cặp 【...】
    ann = annotated_source_text(data, {1: [1, 2]}, excerpts={1: {1: exc_map[1][1], 2: exc_map[1][2]}})
    assert "đã】69 【họp" in ann
    assert "chỉ đạo】71 【tác chiến" in ann

    # 2. check_extract đạt cả nhánh nhanh (có excerpts) lẫn nhánh chậm (sửa tay trong textarea, không có excerpts)
    res_fast = CheckResult()
    check_extract(data, ext_text, cfg, res_fast, extract_selections={1: [1, 2, 3, 4, 5]}, extract_excerpts=exc_map)
    assert not any(i.code in ("not_verbatim", "out_of_order", "ocr_glued_noise") for i in res_fast.issues)

    res_slow = CheckResult()
    check_extract(data, ext_text, cfg, res_slow)
    assert not any(i.code in ("not_verbatim", "out_of_order", "ocr_glued_noise") for i in res_slow.issues), (
        f"Slow-path failed: {[(i.code, i.message) for i in res_slow.issues]}"
    )
    inf_sel, inf_exc = infer_excerpts_from_extract(data, ext_text)
    assert inf_sel == {1: [1, 2, 3, 4, 5]}
    assert inf_exc == exc_map

    # Digit -> Vietnamese diacritic word ('69họp') cũng được nhận diện đúng ranh giới
    assert is_word_boundary_at("69họp", 2) is True
    assert index_subtokens("69họp đã69 tácKỶ UBTVQH13 32a 17ha m2 ThS") == [
        "69", "họp", "đã", "69", "tác", "KỶ", "UBTVQH13", "32a", "17ha", "m2", "ThS",
    ]

    # 3. Hàng rào âm tính: không bao giờ tách sai giữa từ, số, mã ASCII, đơn vị, học vị/thương hiệu
    indivisible = [
        ("tăng trưởng", 8),    # trư|ởng
        ("1953", 3),           # 195|3
        ("UBTVQH13", 6),       # UBTVQH|13
        ("B52", 1),            # B|52
        ("COVID19", 5),        # COVID|19
        ("32a", 2),            # 32|a
        ("17ha", 2),           # 17|ha
        ("13km", 2),           # 13|km
        ("m2", 1),             # m|2
        ("km2", 2),            # km|2
        ("5G", 1),             # 5|G
        ("H2O", 1),            # H|2O
        ("H2O", 2),            # H2|O
        ("a1b2", 1),           # a|1b2
        ("a1b2", 3),           # a1b|2
        ("@hùng99", 5),        # @hùng|99
        ("#việt2025", 5),      # #việt|2025
        ("ThS", 2),            # Th|S
        ("iPhone", 1),         # i|Phone
        ("MacBook", 3),        # Mac|Book
        ("iOS", 1),            # i|OS
        ("macOS", 3),          # mac|OS
    ]
    for token, pos in indivisible:
        assert is_word_boundary_at(token, pos) is False, f"Should NOT split {token!r} at {pos}"

    bad_cut_exc, bad_warns = normalize_excerpts(
        data,
        [{"doc": 1, "ids": [6], "excerpts": [{"id": 6, "spans": ["Theo Nghị quyết 759/UBTVQH"]}]}],
    )
    assert bad_cut_exc == {} and len(bad_warns) == 1

    res_bad = CheckResult()
    check_extract(data, "Theo Nghị quyết 759/UBTVQH, Điều 32 quy định diện tích 17", cfg, res_bad)
    assert any(i.code == "not_verbatim" for i in res_bad.errors)

    # Đảo thứ tự vẫn bắt out_of_order, chèn từ lạ vẫn bắt not_verbatim
    res_ooo = CheckResult()
    check_extract(
        data,
        "Trung ương Đảng xác định tư tưởng chỉ đạo tác chiến của quân đội ta rất rõ ràng. "
        "Tháng 1 năm 1953, Ban Chấp hành Trung ương đã họp Hội nghị lần thứ tư.",
        cfg,
        res_ooo,
    )
    assert any(i.code == "out_of_order" for i in res_ooo.errors)

    res_hal = CheckResult()
    check_extract(
        data,
        "Tháng 1 năm 1953, Ban Chấp hành Trung ương đã khẩn họp Hội nghị lần thứ tư.",
        cfg,
        res_hal,
    )
    assert any(i.code == "not_verbatim" for i in res_hal.errors)

    # 4. Frontend Node ESM sync (excerpt.js: isWordBoundaryAt, describeUnitDisplay, snapRangeToWordBoundaries)
    node_exe = shutil.which("node")
    if node_exe:
        modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
        script = f"""
import assert from "node:assert/strict";
const {{ store }} = await import("{modules_dir}/state.js");
const {{ describeUnitDisplay, isWordBoundaryAt, snapRangeToWordBoundaries }} = await import("{modules_dir}/editor/excerpt.js");

const u = {{
  id: 4,
  text: "Tháng 1 năm 1953, Ban Chấp hành Trung ương đã69 họp Hội nghị lần thứ tư.",
  words: 16,
}};
store.SELECTIONS = {{ 1: new Set([4]) }};
store.EXCERPTS = {{ 1: {{ 4: ["Tháng 1 năm 1953, Ban Chấp hành Trung ương đã", "họp Hội nghị lần thứ tư."] }} }};
const d = describeUnitDisplay(1, u, true);
assert.equal(d.isPartial, true);
assert.ok(
  d.textHtml.includes('<mark class="unit-excerpt-kept">Tháng 1 năm 1953, Ban Chấp hành Trung ương đã</mark><span class="unit-excerpt-omitted">69 </span><mark class="unit-excerpt-kept">họp Hội nghị lần thứ tư.</mark>'),
  `Unexpected textHtml: ${{d.textHtml}}`
);

// snapRangeToWordBoundaries dừng đúng trước 69 và KỶ YẾU, không kéo theo nhiễu OCR
const snap1 = snapRangeToWordBoundaries("Trung ương đã69 họp", 0, 12); // "Trung ương đ"
assert.equal("Trung ương đã69 họp".slice(snap1.start, snap1.end), "Trung ương đã");
const snap2 = snapRangeToWordBoundaries("công tácKỶ YẾU HỘI THẢO", 0, 7); // "công tá"
assert.equal("công tácKỶ YẾU HỘI THẢO".slice(snap2.start, snap2.end), "công tác");
// Không tách UBTVQH13, 32a, 17ha, m2, ThS, tăng trưởng
const snap3 = snapRangeToWordBoundaries("UBTVQH13", 0, 5);
assert.equal("UBTVQH13".slice(snap3.start, snap3.end), "UBTVQH13");
for (const [tok, pos] of [["tăng trưởng", 8], ["1953", 3], ["UBTVQH13", 6], ["32a", 2], ["17ha", 2], ["m2", 1], ["ThS", 2], ["iPhone", 1], ["iOS", 1]]) {{
  assert.equal(isWordBoundaryAt(tok, pos), false, `JS should NOT split ${{tok}} at ${{pos}}`);
}}
"""
        proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node BUG-129 excerpt.js check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_bug_129_ocr_glued_noise_detector_pipeline_auto_repair_and_prompts_contract(tmp_path):
    """BUG-129 (3):
    - `find_ocr_glued_noise` phát hiện chính xác nhiễu số trang/chú thích/tiêu đề IN HOA dính liền từ
      (`đã69`, `đạo71`, `địch1.`, `TUẤN716`, `tácKỶ YẾU`, `239KỶ YẾU`, `40 năm9 sau`, `số173 tiền`),
      không báo nhầm mã/đơn vị/danh từ dẫn số (`Covid19`, `iPhone15`, `m2`, `UBTVQH13`, `32a`, `17ha`,
      `ThS`, `năm1953`, `ngày12`, `tháng5`, `điều14`, `khoản3`, `số15/2020`, `lớp12`, `@hùng99`).
    - `check_extract` báo `WARNING ocr_glued_noise` (không ép `ERROR`) khi còn dính nhiễu, và sạch khi đã tách.
    - `step_label_and_extract` tự kích hoạt 1 lượt `step_extract` sửa nhiễu OCR khi lượt 1 quên dùng `excerpts`,
      và có chốt hoàn tác nếu lượt sửa không làm giảm số vị trí nhiễu.
    - Prompt (`extract.md`, `label_extract.md`) và skill (`tomtat-batch/SKILL.md`) giữ doc-first LCP < 250.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.textutil import find_ocr_glued_noise
    from tomtat.units import compute_budget

    noisy = (
        "Ban Chấp hành Trung ương đã69 họp, xác định tư tưởng chỉ đạo71 tác chiến, "
        "tiêu diệt 24 đại đội địch1. PGS.TS. NGUYỄN MINH TUẤN716 phụ trách công tácKỶ YẾU HỘI THẢO "
        "và 239KỶ YẾU sau 40 năm9 cùng 10% số173 tiền."
    )
    hits = find_ocr_glued_noise(noisy, max_items=15)
    assert set(hits) == {"đã69", "đạo71", "địch1", "TUẤN716", "tácKỶ YẾU", "239KỶ YẾU", "năm9", "số173"}

    clean = (
        "Covid19, iPhone15, Python3, HTML5, 100 m2, 50 km2, UBTVQH13, Điều 32a, 17ha, 13km, "
        "ThS, năm1953, ngày12, tháng5, điều14, khoản3, số15/2020, ngày12/5, mức12.5, lớp12, "
        "quận1, cấp2, @hùng99, #việt2025, iOS, macOS, B52, H2O."
    )
    assert find_ocr_glued_noise(clean) == []

    cfg = load_config()
    cfg["extract"]["max_attempts"] = 2
    renderer = PromptRenderer(cfg.prompts_dir)

    u1 = "Tháng 1 năm 1953, Ban Chấp hành Trung ương đã69 họp Hội nghị lần thứ tư."
    u2 = "Tại Hội nghị, Chủ tịch Hồ Chí Minh đọc bản báo cáo quan trọng về quân sự và ruộng đất."
    u3 = "Địch thất bại liên tiếp, buộc phải bị động phân tán lực lượng đối phó trên nhiều chiến trường."
    u4 = "Quân ta giữ vững thế chủ động tiến công, nâng cao sức chiến đấu qua các chiến dịch lớn."
    u5 = "Trung ương Đảng xác định tư tưởng chỉ đạo71 tác chiến của quân đội ta rất cụ thể."
    u6 = "Chủ trương phát động quần chúng thực hiện cải cách ruộng đất để bồi dưỡng sức dân kháng chiến."
    u7 = "Khối liên minh công nông và Mặt trận Dân tộc thống nhất ngày càng được củng cố vững chắc."
    units_d1 = [{"id": i, "para": 1, "text": t, "words": len(t.split())} for i, t in enumerate((u1, u2, u3, u4), start=1)]
    units_d2 = [{"id": i, "para": 1, "text": t, "words": len(t.split())} for i, t in enumerate((u5, u6, u7), start=1)]
    total_w = sum(u["words"] for u in units_d1 + units_d2)
    units_data = {
        "file": "M99129.docx",
        "kind": "M",
        "query": "",
        "docs": [
            {"n": 1, "row": 1, "words": sum(u["words"] for u in units_d1), "units": units_d1},
            {"n": 2, "row": 2, "words": sum(u["words"] for u in units_d2), "units": units_d2},
        ],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }

    # check_extract phát WARNING ocr_glued_noise (không phải ERROR)
    res_w = CheckResult()
    check_extract(data=units_data, extract=f"{u1}\n{u5}", cfg=cfg, res=res_w)
    assert any(i.code == "ocr_glued_noise" and i.level == "warning" for i in res_w.warnings)
    assert not any(i.code == "ocr_glued_noise" for i in res_w.errors)

    # step_label_and_extract tự gọi 1 lượt step_extract khi lượt 1 quên tách đã69/đạo71
    ws = FileWorkspace(tmp_path / "work", "M99129")
    st = {"file": "M99129.docx", "stem": "M99129", "status": "chua_xu_ly", "flags": []}
    seen_steps: list[str] = []

    class _RepairClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_steps.append(step)
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "chính luận",
                        "per_doc": [
                            {"doc": 1, "label": "chính luận", "reason": "ok"},
                            {"doc": 2, "label": "chính luận", "reason": "ok"},
                        ],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [1, 2]}, {"doc": 2, "ids": [1]}],
                        "note": "pass1",
                    },
                    model="mock-pro",
                    usage={},
                )
            assert step == "extract"
            assert "đã69" in prompt and "đạo71" in prompt
            return LLMResult(
                text="",
                data={
                    "selections": [
                        {
                            "doc": 1,
                            "ids": [1, 2],
                            "excerpts": [
                                {"id": 1, "spans": ["Tháng 1 năm 1953, Ban Chấp hành Trung ương đã", "họp Hội nghị lần thứ tư."]}
                            ],
                        },
                        {
                            "doc": 2,
                            "ids": [1],
                            "excerpts": [
                                {"id": 1, "spans": ["Trung ương Đảng xác định tư tưởng chỉ đạo", "tác chiến của quân đội ta rất cụ thể."]}
                            ],
                        },
                    ],
                    "note": "cleaned",
                },
                model="mock-pro",
                usage={},
            )

    step_label_and_extract(ws, units_data, _RepairClient(), renderer, cfg, st)
    assert seen_steps == ["label_extract", "extract"]
    assert "đã69" not in st["extract"]["text"] and "đạo71" not in st["extract"]["text"]
    assert "đã họp" in st["extract"]["text"] and "chỉ đạo tác chiến" in st["extract"]["text"]
    assert "1" in st["extract"]["excerpts"]["1"] and "1" in st["extract"]["excerpts"]["2"]

    # Chốt hoàn tác: nếu lượt sửa vẫn giữ nguyên số lỗi nhiễu OCR -> giữ bản gốc lượt 1
    ws_rb = FileWorkspace(tmp_path / "work", "M99129B")
    st_rb = {"file": "M99129B.docx", "stem": "M99129B", "status": "chua_xu_ly", "flags": []}

    class _NoImproveClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "chính luận",
                        "per_doc": [
                            {"doc": 1, "label": "chính luận", "reason": "ok"},
                            {"doc": 2, "label": "chính luận", "reason": "ok"},
                        ],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [1, 2]}, {"doc": 2, "ids": [1]}],
                        "note": "pass1_keep",
                    },
                    model="mock-pro",
                    usage={},
                )
            return LLMResult(
                text="",
                data={"selections": [{"doc": 1, "ids": [1]}, {"doc": 2, "ids": [1]}], "note": "still_noisy"},
                model="mock-pro",
                usage={},
            )

    step_label_and_extract(ws_rb, units_data, _NoImproveClient(), renderer, cfg, st_rb)
    assert st_rb["extract"]["note"] == "pass1_keep"

    # Hợp đồng prompt & skill + doc-first LCP < 250
    for rel in ("prompts/extract.md", "prompts/label_extract.md"):
        ptxt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert "đã69 họp" in ptxt and "excerpts" in ptxt and "KỶ YẾU" in ptxt
        assert ptxt.index("{{ units_listing }}") < ptxt.index("# NHIỆM VỤ")
    skill_txt = (PROJECT_ROOT / ".agents" / "skills" / "tomtat-batch" / "SKILL.md").read_text(encoding="utf-8")
    assert "đã69 họp" in skill_txt and "excerpts" in skill_txt
    p1 = renderer.render("extract.md", docs=[{"n": 1, "words": 50}], budget=units_data["budget"], query="", units_listing="[1] Văn bản thứ nhất rất khác biệt.", retry_message="", user_note="")
    p2 = renderer.render("extract.md", docs=[{"n": 1, "words": 50}], budget=units_data["budget"], query="", units_listing="[1] Nội dung thứ hai hoàn toàn khác.", retry_message="", user_note="")
    lcp = sum(1 for _ in __import__("itertools").takewhile(lambda ab: ab[0] == ab[1], zip(p1, p2)))
    assert lcp < 250, f"extract.md vi phạm doc-first LCP: {lcp}"


def test_bug_131_ocr_trailing_page_num_unwrap_standalone_detector_and_auto_repair(tmp_path):
    """BUG-131:
    1) `unwrap_ocr_line_breaks` + `build_units`: ở văn bản ngắt dòng cứng OCR có số trang đứng cuối dòng
       ngay sau dấu kết câu (vd. `M6207`: `... về phía bắc. 87\\nTrải qua...`, `... nào nữa? 85\\nChúng có thể...`,
       `... (nếu có). 143\\nb) Tiến hành...`), PHẢI tách riêng số trang thành đơn vị độc lập (`"87"`, `"85"`, `"143"`)
       mà không xóa/sửa bất kỳ ký tự nào, để câu tiếp theo sạch ngay từ lúc `inspect`.
       Đồng thời KHÔNG tách nhầm viết tắt (`tr. 501\\nKhiếu nại`), năm 4 chữ số (`1954`), dòng nối chữ thường
       (`... 10 km. 20\\nnăm sau`), hay văn bản thường không ngắt cứng OCR.
    2) `find_ocr_glued_noise`: phát hiện thêm dòng chỉ chứa số trang (`"87"`, `"117"`), số trang đứng lẻ đầu câu
       (`"87 Trải qua..."`, `"... của chúng. 87 Trải qua..."`, `"143 b)..."`, `"706 NÂNG CAO..."`), và số trang
       dính dấu chấm (`"2013.79"`, `"501.55"`, `"...710"`); KHÔNG báo nhầm `"28 năm..."`, `"5 Bước..."`,
       `"10 Điều..."`, `"24 Đại đội..."`, `"200 USD"`, `"100.000"`, `"1.000"`, `"192.168.1.1"`, `"tr. 501 Khiếu"`.
    3) `check_extract` + `step_label_and_extract`: tự cảnh báo và tự sửa 1 lượt cả khi câu CHỈ dính số trang
       đứng lẻ đầu câu (`"87 Trải qua..."`, không kèm `địch1`); prompt/skill giữ doc-first LCP < 250.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.textutil import find_ocr_glued_noise
    from tomtat.units import build_units, compute_budget, unwrap_ocr_line_breaks

    # 1. unwrap_ocr_line_breaks cô lập số trang cuối dòng OCR (M6207 D1 '85', D2 '87', M6146 '143 b)')
    ocr_lines = [
        "Trước đó hai ngày, ta đã tiêu diệt một bộ phận",
        "quân địch ở Điện Biên Phủ tiến lên tại Bản Tấu cách Điện",
        "Biên Phủ khoảng 10 km về phía bắc. 87",
        "Trải qua hơn 10 ngày đêm chiến đấu, truy kích, bao",
        "vây và tiêu diệt địch trong miền núi hiểm trở này.",
        "Rồi đây, tình hình địch có thể biến hoá như thế",
        "nào nữa? 85",
        "Chúng có thể vừa giữ Điện Biên Phủ vừa giữ Lai",
        "Châu, một nơi chính, một nơi phụ. 143",
        "b) Tiến hành xác minh nội dung tố cáo",
        "theo đúng trình tự pháp luật quy định.",
    ]
    unwrapped = unwrap_ocr_line_breaks(ocr_lines)
    assert "87" in unwrapped and "85" in unwrapped and "143" in unwrapped
    assert " ".join(unwrapped) == " ".join(ocr_lines)  # 0 ký tự bị mất hay sửa đổi
    built = build_units(ocr_lines)
    unit_texts = [u["text"] for u in built]
    assert "87" in unit_texts and "85" in unit_texts and "143" in unit_texts
    assert any(t.startswith("Trải qua hơn 10 ngày đêm") for t in unit_texts)
    assert any(t.startswith("Chúng có thể vừa giữ Điện Biên Phủ") for t in unit_texts)
    assert any(t.startswith("b) Tiến hành xác minh") for t in unit_texts)
    assert not any(t.startswith(("87 ", "85 ", "143 ")) for t in unit_texts)

    # Hàng rào âm tính cho unwrap_ocr_line_breaks: tr. 501, chữ thường nối tiếp ("20\nnăm sau"), năm 4 chữ số 1954
    guard_ocr_lines = [
        "Viện Ngôn ngữ học biên soạn Từ điển tiếng Việt, Nxb.",
        "Đà Nẵng, 2004, tr. 501",
        "Khiếu nại hành chính là việc cơ quan đề nghị xem xét",
        "lại quyết định trái pháp luật trong khoảng 10 km. 20",
        "năm sau tình hình vẫn tiếp tục chuyển biến tích cực",
        "nhiều mặt và đạt kết quả cao. 1954",
        "Chiến dịch lịch sử đã mở ra giai đoạn mới cho đất",
        "nước trên nhiều phương diện.",
    ]
    unwrapped_guard = unwrap_ocr_line_breaks(guard_ocr_lines)
    assert "501" not in unwrapped_guard
    assert "20" not in unwrapped_guard
    assert "1954" not in unwrapped_guard
    assert any("tr. 501 Khiếu nại" in p for p in unwrapped_guard)
    assert any("10 km. 20 năm sau" in p for p in unwrapped_guard)
    assert any("1954 Chiến dịch" in p for p in unwrapped_guard)

    # Văn bản bình thường (không ngắt dòng cứng OCR) tuyệt đối không bị đụng tới
    normal_paras = [
        "Đoạn một kết thúc bình thường. 87",
        "Đoạn hai mở đầu bình thường.",
        "Đoạn ba kết thúc rõ ràng.",
        "Đoạn bốn cũng hoàn chỉnh.",
    ]
    assert unwrap_ocr_line_breaks(normal_paras) == normal_paras

    # 2. find_ocr_glued_noise bắt đủ số trang đứng lẻ, đầu câu và dính dấu chấm; không báo nhầm tiêu đề/số liệu
    noisy_standalone = (
        "117\n"
        "Ngày 13 tháng 12, quân ta tiêu diệt địch trên đường rút lui của chúng. "
        "87 Trải qua hơn 10 ngày đêm chiến đấu, quân ta tiêu diệt 24 đại đội địch1.\n"
        "143 b) Tiến hành xác minh theo Luật năm 2013.79 và tài liệu tr. 501.55 cùng năm 2022,...710\n"
        "706 NÂNG CAO TÍNH LÝ LUẬN."
    )
    found = set(find_ocr_glued_noise(noisy_standalone, max_items=15))
    assert {"117", "87 Trải", "địch1", "143 b)", "2013.79", "501.55", "...710", "706 NÂNG"}.issubset(found)

    clean_prose = (
        "1954\n"
        "28 năm trong quân ngũ, ông tham gia nhiều chiến dịch lớn.\n"
        "5 Bước xây dựng kế hoạch. 10 Điều cần biết về pháp luật. 7 Thói quen tốt.\n"
        "24 Đại đội được tuyên dương. 15 Bộ, ngành phối hợp với 200 USD và 500 VND.\n"
        "Tổng kinh phí đạt 1.000 tỷ đồng, diện tích 100.000 m2 và 250.000 hộ dân.\n"
        "Địa chỉ máy chủ 192.168.1.1 phiên bản 2024.1.0, xem thêm tr. 501 Khiếu nại hành chính.\n"
        "1 Việt Nam phát triển bền vững."
    )
    assert find_ocr_glued_noise(clean_prose) == []

    # 3. check_extract & step_label_and_extract tự bắt và sửa câu CHỈ dính "87 Trải qua..." (không có địch1)
    cfg = load_config()
    cfg["extract"]["max_attempts"] = 2
    renderer = PromptRenderer(cfg.prompts_dir)
    s1 = "Ngày 10 tháng 12 năm 1953, tiếng súng tiến công của quân ta nổ trên mặt trận Lai Châu."
    s2 = "Ngày 12 tháng 12 năm 1953, quân ta tiến vào giải phóng thị xã Lai Châu thắng lợi."
    s3 = "87 Trải qua hơn 10 ngày đêm chiến đấu, quân ta giải phóng toàn bộ khu vực Lai Châu."
    s4 = "Trong khi đó, các đơn vị của ta bám sát quân địch mới nhảy dù xuống Điện Biên Phủ."
    s5 = "Quân địch bị bao vây chặt và bị chặn hoàn toàn đường rút chạy sang Thượng Lào."
    s6 = "Thắng lợi này tạo điều kiện rất thuận lợi cho bước phát triển tiếp theo của chiến dịch."
    units = [{"id": i, "para": 1, "text": t, "words": len(t.split())} for i, t in enumerate((s1, s2, s3, s4, s5, s6), start=1)]
    total_w = sum(u["words"] for u in units)
    units_data = {
        "file": "S99130.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }

    res_w = CheckResult()
    check_extract(units_data, f"{s1} {s3}", cfg, res_w)
    assert any(i.code == "ocr_glued_noise" and "87 Trải" in i.message for i in res_w.warnings)

    ws = FileWorkspace(tmp_path / "work", "S99130")
    st = {"file": "S99130.docx", "stem": "S99130", "status": "chua_xu_ly", "flags": []}
    seen_steps: list[str] = []

    class _LeadPageRepairClient:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_steps.append(step)
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "báo chí - công luận",
                        "per_doc": [{"doc": 1, "label": "báo chí - công luận", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [1, 3]}],
                        "note": "pass1",
                    },
                    model="mock-pro",
                    usage={},
                )
            assert step == "extract" and "87 Trải" in prompt
            return LLMResult(
                text="",
                data={
                    "selections": [{
                        "doc": 1,
                        "ids": [1, 3],
                        "excerpts": [{"id": 3, "spans": ["Trải qua hơn 10 ngày đêm chiến đấu, quân ta giải phóng toàn bộ khu vực Lai Châu."]}],
                    }],
                    "note": "cleaned_lead_page",
                },
                model="mock-pro",
                usage={},
            )

    step_label_and_extract(ws, units_data, _LeadPageRepairClient(), renderer, cfg, st)
    assert seen_steps == ["label_extract", "extract"]
    assert "87 Trải" not in st["extract"]["text"]
    assert "Trải qua hơn 10 ngày đêm" in st["extract"]["text"]
    assert st["extract"]["excerpts"] == {
        "1": {"3": ["Trải qua hơn 10 ngày đêm chiến đấu, quân ta giải phóng toàn bộ khu vực Lai Châu."]}
    }

    for rel in ("prompts/extract.md", "prompts/label_extract.md", ".agents/skills/tomtat-batch/SKILL.md"):
        assert "87 Trải qua" in (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def test_bug_132_excerpt_span_attached_punctuation_join_and_matcher():
    """BUG-132:
    - `join_excerpt_spans` (dùng trong `assemble_extract`, `find_extract_ocr_glued_noise`, `trim_extract_selections`)
      PHẢI ghép sát không chèn dấu cách thừa trước các span mở đầu bằng dấu câu đóng/ngắt (`.,;:!?)]}”’`)
      hoặc dấu ngoặc kép đóng thuần dấu câu (`".`, `"`), ví dụ:
      + `["... tiêu diệt 24 đại đội địch", "."]` -> `"... tiêu diệt 24 đại đội địch."` (không còn `"địch ."`).
      + `["... Cờ giải phóng", ", cơ quan ngôn luận..."]` -> `"... Cờ giải phóng, cơ quan ngôn luận..."`.
      + Đồng thời VẪN giữ dấu cách trước dấu ngoặc kép mở chứa chữ (`["... chỉ đạo", '"Phương châm...']`).
    - `_UnitMatcherIndex` (`check_extract` slow-path & `infer_excerpts_from_extract`) PHẢI chấp nhận 0 lỗi
      và suy diễn ngược chính xác khi người duyệt gõ tay trực tiếp `"đại đội địch."` hay `"Cờ giải phóng, cơ quan..."`
      trong ô trích chọn (không có metadata `excerpts`), đồng thời chặn nghiêm mọi dấu câu tự bịa không có trong gốc.
    """
    from tomtat.checks import CheckResult, check_extract, infer_excerpts_from_extract
    from tomtat.config import load_config
    from tomtat.units import annotated_source_text, assemble_extract, compute_budget, join_excerpt_spans

    # 1. Kiểm thử trực tiếp join_excerpt_spans
    assert join_excerpt_spans(["tiêu diệt 24 đại đội địch", "."]) == "tiêu diệt 24 đại đội địch."
    assert join_excerpt_spans(["Cờ giải phóng", ", cơ quan ngôn luận của Trung ương."]) == (
        "Cờ giải phóng, cơ quan ngôn luận của Trung ương."
    )
    assert join_excerpt_spans(["quyền và nghĩa vụ", "; trách nhiệm của công dân."]) == (
        "quyền và nghĩa vụ; trách nhiệm của công dân."
    )
    assert join_excerpt_spans(["kiên quyết không đánh", '".']) == 'kiên quyết không đánh".'
    assert join_excerpt_spans(["tư tưởng chỉ đạo", '"Phương châm chung']) == 'tư tưởng chỉ đạo "Phương châm chung'
    assert join_excerpt_spans(["Ban Chấp hành Trung ương đã", "họp Hội nghị lần thứ tư."]) == (
        "Ban Chấp hành Trung ương đã họp Hội nghị lần thứ tư."
    )

    # 2. End-to-end M6207 ('địch1.') & M6137 ('phóng2, cơ quan...') — cả fast-path lẫn slow-path (sửa tay)
    cfg = load_config()
    units = [
        {"id": 1, "para": 1, "text": "GIẢI PHÓNG LAI CHÂU, BAO VÂY ĐIỆN BIÊN PHỦ", "words": 9},
        {
            "id": 2,
            "para": 2,
            "text": "87 Trải qua hơn 10 ngày đêm chiến đấu, quân ta đã giải phóng toàn bộ khu vực Lai Châu, tiêu diệt 24 đại đội địch1.",
            "words": 27,
        },
        {
            "id": 3,
            "para": 2,
            "text": "Trong khi đó, các đơn vị của ta đã bám sát quân địch mới nhảy dù xuống Điện Biên Phủ.",
            "words": 21,
        },
        {
            "id": 4,
            "para": 2,
            "text": "Trung ương quyết định ra tờ Cờ giải phóng2, cơ quan ngôn luận của Trung ương Đảng.",
            "words": 18,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "budget": compute_budget(total_w, cfg),
    }

    sel = {1: [2, 3, 4]}
    exc = {
        1: {
            2: [
                "Trải qua hơn 10 ngày đêm chiến đấu, quân ta đã giải phóng toàn bộ khu vực Lai Châu, tiêu diệt 24 đại đội địch",
                ".",
            ],
            4: [
                "Trung ương quyết định ra tờ Cờ giải phóng",
                ", cơ quan ngôn luận của Trung ương Đảng.",
            ],
        }
    }
    ext_text, _ = assemble_extract(data, sel, excerpts=exc)
    assert "tiêu diệt 24 đại đội địch. Trong khi đó" in ext_text
    assert "địch ." not in ext_text
    assert "Cờ giải phóng, cơ quan ngôn luận của Trung ương Đảng." in ext_text
    assert "phóng ," not in ext_text

    ann = annotated_source_text(data, sel, extract_text=ext_text, excerpts=exc)
    # BUG-137 (tiến hóa có chủ đích từ BUG-132): dấu chấm đơn lẻ đứng rời sau số chú thích/vế bỏ không bọc thành `【.】`
    assert "đại đội địch】1." in ann and "【.】" not in ann
    assert "Cờ giải phóng】2【, cơ quan ngôn luận của Trung ương Đảng.】" in ann

    # Fast-path (có metadata excerpts)
    res_fast = CheckResult()
    check_extract(data, ext_text, cfg, res_fast, extract_selections=sel, extract_excerpts=exc)
    assert not any(i.code in ("not_verbatim", "out_of_order", "ocr_glued_noise") for i in res_fast.issues)

    # Slow-path (không có metadata excerpts — giả lập gõ tay dấu '.' và ',' trực tiếp trong textarea)
    res_slow = CheckResult()
    check_extract(data, ext_text, cfg, res_slow)
    assert not any(i.code in ("not_verbatim", "out_of_order", "ocr_glued_noise") for i in res_slow.issues), (
        f"Slow-path failed on attached punctuation: {[(i.code, i.message) for i in res_slow.issues]}"
    )
    inf_sel, inf_exc = infer_excerpts_from_extract(data, ext_text)
    assert inf_sel == sel
    assert inf_exc == exc

    # 3. Hàng rào âm tính: tự bịa dấu câu không có trong đơn vị gốc vẫn bị chặn ERROR not_verbatim
    res_bad_head = CheckResult()
    check_extract(data, "GIẢI PHÓNG LAI CHÂU, BAO VÂY ĐIỆN BIÊN PHỦ.", cfg, res_bad_head)
    assert any(i.code == "not_verbatim" for i in res_bad_head.errors)

    res_bad_excl = CheckResult()
    check_extract(
        data,
        "Trải qua hơn 10 ngày đêm chiến đấu, quân ta đã giải phóng toàn bộ khu vực Lai Châu, tiêu diệt 24 đại đội địch!",
        cfg,
        res_bad_excl,
    )
    assert any(i.code == "not_verbatim" for i in res_bad_excl.errors)


def test_bug_133_excerpt_terminal_period_preservation_warning_and_quote_footnote_ocr(tmp_path):
    """BUG-133:
    1) `ensure_excerpt_terminal_punctuation`:
       - Tự bảo toàn dấu kết câu (`.`, `!`, `?`) cho các câu trích 1 phần cắt bỏ vế phụ cuối câu
         (vd. `M6199` D2[5]: `"... tinh thần chiến đấu suy sụp"` -> `["... tinh thần chiến đấu suy sụp", "."]`),
         tự gọn dấu phẩy cuối span (`"... cách mạng,"` -> không tạo `",."`), tự giữ dấu ngoặc/ngoặc kép đóng
         nguyên văn khi thiếu (`")."` ở `M6162`, `["”", "."]` cho `”4.` ở `M6192`), và bỏ qua gạch chân chú thích `___`.
       - TUYỆT ĐỐI không gắn dấu chấm vào đề mục/tiêu đề (`1. Ban hành...`, `THƯ GỬI...`, `Thụ lý...`),
         bullet ngắn (`- Mở hồ sơ...`), đoạn ngắn `< 6` từ, hay câu gốc không kết thúc bằng `.!?`.
    2) `check_extract`:
       - Phát `WARNING missing_excerpt_period` (không ép `ERROR`) khi câu trích 1 phần bị mất dấu chấm trước câu viết Hoa kế tiếp;
         khi đã thêm dấu chấm thì `0` lỗi / `0` cảnh báo cả fast-path lẫn slow-path (kể cả gốc có `”4.` và `1. ___`).
    3) `find_ocr_glued_noise` nhóm 6:
       - Phát hiện số chú thích/số trang dính ngay sau dấu ngoặc kép đóng (`”1`, `”2`, `’1`, `"1`) và dấu phẩy/chấm phẩy
         giữa 2 từ thường (`chủ quan,7 luôn`, `công dân;11 giải thích`), không báo nhầm `18,5`, `Điều 1,2`, `"10 năm"`.
    4) `step_label_and_extract` và `prompts/{extract,label_extract}.md` + `SKILL.md` đồng bộ và giữ doc-first LCP < 250.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.textutil import find_ocr_glued_noise
    from tomtat.units import (
        assemble_extract,
        compute_budget,
        ensure_excerpt_terminal_punctuation,
    )

    cfg = load_config()
    units = [
        {
            "id": 1,
            "para": 1,
            "text": "1. Ban hành nội quy tiếp công dân Theo quy định của Luật tiếp công dân năm 2013.",
            "words": 17,
        },
        {
            "id": 2,
            "para": 2,
            "text": "Tuy nhiên, bọn tướng tá Pháp - Mỹ thừa nhận chất lượng ngày càng sút kém, tinh thần chiến đấu suy sụp, dù chúng đã vận dụng mọi thủ đoạn chiến tranh tâm lý.",
            "words": 34,
        },
        {
            "id": 3,
            "para": 2,
            "text": "Ngay trong mùa hè năm 1953, địch đã mở nhiều cuộc hành quân càn quét dữ dội.",
            "words": 18,
        },
        {
            "id": 4,
            "para": 2,
            "text": "Sinh ra trong gia đình có truyền thống yêu nước, cách mạng, lớn lên trên vùng đất giàu truyền thống lịch sử.",
            "words": 23,
        },
        {
            "id": 5,
            "para": 2,
            "text": "Đảng khẳng định “Đảng lãnh đạo cách mạng, chứ Đảng không thay nhân dân cầm quyền”4.",
            "words": 17,
        },
        {
            "id": 6,
            "para": 2,
            "text": "Đồng chí nhấn mạnh tổng kết thực tiễn để “đúc rút thành lý luận” vì chỉ có “lý luận đó mới hướng dẫn hành động” 1. _______________",
            "words": 29,
        },
        {
            "id": 7,
            "para": 3,
            "text": "- Mở hồ sơ giải quyết tố cáo (thời điểm mở hồ sơ là ngày tổ xác minh được thành lập).",
            "words": 20,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "file": "S99133.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }

    sel = {1: [1, 2, 3, 4, 5, 6, 7]}
    raw_exc = {
        1: {
            1: ["1. Ban hành nội quy tiếp công dân"],
            2: ["Tuy nhiên, bọn tướng tá Pháp - Mỹ thừa nhận chất lượng ngày càng sút kém, tinh thần chiến đấu suy sụp"],
            4: ["Sinh ra trong gia đình có truyền thống yêu nước, cách mạng,"],
            5: ["Đảng khẳng định “Đảng lãnh đạo cách mạng, chứ Đảng không thay nhân dân cầm quyền"],
            6: ["Đồng chí nhấn mạnh tổng kết thực tiễn để “đúc rút thành lý luận”"],
            7: ["- Mở hồ sơ giải quyết tố cáo"],
        }
    }

    # Trước khi chạy ensure_excerpt_terminal_punctuation -> check_extract phát WARNING missing_excerpt_period
    raw_txt, _ = assemble_extract(data, sel, excerpts=raw_exc)
    assert "chiến đấu suy sụp Ngay trong mùa hè" in raw_txt
    res_warn = CheckResult()
    check_extract(data, raw_txt, cfg, res_warn, extract_selections=sel, extract_excerpts=raw_exc)
    assert any(i.code == "missing_excerpt_period" and i.level == "warning" for i in res_warn.warnings)

    # Sau ensure_excerpt_terminal_punctuation -> bảo toàn dấu chấm sạch, không đụng tiêu đề [1] & bullet ngắn [7]
    fixed_exc = ensure_excerpt_terminal_punctuation(data, sel, excerpts=raw_exc)
    assert fixed_exc[1][1] == ["1. Ban hành nội quy tiếp công dân"]  # heading: giữ nguyên không chấm
    assert fixed_exc[1][2] == [
        "Tuy nhiên, bọn tướng tá Pháp - Mỹ thừa nhận chất lượng ngày càng sút kém, tinh thần chiến đấu suy sụp",
        ".",
    ]
    assert fixed_exc[1][4] == ["Sinh ra trong gia đình có truyền thống yêu nước, cách mạng", "."]  # gọn dấu ',' -> không ',.'
    assert fixed_exc[1][5] == [
        "Đảng khẳng định “Đảng lãnh đạo cách mạng, chứ Đảng không thay nhân dân cầm quyền”",
        ".",
    ]
    assert fixed_exc[1][6] == ["Đồng chí nhấn mạnh tổng kết thực tiễn để “đúc rút thành lý luận”", "."]
    assert fixed_exc[1][7] == ["- Mở hồ sơ giải quyết tố cáo"]  # bullet ngắn: giữ nguyên không chấm

    fixed_txt, _ = assemble_extract(data, sel, excerpts=fixed_exc)
    assert "chiến đấu suy sụp. Ngay trong mùa hè" in fixed_txt
    assert "cách mạng." in fixed_txt and ",." not in fixed_txt
    assert "cầm quyền”." in fixed_txt
    assert "thành lý luận”." in fixed_txt

    # Đạt 0 lỗi & 0 cảnh báo missing_excerpt_period ở cả fast-path lẫn slow-path (gõ tay không metadata)
    res_fast = CheckResult()
    check_extract(data, fixed_txt, cfg, res_fast, extract_selections=sel, extract_excerpts=fixed_exc)
    assert not any(i.code in ("not_verbatim", "out_of_order", "missing_excerpt_period") for i in res_fast.issues)
    res_slow = CheckResult()
    check_extract(data, fixed_txt, cfg, res_slow)
    assert not any(i.code in ("not_verbatim", "out_of_order", "missing_excerpt_period") for i in res_slow.issues), (
        f"Slow-path failed: {[(i.code, i.message) for i in res_slow.issues]}"
    )

    # Nhóm 6 find_ocr_glued_noise: bắt ”1, ”2, ,7, ;11; không báo nhầm 18,5 / Điều 1,2 / "10 năm"
    noisy_q = 'Thành quả “chưa từng có”2. Không chủ quan,7 luôn cảnh giác; quyền của công dân;11 giải thích rõ.'
    assert set(find_ocr_glued_noise(noisy_q, max_items=10)) == {"”2", ",7", ";11"}
    clean_q = 'Tăng 18,5% theo Điều 1,2 quy định; bài viết nêu "10 năm đổi mới" và đạt 1.264 triệu đôla.'
    assert find_ocr_glued_noise(clean_q) == []

    # Pipeline step_label_and_extract tự động gọi ensure_excerpt_terminal_punctuation
    ws = FileWorkspace(tmp_path / "work", "S99133")
    st = {"file": "S99133.docx", "stem": "S99133", "status": "chua_xu_ly", "flags": []}
    renderer = PromptRenderer(cfg.prompts_dir)

    class _Client133:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            return LLMResult(
                text="",
                data={
                    "label": "chính luận",
                    "per_doc": [{"doc": 1, "label": "chính luận", "reason": "ok"}],
                    "confidence": "cao",
                    "reason": "ok",
                    "selections": [{
                        "doc": 1,
                        "ids": [2, 3],
                        "excerpts": [{
                            "id": 2,
                            "spans": ["Tuy nhiên, bọn tướng tá Pháp - Mỹ thừa nhận chất lượng ngày càng sút kém, tinh thần chiến đấu suy sụp"],
                        }],
                    }],
                    "note": "ok",
                },
                model="mock-pro",
                usage={},
            )

    step_label_and_extract(ws, data, _Client133(), renderer, cfg, st)
    assert "tinh thần chiến đấu suy sụp. Ngay trong mùa hè" in st["extract"]["text"]
    assert st["extract"]["excerpts"]["1"]["2"][-1] == "."

    for rel in ("prompts/extract.md", "prompts/label_extract.md"):
        assert "tinh thần chiến đấu suy sụp" in (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def test_bug_135_pua_symbol_bullet_excerpt_matching_colon_lead_trimming_and_retry(tmp_path):
    """BUG-135:
    1) `_find_verbatim_span_in_unit` & `normalize_excerpts`:
       - Chấp nhận `excerpts.spans` khi LLM xóa ký tự Private Use Area (`\\uf0b7` bullet font Symbol Word trong
         `M6107.docx` cùng 14 file khác) thành khoảng trắng (`":  Yêu cầu"`, `";  Quyết định"`) hoặc thay bằng
         bullet Unicode chuẩn (`•`, `▪`), đồng thời ánh xạ ngược về nguyên văn `u_text[s:e]` chứa đúng `\\uf0b7`
         (đảm bảo idempotent và `check_extract` 0 lỗi / 0 cảnh báo OCR `nại77`/`2013.79`).
       - Hàng rào âm tính: vẫn từ chối khi bịa chữ, khi bỏ bullet Unicode thường `•` (không phải PUA),
         hoặc khi chèn bullet thay thế ở vị trí không có PUA trong `u_text`.
    2) `trim_extract_selections`:
       - Bảo vệ ít nhất 1 câu thân bài đi sau câu dẫn kết thúc bằng dấu hai chấm (`:`) ở Pass 1-2,
         không cắt sạch thân bài của Văn bản 1 để trơ lại câu dẫn `"... Điều 14 ...:"` cụt đuôi.
       - Nếu bất đắc dĩ Pass 2b-4 buộc phải cắt sạch thân bài sau câu dẫn `:`, tự dọn nốt câu dẫn `:` rỗng.
    3) `step_extract` & `step_label_and_extract`:
       - Với dữ liệu `M6107` (AI bỏ `\\uf0b7`), đạt ngay 1 attempt duy nhất (`trimmed_local=False`, `ocr=[]`).
       - Khi `excerpts` bị từ chối thực sự (do sai chữ không phải PUA) dẫn tới `trimmed_local=True`, pipeline
         truyền thông báo `exc_warnings` vào `retry_message` để lượt sửa tiếp theo khắc phục.
    """
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.units import (
        assemble_extract,
        compute_budget,
        ensure_excerpt_terminal_punctuation,
        find_extract_ocr_glued_noise,
        normalize_excerpts,
        normalize_selections,
        trim_extract_selections,
    )

    cfg = load_config()
    doc1_units = [
        {
            "id": 1,
            "para": 1,
            "text": "\uf0b7 Bồi thường, bồi hoàn thiệt hại do quyết định hành chính, hành vi hành chính trái pháp luật của mình gây ra theo quy định của pháp luật về trách nhiệm bồi thường của Nhà nước.",
            "words": 36,
        },
        {
            "id": 2,
            "para": 1,
            "text": (
                "3. Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013 "
                "quy định thành các điều luật riêng quy định về quyền và nghĩa vụ của người giải quyết khiếu nại trong các lần giải quyết "
                "cũng như quy định về trách nhiệm của người giải quyết khiếu nại trong một số tình huống cụ thể. "
                "a) Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại lần đầu:"
            ),
            "words": 82,
        },
        {
            "id": 3,
            "para": 2,
            "text": "Quyền và nghĩa vụ người giải quyết khiếu nại lần đầu được quy định tại Điều 14 Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013, cụ thể như sau:",
            "words": 32,
        },
        {
            "id": 4,
            "para": 3,
            "text": (
                "- Người giải quyết khiếu nại lần đầu có các quyền sau đây: \uf0b7 Yêu cầu người khiếu nại, cơ quan, tổ chức, cá nhân có liên quan "
                "cung cấp thông tin, tài liệu, chứng cứ trong thời hạn 07 ngày, kể từ ngày có yêu cầu để làm cơ sở giải quyết khiếu nại; "
                "\uf0b7 Quyết định áp dụng, hủy bỏ biện pháp khẩn cấp theo quy định tại Điều 35 của Luật khiếu nại77 năm 2011 sửa đổi, bổ sung năm 2013."
            ),
            "words": 81,
        },
        {
            "id": 5,
            "para": 3,
            "text": (
                "Theo Điều 35 của Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013, trong quá trình giải quyết khiếu nại, "
                "nếu xét thấy việc thi hành quyết định hành chính bị khiếu nại sẽ gây hậu quả khó khắc phục, thì người giải quyết khiếu nại "
                "phải ra quyết định tạm đình chỉ việc thi hành quyết định đó."
            ),
            "words": 61,
        },
        {"id": 6, "para": 3, "text": "Thời hạn tạm đình chỉ không vượt quá thời gian còn lại của thời hạn giải quyết.", "words": 17},
        {
            "id": 7,
            "para": 3,
            "text": "Quyết định tạm đình chỉ phải được gửi cho người khiếu nại, người bị khiếu nại, người có quyền, nghĩa vụ liên quan và những người có trách nhiệm thi hành khác.",
            "words": 32,
        },
        {"id": 8, "para": 3, "text": "Khi xét thấy lý do của việc tạm đình chỉ không còn thì phải hủy bỏ ngay quyết định tạm đình chỉ đó.", "words": 23},
    ]
    doc2_units = [
        {
            "id": 1,
            "para": 1,
            "text": "b) Quyền, nghĩa vụ của người giải quyết khiếu nại lần hai Quyền, nghĩa vụ của người giải quyết khiếu nại lần hai được quy định tại Điều 15 Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013.",
            "words": 40,
        },
        {
            "id": 2,
            "para": 1,
            "text": (
                "- Người giải quyết khiếu nại lần hai có các quyền sau đây: \uf0b7 Yêu cầu người khiếu nại, người bị khiếu nại, cơ quan, tổ chức, cá nhân có liên quan "
                "cung cấp thông tin, tài liệu, chứng cứ trong thời hạn 07 ngày, kể từ ngày có yêu cầu để làm cơ sở giải quyết khiếu nại. "
                "\uf0b7 Quyết định áp dụng, hủy bỏ biện pháp khẩn cấp theo quy định tại Điều 35 của Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013.79 "
                "\uf0b7 Triệu tập cơ quan, tổ chức, cá nhân có liên quan tham gia đối thoại. \uf0b7 Trưng cầu giám định. "
                "\uf0b7 Tham khảo ý kiến của Hội đồng tư vấn khi xét thấy cần thiết."
            ),
            "words": 118,
        },
        {
            "id": 3,
            "para": 1,
            "text": (
                "- Người giải quyết khiếu nại lần hai có các nghĩa vụ sau đây: \uf0b7 Tiếp nhận, thụ lý, lập hồ sơ vụ việc khiếu nại thuộc thẩm quyền giải quyết; "
                "\uf0b7 Kiểm tra, xác minh nội dung khiếu nại; \uf0b7 Tổ chức đối thoại với người khiếu nại, người bị khiếu nại và cơ quan, tổ chức, cá nhân có liên quan; "
                "\uf0b7 Ra quyết định giải quyết khiếu nại và công bố quyết định giải quyết khiếu nại; "
                "\uf0b7 Cung cấp thông tin, tài liệu liên quan đến nội dung khiếu nại khi người khiếu nại, người bị khiếu nại hoặc Tòa án yêu cầu."
            ),
            "words": 101,
        },
    ]
    total_w = sum(u["words"] for u in doc1_units) + sum(u["words"] for u in doc2_units)
    data = {
        "file": "M99135.docx",
        "kind": "M",
        "query": "",
        "docs": [
            {"n": 1, "row": 1, "words": sum(u["words"] for u in doc1_units), "units": doc1_units},
            {"n": 2, "row": 2, "words": sum(u["words"] for u in doc2_units), "units": doc2_units},
        ],
        "ai_extract": doc2_units[1]["text"] + "\n" + doc2_units[2]["text"],
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }

    # 1. LLM bỏ `\uf0b7` thành dấu cách và thay `\uf0b7` bằng `•` -> khớp nguyên văn về u_text gốc chứa `\uf0b7`
    raw_sels = [
        {
            "doc": 1,
            "ids": [2, 3, 4, 5],
            "excerpts": [
                {"id": 2, "spans": ["3. Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại", "a) Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại lần đầu:"]},
                {"id": 3, "spans": ["Điều 14 Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013", ":"]},
                {
                    "id": 4,
                    "spans": [
                        "- Người giải quyết khiếu nại lần đầu có các quyền sau đây:  Yêu cầu",
                        "cung cấp thông tin, tài liệu, chứng cứ trong thời hạn 07 ngày, kể từ ngày có yêu cầu",
                        "; • Quyết định áp dụng, hủy bỏ biện pháp khẩn cấp theo quy định tại Điều 35",
                        ".",
                    ],
                },
                {
                    "id": 5,
                    "spans": [
                        "Theo Điều 35",
                        ", nếu xét thấy việc thi hành quyết định hành chính bị khiếu nại sẽ gây hậu quả khó khắc phục, thì người giải quyết khiếu nại phải ra quyết định tạm đình chỉ",
                        ".",
                    ],
                },
            ],
        },
        {
            "doc": 2,
            "ids": [1, 2, 3],
            "excerpts": [
                {"id": 1, "spans": ["b) Quyền, nghĩa vụ của người giải quyết khiếu nại lần hai", "được quy định tại Điều 15", "."]},
                {
                    "id": 2,
                    "spans": [
                        "- Người giải quyết khiếu nại lần hai có các quyền sau đây:  Yêu cầu",
                        "cung cấp thông tin, tài liệu, chứng cứ trong thời hạn 07 ngày",
                        ".  Quyết định áp dụng, hủy bỏ biện pháp khẩn cấp theo quy định tại Điều 35",
                        ".",
                        "• Triệu tập",
                        "tham gia đối thoại.  Trưng cầu giám định.  Tham khảo ý kiến của Hội đồng tư vấn khi xét thấy cần thiết.",
                    ],
                },
                {
                    "id": 3,
                    "spans": [
                        "- Người giải quyết khiếu nại lần hai có các nghĩa vụ sau đây:  Tiếp nhận, thụ lý, lập hồ sơ",
                        ";  Kiểm tra, xác minh nội dung khiếu nại;  Tổ chức đối thoại",
                        ";  Ra quyết định",
                        "và công bố quyết định giải quyết khiếu nại;  Cung cấp thông tin, tài liệu",
                        "khi người khiếu nại, người bị khiếu nại hoặc Tòa án yêu cầu.",
                    ],
                },
            ],
        },
    ]
    sel_map, id_err = normalize_selections(data, raw_sels)
    assert id_err == []
    exc_map, warns = normalize_excerpts(data, raw_sels)
    assert warns == [], f"Unexpected excerpt rejection on PUA bullets: {warns}"
    assert "\uf0b7 Yêu cầu" in exc_map[1][4][0]
    assert "\uf0b7 Quyết định" in exc_map[1][4][2]
    assert "\uf0b7 Triệu tập" in exc_map[2][2][4]
    assert "\uf0b7 Trưng cầu giám định. \uf0b7 Tham khảo" in exc_map[2][2][5]

    # Idempotent: normalize_excerpts lần 2 trên clean spans không phát cảnh báo và ra y hệt
    exc_map2, warns2 = normalize_excerpts(data, sel_map, excerpts=exc_map)
    assert warns2 == []
    assert exc_map2 == exc_map

    exc_map = ensure_excerpt_terminal_punctuation(data, sel_map, excerpts=exc_map)
    txt, pdw = assemble_extract(data, sel_map, excerpts=exc_map)
    assert pdw[1] > 80 and pdw[2] > 100
    assert "nại77" not in txt and "2013.79" not in txt
    assert find_extract_ocr_glued_noise(data, sel_map, excerpts=exc_map) == []
    res_fast = CheckResult()
    check_extract(data, txt, cfg, res_fast, extract_selections=sel_map, extract_excerpts=exc_map)
    assert not any(i.level in ("error", "warning") for i in res_fast.issues), (
        f"Expected clean fast-path check_extract: {[(i.level, i.code, i.message) for i in res_fast.issues]}"
    )

    # 2. Hàng rào âm tính: không khớp lỏng khi bịa chữ, bỏ bullet thường `•`, hoặc đặt `•` ở chỗ không có PUA
    guard_data = {
        "file": "S99135g.docx",
        "kind": "S",
        "query": "",
        "docs": [{
            "n": 1,
            "row": 1,
            "words": 20,
            "units": [
                {"id": 1, "para": 1, "text": "Mục một: \uf0b7 Yêu cầu cung cấp thông tin • Kiểm tra hồ sơ.", "words": 12},
            ],
        }],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(20, cfg),
    }
    _, w_invent = normalize_excerpts(guard_data, {1: [1]}, excerpts={1: {1: ["Mục một:  Yêu cầu bịa đặt"]}})
    assert len(w_invent) == 1
    _, w_normal_bullet = normalize_excerpts(guard_data, {1: [1]}, excerpts={1: {1: ["thông tin  Kiểm tra hồ sơ."]}})
    assert len(w_normal_bullet) == 1
    _, w_fake_bullet = normalize_excerpts(guard_data, {1: [1]}, excerpts={1: {1: ["Mục một: • Yêu cầu • cung cấp"]}})
    assert len(w_fake_bullet) == 1

    # 3. trim_extract_selections bảo vệ thân bài sau câu dẫn kết thúc bằng `:`
    sel_over = {1: [2, 3, 4, 5], 2: [1, 2, 3]}
    exc_over = {
        1: {
            2: ["3. Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại", "a) Quyền, nghĩa vụ, trách nhiệm của người giải quyết khiếu nại lần đầu:"],
            3: ["Quyền và nghĩa vụ người giải quyết khiếu nại lần đầu được quy định tại Điều 14 Luật khiếu nại năm 2011 sửa đổi, bổ sung năm 2013", ":"],
        },
        2: {1: ["b) Quyền, nghĩa vụ của người giải quyết khiếu nại lần hai", "."]},
    }
    trimmed, changed = trim_extract_selections(
        data, sel_over, max_words=data["budget"]["extract_max"], target_words=data["budget"]["extract_target_high"], min_words=data["budget"]["extract_min"], excerpts=exc_over
    )
    assert changed is True
    assert 3 in trimmed[1]
    assert any(uid in trimmed[1] for uid in (4, 5)), f"Colon lead [3] left without any body unit: {trimmed}"

    # 4. Pipeline step_extract:
    #    (a) Case PUA bullet đạt ngay trong 1 attempt duy nhất, không trimmed_local, không lỗi OCR
    ws1 = FileWorkspace(tmp_path / "work1", "M99135")
    st1 = {"file": "M99135.docx", "stem": "M99135", "status": "chua_xu_ly", "flags": []}
    renderer = PromptRenderer(cfg.prompts_dir)
    calls_pua = []

    class _ClientPua:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            calls_pua.append(prompt)
            return LLMResult(
                text="",
                data={"selections": raw_sels, "note": "PUA excerpt test"},
                model="mock-pro",
                usage={},
            )

    step_extract(ws1, data, _ClientPua(), renderer, cfg, st1)
    assert len(calls_pua) == 1
    assert st1["extract"]["trimmed_local"] is False
    assert "2013.79" not in st1["extract"]["text"]
    assert st1["extract"]["per_doc_words"]["1"] > 80

    #    (b) Case excerpt sai chữ thật -> fallback trọn câu gây trimmed_local -> truyền exc_warnings vào retry_message
    ws2 = FileWorkspace(tmp_path / "work2", "M99135r")
    st2 = {"file": "M99135r.docx", "stem": "M99135r", "status": "chua_xu_ly", "flags": []}
    prompts_retry = []

    class _ClientRetry:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            prompts_retry.append(prompt)
            if len(prompts_retry) == 1:
                bad_sels = [
                    {
                        "doc": 1,
                        "ids": [2, 3, 4, 5],
                        "excerpts": [
                            {"id": 4, "spans": ["Nội dung sai không tồn tại trong câu gốc"]},
                        ],
                    },
                    {"doc": 2, "ids": [1, 2, 3]},
                ]
                return LLMResult(text="", data={"selections": bad_sels, "note": "bad"}, model="mock-pro", usage={})
            return LLMResult(text="", data={"selections": raw_sels, "note": "fixed"}, model="mock-pro", usage={})

    step_extract(ws2, data, _ClientRetry(), renderer, cfg, st2)
    assert len(prompts_retry) == 2
    assert "excerpts" in prompts_retry[1] and "bị từ chối" in prompts_retry[1]
    assert st2["extract"]["trimmed_local"] is False
    assert st2["extract"]["attempts"] == 2


def test_bug_136_footnote_citation_never_misclassified_as_numbered_section_heading():
    """BUG-136:
    Chú thích cuối trang đánh số (`1. Viện Ngôn ngữ học: Từ điển tiếng Việt, Nxb. Đà Nẵng, 2004, tr. 501.55 ...`,
    `2. Hồ Chí Minh: Toàn tập, Sđd, t.15, tr. 471.`, `1. Xem Lê Quang Đạo...`, hoặc dòng ngay sau thanh `____`)
    KHÔNG bao giờ được nhận nhầm thành đề mục cấu trúc `1.`/`2.` làm `ensure_extract_headings` ép nhét rác
    vào bản trích chọn (`M6095.docx` cùng 7 file khác); đồng thời giữ nguyên nhận diện đề mục thật như
    `2. Phải gắn liền công tác tư tưởng với công tác tổ chức, không xem nhẹ mặt nào.` (`M6104`).
    """
    from tomtat.config import load_config
    from tomtat.units import (
        compute_budget,
        detect_doc_numbered_sequences,
        detect_doc_section_headings,
        ensure_extract_headings,
    )

    cfg = load_config()
    units_m6095 = [
        {"id": 5, "para": 5, "text": "1. Quan niệm về khiếu nại hành chính Thuật ngữ “khiếu nại” trong xã hội được hiểu theo nghĩa rất rộng.", "words": 21},
        {"id": 6, "para": 5, "text": "Theo Từ điển tiếng Việt, khiếu nại là đề nghị cơ quan có thẩm quyền xét một việc làm.", "words": 19},
        {"id": 7, "para": 5, "text": "Trong một kết quả nghiên cứu của Thanh tra Nhà nước, thuật ngữ được giải thích là: “việc cá nhân... ____________", "words": 23},
        {"id": 8, "para": 6, "text": "1. Viện Ngôn ngữ học: Từ điển tiếng Việt, Nxb. Đà Nẵng, 2004, tr. 501.55 quyền, lợi ích chính đáng của họ và đòi bồi thường”1.", "words": 26},
        {"id": 9, "para": 6, "text": "Khiếu nại hành chính được hiểu là khiếu nại phát sinh trong lĩnh vực quản lý hành chính nhà nước.", "words": 20},
        {"id": 10, "para": 6, "text": "Khiếu nại hành chính là việc cơ quan, tổ chức, cá nhân đề nghị xem xét lại quyết định hành chính.", "words": 20},
        {"id": 11, "para": 6, "text": "Bản chất của khiếu nại là sự tranh chấp về quyền và nghĩa vụ giữa chủ thể quản lý với đối tượng chịu sự quản lý.", "words": 26},
        {"id": 12, "para": 6, "text": "2. Thẩm quyền giải quyết khiếu nại hành chính Năm 2010, Quốc hội đã ban hành Luật tố tụng hành chính2.", "words": 21},
        {"id": 13, "para": 6, "text": "Sau đó, năm 2011, Quốc hội ban hành Luật khiếu nại.", "words": 11},
        {"id": 14, "para": 6, "text": "Cơ chế mới mở rộng điều kiện thực hiện quyền khiếu nại, ____________", "words": 14},
        {"id": 15, "para": 7, "text": "1. Trung tâm Nghiên cứu khoa học - Thông tin Thanh tra: Thông tin khoa học, số 3-2000.", "words": 17},
        {"id": 16, "para": 7, "text": "2. Xem Hồ Chí Minh: Toàn tập, Sđd, t.15, tr. 471.", "words": 11},
    ]
    h_ids, parent_map, desc_map = detect_doc_section_headings(units_m6095)
    assert h_ids == {5, 12}, f"Expected real headings {{5, 12}}, got {h_ids}"
    assert 8 not in h_ids and 15 not in h_ids and 16 not in h_ids
    assert parent_map[10] == [5] and parent_map[11] == [5]
    assert parent_map[13] == [12]
    assert 10 in desc_map[5]

    data = {
        "file": "M99136.docx",
        "kind": "M",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": sum(u["words"] for u in units_m6095), "units": units_m6095}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(sum(u["words"] for u in units_m6095), cfg),
    }
    # Khi chọn [5, 10, 11], tuyệt đối KHÔNG ép nhét chú thích [8] vào bản trích chọn
    sel_clean, added = ensure_extract_headings(data, {1: [5, 10, 11]})
    assert sel_clean == {1: [5, 10, 11]} and added is False
    # Khi chỉ chọn [10, 11], tự bổ sung đúng đề mục thật [5] chứ không phải chú thích [8]
    sel_auto, added2 = ensure_extract_headings(data, {1: [10, 11]})
    assert sel_auto == {1: [5, 10, 11]} and added2 is True

    # Hàng rào âm tính: đề mục thật có chữ 'xem' giữa câu ('không xem nhẹ') vẫn phải được nhận diện đúng
    units_real = [
        {"id": 1, "para": 1, "text": "1. Phải giữ vững nguyên tắc lãnh đạo của Đảng trong công tác tuyên huấn.", "words": 15},
        {"id": 2, "para": 1, "text": "Đây là yêu cầu hàng đầu xuyên suốt các thời kỳ cách mạng.", "words": 13},
        {"id": 3, "para": 2, "text": "2. Phải gắn liền công tác tư tưởng với công tác tổ chức, không xem nhẹ mặt nào.", "words": 18},
        {"id": 4, "para": 2, "text": "Hai mặt này hỗ trợ và củng cố lẫn nhau trong thực tiễn.", "words": 13},
    ]
    seqs = detect_doc_numbered_sequences(units_real)
    assert len(seqs) == 1 and [it["uid"] for it in seqs[0]] == [1, 3]
    h_real, _, _ = detect_doc_section_headings(units_real)
    assert h_real == {1, 3}


def test_bug_137_titlecase_ocr_header_word_boundary_detector_and_no_detached_punct_mark(tmp_path):
    """BUG-137:
    1) `is_word_boundary_at` (Python) & `isWordBoundaryAt` / `snapRangeToWordBoundaries` (JS `excerpt.js`):
       - Đồng bộ toán học 100% nhánh 3b: chấp nhận ranh giới từ giữa chữ thường và từ Title-Case tiếng Việt
         dính liền (vd. `sự|Chương 2: NGHIÊN CỨU...`, `cụ|Chương 2...`, `mối|Chương 1...`, `la|Chuong 2:`,
         `ở|Chương 1:`), giúp người dùng bôi đen dừng đúng chữ `"sự"` không kéo sang `"Chương"`, và
         `normalize_excerpts` + `check_extract` (fast + slow-path) chấp nhận 100% nguyên văn.
       - Hàng rào âm tính: tuyệt đối không tách học vị/thương hiệu ASCII CamelCase (`ThS`, `iPhone`, `MacBook`,
         `macOS`, `YouTube`, `JavaScript`, `McCain`) hay lỗi OCR viết hoa 1 chữ giữa âm tiết (`hỢp`, `đỘng`, `sỢ`, `vỊ`).
    2) `find_ocr_glued_noise` nhóm 7:
       - Phát hiện tiêu đề đầu trang sách in dạng cấu trúc (`Chương 2: NGHIÊN CỨU NHỮNG VẤN ĐỀ LÝ LUẬN...`,
         `sựChương 2: ...`, `lập pháp;Chương 1: ĐÁNH GIÁ...`, `răn đe. Chương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...`)
         và cụm >= 4 từ IN HOA kết thúc `...`/`…` (`TĂNG CƯỜNG CÔNG TÁC XÂY DỰNG ĐẢNG...`, `NÂNG CAO TÍNH LÝ LUẬN...`)
         cả khi dính liền từ lẫn sau khoảng trắng/dấu câu; KHÔNG báo nhầm tiêu đề Chương thật không dính chữ và không `...`.
    3) `ensure_excerpt_terminal_punctuation` & `annotated_source_text` (`_annotate_partial_unit`):
       - Không móc dấu `.` từ dấu ba chấm `...` của tiêu đề đầu trang bị ngắt câu (`... NGHIÊN CỨU NHỮNG VẤN ĐỀ LÝ LUẬN...`).
       - Không bọc riêng span thuần dấu câu đứng tách rời sau phần bỏ qua thành `【.】` gây báo lỗi giả cho G-Eval,
         trong khi `extract.text` vẫn giữ nguyên dấu chấm ghép sát qua `join_excerpt_spans`.
    4) `step_label_and_extract` tự kích hoạt lượt sửa trích chọn khi phát hiện nhiễu tiêu đề đầu trang nhóm 7,
       và prompt `prompts/{extract,label_extract,judge}.md` + `SKILL.md` cập nhật đồng bộ (giữ doc-first LCP < 250).
    """
    import shutil
    import subprocess
    from tomtat.checks import CheckResult, check_extract
    from tomtat.config import load_config
    from tomtat.llm import LLMResult
    from tomtat.pipeline import step_label_and_extract
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace
    from tomtat.textutil import find_ocr_glued_noise, is_word_boundary_at
    from tomtat.units import (
        annotated_source_text,
        assemble_extract,
        compute_budget,
        ensure_excerpt_terminal_punctuation,
        find_extract_ocr_glued_noise,
        normalize_excerpts,
        normalize_selections,
    )

    cfg = load_config()
    u4_text = (
        "Nhận thức về quan hệ giữa phát triển lực lượng sản xuất và quan hệ sản xuất cũng đã có những đổi mới quan trọng: "
        "trong Cương lĩnh của Đảng nêu rõ phương hướng: “Phù hợp với sựChương 2: NGHIÊN CỨU NHỮNG VẤN ĐỀ LÝ LUẬN..."
    )
    u6_text = (
        "phát triển của lực lượng sản xuất, thiết lập từng bước quan hệ sản xuất xã hội chủ nghĩa từ thấp đến cao "
        "với sự đa dạng về hình thức sở hữu”1."
    )
    u9_text = (
        "Đại hội XI, XII đã nhấn mạnh về việc vận dụng quy luật quan hệ sản xuất phù hợp với trình độ lực lượng sản xuất "
        "trong điều kiện mới, với phương châm đồng thời vừa tiếp tục đẩy mạnh hoàn thiện thể chế kinh tế vừa đổi mới mô hình tăng trưởng4."
    )

    # 1. Python is_word_boundary_at: positive & negative guards
    for sample, idx in [
        (u4_text, u4_text.index("Chương")),
        ("xác định các tiêu chí cụChương 2: NGHIÊN CỨU NHỮNG VẤN ĐỀ LÝ LUẬN...", len("xác định các tiêu chí cụ")),
        ("giải quyết tốt 8 mốiChương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...", len("giải quyết tốt 8 mối")),
        ("ởChương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...", 1),
        ("Cương lĩnh của ĐảngChương 2: NGHIÊN CỨU NHỮNG VẤN ĐỀ...", len("Cương lĩnh của Đảng")),
        ("tại Việt NamChương 1: ĐÁNH GIÁ KHÁI QUÁT...", len("tại Việt Nam")),
        ("Từ năm 2011Chương 1: ĐÁNH GIÁ KHÁI QUÁT...", len("Từ năm 2011")),
        ("laChuong 2: ABC", 2),
        ("đi đầu trongTĂNG CƯỜNG CÔNG TÁC...", len("đi đầu trong")),
        ("tháng 5 năm 2021MỘT SỐ VẤN ĐỀ LÝ LUẬN...", len("tháng 5 năm 2021")),
        ("150đã yêu mến", 3),
        ("213chúng.", 3),
    ]:
        assert is_word_boundary_at(sample, idx) is True, f"Expected boundary at {idx} in {sample!r}"

    for neg_sample, idx in [
        ("ThS", 2),
        ("iPhone", 1),
        ("MacBook", 3),
        ("macOS", 3),
        ("JavaScript", 4),
        ("YouTube", 3),
        ("McCain", 2),
        ("PowerPoint", 5),
        ("#ViệtNam", 5),
        ("@ViệtNam", 5),
        ("hỢp", 1),
        ("đỘng", 1),
        ("sỢ", 1),
        ("vỊ", 1),
        ("quỐc", 2),
        ("giÁo", 2),
    ]:
        assert is_word_boundary_at(neg_sample, idx) is False, f"Unexpected split at {idx} in {neg_sample!r}"

    # 2. Đồng bộ 100% với JS excerpt.js (nếu có node)
    node_bin = shutil.which("node")
    if node_bin:
        excerpt_js = (PROJECT_ROOT / "src/tomtat/web/static/modules/editor/excerpt.js").read_text(encoding="utf-8")
        slice_js = excerpt_js[
            excerpt_js.index("const WORD_CHAR_RE"):excerpt_js.index("export function buildRangesHighlightHtml")
        ]
        mod_js = tmp_path / "excerpt_137.mjs"
        mod_js.write_text(
            slice_js.replace("export ", "")
            + "\nexport { isWordBoundaryAt, snapRangeToWordBoundaries };\n",
            encoding="utf-8",
        )
        driver = tmp_path / "run_137.mjs"
        driver.write_text(
            f"""
import {{ isWordBoundaryAt, snapRangeToWordBoundaries }} from {mod_js.as_uri()!r};
const u4 = {u4_text!r};
const endSu = u4.indexOf("Chương");
const sn = snapRangeToWordBoundaries(u4, 0, endSu);
if (!u4.slice(sn.start, sn.end).endsWith("Phù hợp với sự")) {{
  throw new Error("JS snap stretched: " + u4.slice(sn.start, sn.end));
}}
const pos = [
  ["sựChương 2: ABC", 2],
  ["cụChương 2: ABC", 2],
  ["ởChương 1: ABC", 1],
  ["ĐảngChương 2: ABC", 4],
  ["NamChương 1: ABC", 3],
  ["2011Chương 1: ABC", 4],
  ["laChuong 2: ABC", 2],
  ["2021MỘT SỐ VẤN ĐỀ...", 4],
];
for (const [s, i] of pos) if (!isWordBoundaryAt(s, i)) throw new Error("JS pos failed: " + s);
const neg = [
  ["ThS", 2], ["iPhone", 1], ["MacBook", 3], ["macOS", 3], ["JavaScript", 4],
  ["YouTube", 3], ["McCain", 2], ["PowerPoint", 5], ["#ViệtNam", 5], ["@ViệtNam", 5],
  ["hỢp", 1], ["đỘng", 1], ["sỢ", 1], ["vỊ", 1], ["quỐc", 2], ["giÁo", 2],
];
for (const [s, i] of neg) if (isWordBoundaryAt(s, i)) throw new Error("JS neg failed: " + s);
""",
            encoding="utf-8",
        )
        proc = subprocess.run([node_bin, str(driver)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"JS sync failed: {proc.stdout}\n{proc.stderr}"

    # 3. find_ocr_glued_noise nhóm 7 & nhóm 1b + negative guards (chống báo nhầm dải Unicode `À-Ỹ`)
    assert find_ocr_glued_noise(u4_text)
    assert find_ocr_glued_noise("từ giai đoạn lập pháp;Chương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...")
    assert find_ocr_glued_noise("chế tài xử lý chưa đủ sức răn đe. Chương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...")
    assert find_ocr_glued_noise("Từ năm 2011Chương 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...")
    assert find_ocr_glued_noise("CHƯƠNG 1: ĐÁNH GIÁ KHÁI QUÁT NHỮNG VẤN ĐỀ...")
    assert find_ocr_glued_noise("tr. 22-23. TĂNG CƯỜNG CÔNG TÁC XÂY DỰNG ĐẢNG TRONG CÔNG AN NHÂN DÂN...")
    assert find_ocr_glued_noise("đến nay. NÂNG CAO TÍNH LÝ LUẬN, TÍNH CHIẾN ĐẤU, LÀM THẤT BẠI...")
    assert find_ocr_glued_noise("tháng 5 năm 2021MỘT SỐ VẤN ĐỀ LÝ LUẬN VÀ THỰC TIỄN PHÁT TRIỂN...")
    assert find_ocr_glued_noise("Hồ Chí Minh 150đã yêu mến nhân dân.")
    assert find_ocr_glued_noise("chiến thắng 213chúng.")
    # Negative guards: tiêu đề Chương thật, tiêu đề chữ thường/Title-case có '...', và đơn vị đo đếm -> KHÔNG báo nhầm
    assert find_ocr_glued_noise("Chương 2: CÔNG TÁC XÂY DỰNG ĐẢNG TRONG CÔNG AN NHÂN DÂN") == []
    assert find_ocr_glued_noise("Chương 2: Đề tài nghiên cứu những vấn đề lý luận...") == []
    assert find_ocr_glued_noise("Chương 2: Sự độ ồn và môi trường...") == []
    assert find_ocr_glued_noise("Đầu tư 50tỷ và 100triệu trong 30phút qua 20năm.") == []

    # 4. normalize_excerpts + ensure_excerpt_terminal_punctuation + annotated_source_text + check_extract (fast + slow)
    units = [
        {"id": 1, "para": 1, "text": u4_text, "words": len(u4_text.split())},
        {"id": 2, "para": 2, "text": "109", "words": 1},
        {"id": 3, "para": 3, "text": u6_text, "words": len(u6_text.split())},
        {"id": 4, "para": 3, "text": u9_text, "words": len(u9_text.split())},
        {
            "id": 5,
            "para": 3,
            "text": "Nhận thức về thể chế hợp tác xã nói chung, nhất là trong nông nghiệp ở nước ta trong 10 năm trở lại đây đã có những đổi mới quan trọng góp phần thúc đẩy kinh tế nông thôn phát triển bền vững và hội nhập sâu rộng với thị trường quốc tế trong bối cảnh mới hiện nay và giai đoạn tiếp theo của quá trình công nghiệp hóa hiện đại hóa đất nước.",
            "words": 73,
        },
        {
            "id": 6,
            "para": 3,
            "text": "Hạn chế lớn về nhận thức thể hiện trong nội dung Văn kiện Đại hội XII là chưa đề cập tới những nhân tố mới trong mỗi yếu tố cấu thành của lực lượng sản xuất và quan hệ sản xuất trong điều kiện Cách mạng công nghiệp lần thứ tư và sự hình thành nền kinh tế số với nhiều thách thức đan xen giữa trong nước và quốc tế thời gian tới.",
            "words": 73,
        },
        {
            "id": 7,
            "para": 3,
            "text": "Chưa nhận thức rõ sự tác động qua lại giữa lực lượng sản xuất và quan hệ sản xuất trong nước trong bối cảnh hội nhập quốc tế với trình độ thường cao hơn cả về lực lượng sản xuất và quan hệ sản xuất so với trong nước nên cần tiếp tục nghiên cứu làm rõ đầy đủ hơn nội hàm lý luận trong thời gian tới cho phù hợp thực tiễn.",
            "words": 72,
        },
    ]
    total_w = sum(u["words"] for u in units)
    data = {
        "file": "S99137.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total_w, "units": units}],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }
    raw_sels = [{
        "doc": 1,
        "ids": [1, 3, 4],
        "excerpts": [
            {"id": 1, "spans": [u4_text[:u4_text.index("Chương")]]},
            {"id": 3, "spans": [u6_text[:-2], "."]},
            {"id": 4, "spans": ["Đại hội XI, XII đã nhấn mạnh về việc vận dụng quy luật quan hệ sản xuất phù hợp với trình độ lực lượng sản xuất trong điều kiện mới", "."]},
        ],
    }]
    sel, id_err = normalize_selections(data, raw_sels)
    assert id_err == []
    exc, warns = normalize_excerpts(data, raw_sels)
    assert warns == []
    exc = ensure_excerpt_terminal_punctuation(data, sel, excerpts=exc)
    # Câu [1] bị ngắt trang bởi `... NGHIÊN CỨU...` (kết thúc `...`) -> TUYỆT ĐỐI không tự móc dấu `.` gắn sau chữ `sự`!
    assert exc[1][1] == [u4_text[:u4_text.index("Chương")]]
    txt, _ = assemble_extract(data, sel, excerpts=exc)
    assert "Chương 2" not in txt
    assert "Phù hợp với sự." not in txt
    assert "hình thức sở hữu”." in txt
    assert "trong điều kiện mới." in txt
    assert find_extract_ocr_glued_noise(data, sel, excerpts=exc) == []

    # annotated_source_text: không còn `【.】` đứng tách rời sau đoạn không chọn hay số chú thích
    ann = annotated_source_text(data, sel, extract_text=txt, excerpts=exc)
    assert "【.】" not in ann
    assert "hình thức sở hữu”】1." in ann
    assert "trong điều kiện mới】" in ann

    # check_extract pass sạch cả fast-path lẫn slow-path
    res_fast = CheckResult()
    check_extract(data, txt, cfg, res_fast, extract_selections=sel, extract_excerpts=exc)
    assert not any(i.level in ("error", "warning") for i in res_fast.issues), [(i.level, i.code, i.message) for i in res_fast.issues]
    res_slow = CheckResult()
    check_extract(data, txt, cfg, res_slow)
    assert not any(i.level in ("error", "warning") for i in res_slow.issues), [(i.level, i.code, i.message) for i in res_slow.issues]

    # 5. Pipeline auto-repair khi lần 1 dính `sựChương 2: NGHIÊN CỨU...`
    ws = FileWorkspace(tmp_path / "work", "S99137")
    st = {"file": "S99137.docx", "stem": "S99137", "status": "chua_xu_ly", "flags": []}
    renderer = PromptRenderer(cfg.prompts_dir)
    seen_prompts = []

    class _Client137:
        def generate_json(self, step, system, prompt, schema, **kwargs):
            seen_prompts.append((step, prompt))
            if step == "label_extract":
                return LLMResult(
                    text="",
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                        "selections": [{"doc": 1, "ids": [1, 3, 4]}],
                        "note": "first noisy",
                    },
                    model="mock-pro",
                    usage={},
                )
            return LLMResult(
                text="",
                data={"selections": raw_sels, "note": "repaired clean"},
                model="mock-pro",
                usage={},
            )

    step_label_and_extract(ws, data, _Client137(), renderer, cfg, st)
    assert len(seen_prompts) == 2 and seen_prompts[1][0] == "extract"
    assert "sựChương 2" in seen_prompts[1][1]
    assert "Chương 2" not in st["extract"]["text"]

    # 6. Prompt & SKILL contract
    for rel in ("prompts/extract.md", "prompts/label_extract.md", ".agents/skills/tomtat-batch/SKILL.md"):
        assert "sựChương 2" in (PROJECT_ROOT / rel).read_text(encoding="utf-8")
    assert "【...】" in (PROJECT_ROOT / "prompts/judge.md").read_text(encoding="utf-8")
    assert "dấu chấm kết câu" in (PROJECT_ROOT / "prompts/judge.md").read_text(encoding="utf-8")


def test_bug_148_style_classification_rules_for_pv_interview_colloquial_science_and_chain_posts():
    """BUG-148:
    Khóa 3 ranh giới phân loại phong cách dễ nhầm phát hiện khi review lô sức khỏe/đời sống:
    1) Bài phỏng vấn báo chí trực tiếp (`PV:` hỏi – chuyên gia trả lời đăng báo, kể cả giải đáp kiến thức
       y tế/khoa học như S102203) -> `báo chí - công luận`; tách bạch với bài phổ cập kiến thức trên báo
       mạng không gắn sự kiện thời sự / ca bệnh cụ thể / phỏng vấn PV -> `khoa học`.
    2) Bài phổ cập kiến thức y học/sinh học/dinh dưỡng/kỹ thuật chuyên môn có hệ thống (như HGH/NREM/
       circadian rhythm ở S101960, cơ chế & kỹ thuật máy massage ở S102111) dù viết giọng khẩu ngữ mạng
       xã hội, xưng hô cá nhân hay viết tắt (`kg`, `BN`) -> vẫn gán `khoa học`, không gán `sinh hoạt hằng ngày`.
    3) Chuỗi tin nhắn lan truyền (`Copy fb`, kêu gọi gửi cho 10 người) hoặc mẹo/chuyện truyền miệng nguồn
       ẩn danh ("một bác sĩ nói..."), thiếu thuật ngữ & cơ chế khoa học (như S102297) -> `sinh hoạt hằng ngày`.
    4) Bảo toàn bất biến doc-first (`LCP < 250`) cho cả `prompts/label.md` và `prompts/label_extract.md`.
    """
    from tomtat.prompts import PromptRenderer

    required_label_phrases = (
        "PV:",
        "phỏng vấn báo chí",
        "khoa học vs sinh hoạt hằng ngày",
        "HGH",
        "NREM",
        "circadian rhythm",
        "máy massage",
        "Copy fb",
        "gửi cho 10 người",
        "một bác sĩ nói",
    )
    for rel in ("prompts/label.md", "prompts/label_extract.md"):
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        for phrase in required_label_phrases:
            assert phrase in txt, f"{rel} thiếu quy tắc phân biệt phong cách BUG-148 ('{phrase}')"

    distill_txt = (PROJECT_ROOT / "prompts/distill_rules.md").read_text(encoding="utf-8")
    for phrase in ("PV:", "báo chí - công luận", "Copy fb", "sinh hoạt hằng ngày", "giọng khẩu ngữ"):
        assert phrase in distill_txt, f"prompts/distill_rules.md thiếu guard BUG-148 ('{phrase}')"

    skill_txt = (PROJECT_ROOT / ".agents/skills/tomtat-batch/SKILL.md").read_text(encoding="utf-8")
    for phrase in ("PV:", "HGH", "máy massage", "Copy fb", "gửi tiếp cho 10 người"):
        assert phrase in skill_txt, f".agents/skills/tomtat-batch/SKILL.md thiếu quy tắc BUG-148 ('{phrase}')"

    # Kiểm tra bất biến doc-first (LCP < 250) khi render label.md và label_extract.md
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    docs_mock = [{"n": 1, "words": 120}]
    budget_mock = {
        "total_words": 120,
        "extract_min": 12,
        "extract_max": 60,
        "extract_target_low": 24,
        "extract_target_high": 54,
        "extract_target_mid": 40,
        "target_low_pct": 20,
        "target_high_pct": 45,
        "target_mid_pct": 33,
    }

    def _lcp_len(a: str, b: str) -> int:
        n = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            n += 1
        return n

    doc_a = "Bài phỏng vấn PV với Phó Giáo sư về nước đun sôi để nguội đăng trên báo mạng."
    doc_b = "Bài phổ cập cơ chế tiết hormone tăng trưởng HGH trong giấc ngủ sâu NREM của trẻ em."
    lb_a = renderer.render("label.md", docs=docs_mock, source_text=doc_a, learned_label_memory="", user_note="")
    lb_b = renderer.render("label.md", docs=docs_mock, source_text=doc_b, learned_label_memory="", user_note="")
    assert _lcp_len(lb_a, lb_b) < 250

    le_a = renderer.render(
        "label_extract.md",
        docs=docs_mock,
        units_listing=f"[1] {doc_a}",
        query="",
        budget=budget_mock,
        learned_label_memory="",
        user_note="",
    )
    le_b = renderer.render(
        "label_extract.md",
        docs=docs_mock,
        units_listing=f"[1] {doc_b}",
        query="",
        budget=budget_mock,
        learned_label_memory="",
        user_note="",
    )
    assert _lcp_len(le_a, le_b) < 250










