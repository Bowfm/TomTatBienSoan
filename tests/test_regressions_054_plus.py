"""Bộ kiểm thử hồi quy phần 2 (BUG-054 trở đi) — tách khỏi test_regressions.py để giữ mỗi file gọn dưới 512 KB."""
from __future__ import annotations

from tomtat.config import PROJECT_ROOT, load_config


def _setup_version_test_env(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: None)
    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    inp.write_bytes((cfg.root / "samples" / "M54629.docx").read_bytes())
    return cfg, inp


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-054: Xác nhận file nghi hủy là 'valid' nhưng vẫn còn [CẢNH BÁO HỦY BÀI]
#          và hộp lưu ý trong khung Chỉ số & Kiểm tra cơ học / danh sách / duyệt xuất
# ═══════════════════════════════════════════════════════════════════════════════

def test_bug_054_confirmed_valid_suspicious_file_clears_warning_across_checks_api_and_ui(
    tmp_path, make_docx
):
    """BUG-054:
    1) Khi suspicious_decision != 'valid': run_checks, /api/file/<stem>, /check, /assemble,
       /api/files phải giữ cảnh báo `suspicious_file` ([CẢNH BÁO HỦY BÀI]).
    2) Sau khi người duyệt xác nhận 'valid' (/api/file/<stem>/suspicious-decision):
       - Không còn issue `suspicious_file` / `[CẢNH BÁO HỦY BÀI]` trong state.checks,
         /api/file/<stem>, /check, /assemble, /save, /rerun và /api/files (n_warnings không tính nó).
       - approve_and_export(..., confirmed_warnings=False) KHÔNG hỏi xác nhận cảnh báo oan
         chỉ vì `[CẢNH BÁO HỦY BÀI]`.
       - collect_rows (/api/files) tự lọc cả state.json cũ trên đĩa vốn có checks cũ chứa suspicious_file.
    3) Đặt lại quyết định về '' -> cảnh báo `suspicious_file` xuất hiện trở lại.
    4) Frontend `renderChecks` (editor.js) không hiển thị banner hay dòng `[CẢNH BÁO HỦY BÀI]`
       khi `suspicious_decision === 'valid'`.
    """
    import shutil
    import subprocess
    from tomtat.checks import run_checks
    from tomtat.services import FileService
    from tomtat.state import FileWorkspace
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    # Tạo file nghi hủy (URL dump >= 5 link) đủ dài để tạo bản nháp hoàn toàn sạch lỗi & cảnh báo khác
    topics = [
        "chính sách giáo dục đại học năm 2026 tập trung nâng cao chuẩn đầu ra sinh viên",
        "hệ thống phòng thí nghiệm trọng điểm quốc gia được đầu tư thiết bị đo đạc hiện đại",
        "chương trình học bổng nghiên cứu sinh khuyến khích công bố quốc tế chất lượng cao",
        "mạng lưới hợp tác doanh nghiệp hỗ trợ thực tập kỹ thuật cho kỹ sư trẻ ra trường",
        "thư viện số liên thông giúp giảng viên truy cập tài liệu chuyên ngành thuận tiện",
        "quỹ phát triển khoa học công nghệ ưu tiên dự án ứng dụng nông nghiệp thông minh",
        "hội đồng kiểm định độc lập đánh giá minh bạch năng lực đào tạo từng học viện",
        "trung tâm khởi nghiệp đổi mới sáng tạo kết nối cố vấn chuyên môn với nhóm tác giả",
    ]
    sents = [
        f"Báo cáo chuyên đề về {t} được lưu trữ đầy đủ tại https://example.org/doc/{i} cho bạn đọc tra cứu."
        for i, t in enumerate(topics, start=1)
    ]
    inp = make_docx(
        tmp_path / "input" / "S87115.docx",
        ["", " ".join(sents), "AI ext", "AI abs"],
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()
    svc = FileService(cfg)
    ws, _, units = svc.inspect_file(inp, force=True)

    # 1. Trước khi xác nhận hợp lệ -> run_checks & GET /api/file phải có cảnh báo suspicious_file
    chk_pending = run_checks(units, "", "", "", cfg)
    assert any(i.code == "suspicious_file" for i in chk_pending.warnings)

    d_before = tc.get("/api/file/S87115").get_json()
    assert d_before["state"]["is_suspicious"] is True
    assert d_before["state"]["suspicious_decision"] == ""
    assert any(i["code"] == "suspicious_file" for i in d_before["state"]["checks"]["issues"])

    # 2. Xác nhận hợp lệ ('valid') -> cảnh báo suspicious_file phải biến mất hoàn toàn ở mọi endpoint
    r_val = tc.post("/api/file/S87115/suspicious-decision", json={"decision": "valid"})
    assert r_val.status_code == 200
    val_body = r_val.get_json()
    assert val_body["state"]["is_suspicious"] is True
    assert val_body["state"]["suspicious_decision"] == "valid"
    assert not any(i["code"] == "suspicious_file" for i in val_body["state"]["checks"]["issues"])

    # /api/file/<stem>, /check, /assemble, /save đều không sinh lại cảnh báo suspicious_file
    d_after = tc.get("/api/file/S87115").get_json()
    assert not any(i["code"] == "suspicious_file" for i in d_after["state"]["checks"]["issues"])

    ext_ids = {"1": [1, 2, 3]}
    r_asm = tc.post(
        "/api/file/S87115/assemble",
        json={"selections": ext_ids, "style": "báo chí - công luận", "abstract": ""},
    ).get_json()
    assert not any(i["code"] == "suspicious_file" for i in r_asm["checks"]["issues"])

    # Tạo bản biên soạn đạt chuẩn (không lỗi, không cảnh báo nào khác)
    ext_txt = r_asm["extract"]
    abs_txt = (
        "Báo cáo chuyên đề tổng hợp định hướng nâng cao chuẩn đầu ra giáo dục đại học năm 2026, "
        "đầu tư thiết bị đo đạc phòng thí nghiệm trọng điểm quốc gia và mở rộng học bổng nghiên cứu sinh "
        "khuyến khích công bố quốc tế chất lượng cao."
    )
    r_chk = tc.post(
        "/api/file/S87115/check",
        json={"style": "báo chí - công luận", "extract": ext_txt, "abstract": abs_txt},
    ).get_json()
    assert not any(i["code"] == "suspicious_file" for i in r_chk["checks"]["issues"])
    assert r_chk["checks"]["n_warnings"] == 0
    assert r_chk["checks"]["ok"] is True

    r_save = tc.post(
        "/api/file/S87115/save",
        json={
            "style": "báo chí - công luận",
            "extract": ext_txt,
            "abstract": abs_txt,
            "selections": ext_ids,
            "create_version": True,
        },
    ).get_json()
    assert r_save["ok"] is True
    assert r_save["checks"]["n_warnings"] == 0
    assert not any(i["code"] == "suspicious_file" for i in r_save["checks"]["issues"])

    # /api/files (collect_rows) cũng phải có n_warnings == 0 và không chứa [CẢNH BÁO HỦY BÀI]
    row_valid = next(r for r in tc.get("/api/files").get_json()["files"] if r["file"] == "S87115.docx")
    assert row_valid["n_warnings"] == 0
    assert "[CẢNH BÁO HỦY BÀI]" not in row_valid["warnings"]

    # Duyệt & ghi .docx với confirm_warnings=False phải thành công ngay, KHÔNG hỏi cảnh báo oan
    r_app = tc.post(
        "/api/file/S87115/approve",
        json={
            "style": "báo chí - công luận",
            "extract": ext_txt,
            "abstract": abs_txt,
            "confirm_warnings": False,
        },
    ).get_json()
    assert r_app["ok"] is True
    assert not r_app.get("need_confirm")

    # Giả lập state.json cũ trên đĩa có suspicious_decision='valid' nhưng checks cũ vẫn còn suspicious_file
    st_legacy = ws.load_state()
    st_legacy["checks"] = run_checks(units, "báo chí - công luận", ext_txt, abs_txt, cfg).to_dict()
    assert st_legacy["checks"]["n_warnings"] >= 1
    ws.save_state(st_legacy)
    row_legacy = next(r for r in tc.get("/api/files").get_json()["files"] if r["file"] == "S87115.docx")
    assert row_legacy["n_warnings"] == 0
    assert "[CẢNH BÁO HỦY BÀI]" not in row_legacy["warnings"]

    # 3. Đặt lại quyết định về '' -> cảnh báo suspicious_file xuất hiện trở lại
    r_reset = tc.post("/api/file/S87115/suspicious-decision", json={"decision": ""})
    assert r_reset.status_code == 200
    assert any(i["code"] == "suspicious_file" for i in r_reset.get_json()["state"]["checks"]["issues"])

    # 4. Kiểm tra hành vi renderChecks ở frontend (editor.js) bằng Node
    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

function makeEl(id = "") {{
  const el = {{
    id,
    textContent: "",
    innerHTML: "",
    className: "",
    disabled: false,
    style: {{}},
    children: [],
    appendChild(child) {{ this.children.push(child); }},
  }};
  return el;
}}

const ids = [
  "m-total", "m-ext", "ext-word-inline", "m-compress", "m-abs", "abs-word-inline",
  "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio", "m-edit-cov",
  "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve",
];
const elems = new Map(ids.map((id) => [id, makeEl(id)]));
globalThis.document = {{
  getElementById: (id) => elems.get(id) || null,
  createElement: () => makeEl(),
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ renderChecks }} = await import("{modules_dir}/editor.js");

store.CURRENT_STEM = "S87115";
store.CURRENT_STATE = {{
  stem: "S87115",
  is_suspicious: true,
  suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  suspicious_decision: "valid",
}};

// Trường hợp 1: Đã xác nhận valid + không có lỗi khác (kể cả checks cũ sót suspicious_file)
renderChecks({{
  metrics: {{
    total_words: 100,
    extract_words: 30,
    compress: 0.3,
    abstract_words: 18,
    is_suspicious: true,
    suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  }},
  extract_sentences: [],
  issues: [
    {{ level: "warning", level_vi: "CẢNH BÁO", code: "suspicious_file", message: "[CẢNH BÁO HỦY BÀI] File có độ đa dạng từ vựng quá thấp (13.9%)" }},
  ],
  n_errors: 0,
}});
const listValid = elems.get("issues-list");
assert.equal(listValid.children.length, 0);
assert.ok(listValid.innerHTML.includes("Không có lỗi hay cảnh báo cơ học"));

// Trường hợp 2: Chưa xác nhận ('') -> vẫn hiển thị banner + cảnh báo nghi hủy
store.CURRENT_STATE.suspicious_decision = "";
renderChecks({{
  metrics: {{
    total_words: 100,
    extract_words: 30,
    compress: 0.3,
    abstract_words: 18,
    is_suspicious: true,
    suspicious_reasons: ["File có độ đa dạng từ vựng quá thấp (13.9%)"],
  }},
  extract_sentences: [],
  issues: [
    {{ level: "warning", level_vi: "CẢNH BÁO", code: "suspicious_file", message: "[CẢNH BÁO HỦY BÀI] File có độ đa dạng từ vựng quá thấp (13.9%)" }},
  ],
  n_errors: 0,
}});
const listPending = elems.get("issues-list");
assert.equal(listPending.children.length, 2);
assert.equal(listPending.children[0].className, "alert-suspicious");
assert.ok(listPending.children[1].textContent.includes("[CẢNH BÁO HỦY BÀI]"));
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test thất bại:\n{proc.stderr}\n{proc.stdout}"


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-055: Tối ưu đạt chuẩn ngay lần đầu (tiết kiệm RPD) & thu gọn prompt
# ═══════════════════════════════════════════════════════════════════════════════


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


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-056: Chạy lại AI đơn lẻ gọi lặp GET /api/file/<stem> mỗi 600ms
# ═══════════════════════════════════════════════════════════════════════════════


def test_bug_056_single_rerun_poll_does_not_spam_get_file():
    """BUG-056: Khi chạy lại AI đơn lẻ trên file đang xem (st.active === false),
    handleBatchStatus không được spam GET /api/file/<stem> mỗi 600ms khi bước chưa đổi,
    nhưng vẫn phải tải lại file khi đổi bước hoặc vừa chạy xong."""
    import shutil
    import subprocess

    batch_js = PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js"
    src = batch_js.read_text(encoding="utf-8")

    # Hợp đồng tĩnh: không dùng `wasCurrentRunning ||` trần trong nhánh !st.active
    assert "currentRerunFinished ||\n      wasCurrentRunning ||" not in src
    assert "currentRerunFinished ||\r\n      wasCurrentRunning ||" not in src
    assert "(wasCurrentRunning && !isCurrentRunning) || (wasCurrentBusy && !isCurrentBusy)" in src

    node_exe = shutil.which("node")
    if not node_exe:
        return

    batch_url = batch_js.resolve().as_uri()
    state_url = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "state.js").resolve().as_uri()

    script = f"""
import assert from "node:assert/strict";

// Mock tối thiểu DOM & fetch để chạy thật handleBatchStatus
const fileGetCalls = [];
const listGetCalls = [];
let currentStatusPayload = null;

globalThis.document = {{
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => ({{
    className: "",
    style: {{}},
    dataset: {{}},
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
    appendChild() {{}},
    addEventListener() {{}},
    setAttribute() {{}},
  }}),
}};
globalThis.window = globalThis;
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => {{}};
globalThis.fetch = async (url) => {{
  const u = String(url);
  if (u.startsWith("/api/batch/status")) {{
    return {{ ok: true, status: 200, json: async () => currentStatusPayload || {{}} }};
  }}
  if (u.startsWith("/api/file/")) {{
    fileGetCalls.push(u);
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        state: {{ stem: "S87115", extract: {{ selections: {{}} }}, checks: {{ issues: [] }} }},
        units: {{ docs: [] }},
        versions: [],
      }}),
    }};
  }}
  if (u.startsWith("/api/files")) {{
    listGetCalls.push(u);
    return {{ ok: true, status: 200, json: async () => ({{ files: [] }}) }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

const {{ store }} = await import({state_url!r});
const {{ handleBatchStatus, stopBatchTracking }} = await import({batch_url!r});

store.CURRENT_STEM = "S87115";
store.RUNNING_STEMS = new Set(["S87115"]);
store.RUNNING_STEPS = {{ S87115: "abstract" }};

const runningPayload = (updatedAt, step = "abstract") => ({{
  active: false,
  total: 0,
  done_count: 0,
  err_count: 0,
  stems: [],
  running: [],
  running_steps: {{}},
  running_updated: {{ S87115: updatedAt }},
  rerun_running: ["S87115"],
  rerun_steps: {{ S87115: step }},
  all_running: ["S87115"],
  all_running_steps: {{ S87115: step }},
  queued_reruns: [],
  queued_rerun_stems: [],
  queued_rerun_steps: {{}},
  queued_rerun_positions: {{}},
  stopping_stems: [],
  recent_rerun_results: {{}},
  completed: [],
  cancelled: [],
  skipped_suspicious: [],
  errors: {{}},
  stopped: false,
}});

// Poll 1: nhận mốc updated_at đầu tiên -> cho phép tải 1 lần
currentStatusPayload = runningPayload("2026-11-22T05:43:10", "abstract");
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 1, "Poll đầu khi đổi updated_at phải tải file 1 lần");

// Poll 2, 3, 4: vẫn đang chạy ở cùng mốc updated_at -> TUYỆT ĐỐI KHÔNG spam GET /api/file/S87115
await handleBatchStatus(currentStatusPayload);
await handleBatchStatus(currentStatusPayload);
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 1, "Không được gọi lặp GET /api/file/S87115 khi chưa đổi bước");

// Poll 5: chuyển sang bước judge với updated_at mới -> tải lại đúng 1 lần
currentStatusPayload = runningPayload("2026-11-22T05:43:25", "judge");
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 2, "Khi đổi bước/updated_at phải tải lại file đúng 1 lần");

// Poll 6: giữ nguyên ở judge -> không tải thêm
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 2);

// Poll 7: chạy xong -> phải tải lại đúng 1 lần để cập nhật kết quả cuối
currentStatusPayload = {{
  ...runningPayload("2026-11-22T05:43:30", "judge"),
  running_updated: {{}},
  rerun_running: [],
  rerun_steps: {{}},
  all_running: [],
  all_running_steps: {{}},
}};
await handleBatchStatus(currentStatusPayload);
assert.equal(fileGetCalls.length, 3, "Khi file chạy xong phải tải lại kết quả cuối");

stopBatchTracking();
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"Node test BUG-056 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-057: Nút "Chạy lại từ bước..." (from_extract / from_abstract)
#          và báo rõ lý do khi judge.only_if_checks_ok bỏ qua G-Eval
# ═══════════════════════════════════════════════════════════════════════════════


def test_bug_057_rerun_from_extract_and_from_abstract_chains_to_judge_and_saves_one_version(
    tmp_path, monkeypatch
):
    """BUG-057: Chạy lại từ Trích chọn hoặc Biên soạn giữ nguyên bước trước (kể cả phần sửa tay trên màn hình),
    nối tiếp tới G-Eval, chặn khi thiếu bước tiên quyết và chỉ lưu 1 mốc version sau cả chuỗi."""
    from tomtat.llm import MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    ws = FileWorkspace(cfg.work_dir, inp)
    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Thiếu bước tiên quyết (chưa có nhãn / trích chọn) -> bị chặn 400 và không gọi LLM nào
    spy_empty = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_empty)

    r_no_lb = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_extract", "style": "", "mock": True, "ignore_mismatch": True},
    )
    assert r_no_lb.status_code == 400
    assert "nhãn phong cách" in r_no_lb.get_json()["error"].lower()
    assert spy_empty.calls == []

    r_no_ext = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_abstract", "style": "khoa học", "extract": "", "mock": True, "ignore_mismatch": True},
    )
    assert r_no_ext.status_code == 400
    assert "trích chọn" in r_no_ext.get_json()["error"].lower()
    assert spy_empty.calls == []

    # Cả khi gọi trực tiếp process_file thiếu đầu vào -> trả validation_error, không làm status thành loi
    res_direct_no_lb = process_file(inp, cfg, spy_empty, only_step="from_extract")
    assert res_direct_no_lb["skipped"] is True and res_direct_no_lb.get("validation_error") is True
    assert res_direct_no_lb["state"]["status"] != "loi"
    assert spy_empty.calls == []

    # 2. Chạy đầy đủ lần đầu để có baseline v001 (đã có label + extract + abstract + judge)
    init_client = MockClient(cfg)
    out_init = process_file(inp, cfg, init_client, force=True, restart=True)
    assert out_init["state"]["checks"]["ok"] is True
    assert out_init["state"]["judge"] is not None
    orig_style = out_init["state"]["label"]["value"]
    alt_style = "chính luận" if orig_style != "chính luận" else "khoa học"
    vers_before = ws.list_draft_versions()
    assert len(vers_before) == 1

    # 3. Chạy từ bước Trích chọn (from_extract) với phong cách mới ngay trên màn hình (chưa bấm Lưu version)
    #    -> giữ nguyên phong cách mới (không gọi label), chạy extract -> abstract -> judge,
    #    -> tự lưu auto:before_ai + đúng 1 mốc ai:from_extract, stale_steps sạch!
    spy_from_ext = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_from_ext)
    r_fext = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "from_extract",
            "style": alt_style,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_fext.status_code == 200
    d_fext = r_fext.get_json()
    assert d_fext["ok"] is True
    assert spy_from_ext.calls[0] == "extract"
    assert "label" not in spy_from_ext.calls
    assert "abstract" in spy_from_ext.calls
    assert "judge" in spy_from_ext.calls
    assert d_fext["state"]["label"]["value"] == alt_style
    assert d_fext["state"]["label"]["manual_edited"] is True
    assert d_fext["state"]["judge"] is not None
    assert d_fext["state"]["stale_steps"] == []
    assert d_fext["versions"][0]["source"] == "ai:from_extract"
    assert d_fext["versions"][1]["source"] == "auto:before_ai"
    assert len(d_fext["versions"]) == 3  # v001(pipeline), v002(auto:before_ai), v003(ai:from_extract)

    # 4. Chạy từ bước Biên soạn (from_abstract) với bản trích chọn giữ nguyên từ màn hình (kèm sửa tay nhẹ vẫn hợp lệ)
    #    -> KHÔNG gọi label, KHÔNG gọi extract; chỉ chạy abstract -> judge; ghi đúng 1 mốc ai:from_abstract
    units = ws.load_units()
    base_sels = {str(k): list(v) for k, v in (d_fext["state"]["extract"].get("selections") or {}).items()}
    first_doc = units["docs"][0]
    chosen_set = set(base_sels.get(str(first_doc["n"]), []))
    extra_uid = next((u["id"] for u in first_doc["units"] if u["id"] not in chosen_set), None)
    if extra_uid is not None:
        base_sels[str(first_doc["n"])] = sorted(chosen_set | {extra_uid})
    custom_sels = base_sels
    from tomtat.units import assemble_extract
    custom_ext_text, _ = assemble_extract(units, {int(k): v for k, v in custom_sels.items()})
    spy_from_abs = MockClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: spy_from_abs)
    r_fabs = tc.post(
        "/api/file/M54629/rerun",
        json={
            "step": "from_abstract",
            "style": alt_style,
            "extract": custom_ext_text,
            "selections": custom_sels,
            "custom_edited": False,
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_fabs.status_code == 200
    d_fabs = r_fabs.get_json()
    assert d_fabs["ok"] is True
    assert "label" not in spy_from_abs.calls
    assert "extract" not in spy_from_abs.calls
    assert spy_from_abs.calls[0] == "abstract"
    assert "judge" in spy_from_abs.calls
    assert d_fabs["state"]["extract"]["text"] == custom_ext_text
    assert d_fabs["state"]["judge"] is not None
    assert d_fabs["state"]["stale_steps"] == []
    assert d_fabs["versions"][0]["source"] == "ai:from_abstract"


def test_bug_057_from_extract_safe_incremental_overwrite_on_failure_and_cancel(tmp_path, monkeypatch):
    """BUG-057: Ghi đè an toàn từng bước:
    - Nếu bước đầu (extract) lỗi -> giữ nguyên extract, abstract, judge cũ (không xóa trắng).
    - Nếu extract xong nhưng abstract bị lỗi hoặc bấm Dừng AI -> giữ extract mới, giữ abstract cũ kèm stale_steps=['abstract'],
      xóa judge & cờ G-Eval cũ và không tạo version ai:from_extract dở dang."""
    import threading
    from tomtat.llm import LLMCancelledError, LLMError, MockClient
    from tomtat.pipeline import process_file
    from tomtat.state import FileWorkspace

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    ws = FileWorkspace(cfg.work_dir, inp)
    base_client = MockClient(cfg)
    out0 = process_file(inp, cfg, base_client, force=True, restart=True)
    orig_ext = out0["state"]["extract"]["text"]
    orig_abs = out0["state"]["abstract"]["text"]
    orig_judge = out0["state"]["judge"]
    assert orig_ext and orig_abs and orig_judge is not None
    # Gắn giả một cờ G-Eval thấp cũ để kiểm tra dọn sạch khi abstract thay đổi/dừng sau extract
    st_seed = ws.load_state()
    st_seed["flags"].append("Điểm G-Eval tự chấm (3.8) thấp hơn ngưỡng 4.25.")
    ws.save_state(st_seed)
    ver_count_0 = len(ws.list_draft_versions())

    # 1. Lỗi ngay ở bước extract -> bài cũ hoàn toàn nguyên vẹn (không bị xóa trắng)
    class FailOnExtractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "extract":
                raise LLMError("503 simulated on extract")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out_fail_ext = process_file(inp, cfg, FailOnExtractClient(cfg), only_step="from_extract")
    assert "503 simulated on extract" in out_fail_ext.get("error", "")
    st_after_fail_ext = ws.load_state()
    assert st_after_fail_ext["extract"]["text"] == orig_ext
    assert st_after_fail_ext["abstract"]["text"] == orig_abs
    assert st_after_fail_ext["judge"] == orig_judge
    assert len(ws.list_draft_versions()) == ver_count_0

    # 2. Extract xong nhưng người dùng bấm Dừng AI ở bước abstract -> giữ extract mới, giữ abstract cũ + stale=['abstract'],
    #    xóa judge cũ + cờ điểm G-Eval cũ, và chưa ghi version ai:from_extract
    cancel_ev = threading.Event()

    class CancelOnAbstractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, **kwargs):
            if step == "abstract":
                cancel_ev.set()
                raise LLMCancelledError("Người dùng đã dừng AI")
            return super().generate_json(step, system, prompt, schema, **kwargs)

    out_cancel_abs = process_file(
        inp, cfg, CancelOnAbstractClient(cfg), only_step="from_extract", cancel_event=cancel_ev
    )
    assert out_cancel_abs.get("cancelled") is True
    st_after_cancel = ws.load_state()
    assert st_after_cancel["abstract"]["text"] == orig_abs
    assert st_after_cancel["stale_steps"] == ["abstract"]
    assert st_after_cancel["judge"] is None
    assert not any(f.startswith("Điểm G-Eval tự chấm (") for f in (st_after_cancel.get("flags") or []))
    assert all(v.get("source") != "ai:from_extract" for v in ws.list_draft_versions())


def test_bug_057_judge_gatekeeper_records_clear_skip_flag_and_toast_for_all_and_from_steps(
    tmp_path, monkeypatch
):
    """BUG-057: Khi judge.only_if_checks_ok=True chặn G-Eval do bài còn lỗi cơ học, cả 'Chạy lại cả bài'
    lẫn 'from_extract' / 'from_abstract' đều giữ nguyên gatekeeper (không gọi judge), xóa judge cũ,
    ghi cờ giải thích rõ + trả judge_skipped_reason, và tự dọn cờ khi chạy lại đạt chuẩn."""
    from tomtat.llm import MockClient
    from tomtat.llm.base import LLMResult
    from tomtat.pipeline import process_file
    from tomtat.web import create_app

    cfg, inp = _setup_version_test_env(tmp_path, monkeypatch)
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = True
    cfg["judge"]["rewrite_once_if_below"] = False

    class ControllableClient(MockClient):
        def __init__(self, cfg_obj, bad_abstract: bool):
            super().__init__(cfg_obj)
            self.bad_abstract = bad_abstract

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "abstract" and self.bad_abstract:
                self.calls.append(step)
                return LLMResult(
                    data={"abstract": " ".join(["từ"] * 450), "note": "too long"},
                    text="{}",
                    model="gemini-3.8-flash",
                )
            return super().generate_json(
                step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context
            )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. Chạy lại cả bài (restart=True) nhưng abstract lỗi độ dài (> 70%) -> bỏ qua judge + gắn cờ rõ + trả judge_skipped_reason
    bad_cli = ControllableClient(cfg, bad_abstract=True)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: bad_cli)
    r_all = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "all", "restart": True, "mock": True, "ignore_mismatch": True},
    )
    assert r_all.status_code == 200
    d_all = r_all.get_json()
    assert "judge" not in bad_cli.calls
    assert d_all["state"]["judge"] is None
    assert "Bỏ qua bước tự chấm G-Eval" in d_all.get("judge_skipped_reason", "")
    assert "only_if_checks_ok" in d_all.get("judge_skipped_reason", "")
    assert any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (d_all["state"].get("flags") or []))

    # 2. Chạy lại từ Biên soạn đạt chuẩn -> tự dọn cờ bỏ qua G-Eval cũ và gọi judge thành công
    good_cli = ControllableClient(cfg, bad_abstract=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: good_cli)
    r_good = tc.post(
        "/api/file/M54629/rerun",
        json={"step": "from_abstract", "mock": True, "ignore_mismatch": True},
    )
    assert r_good.status_code == 200
    d_good = r_good.get_json()
    assert good_cli.calls == ["abstract", "judge"]
    assert d_good["state"]["judge"] is not None
    assert not d_good.get("judge_skipped_reason")
    assert not any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (d_good["state"].get("flags") or []))

    # 3. Nếu chạy from_abstract lần nữa và lần này abstract bị lỗi cơ học -> xóa judge cũ + báo skip rõ
    bad_cli2 = ControllableClient(cfg, bad_abstract=True)
    out_bad2 = process_file(inp, cfg, bad_cli2, only_step="from_abstract")
    assert bad_cli2.calls == ["abstract"] * int(cfg["abstract"].get("max_attempts", 2))
    assert out_bad2["state"]["judge"] is None
    assert "Bỏ qua bước tự chấm G-Eval" in out_bad2.get("judge_skipped_reason", "")
    assert any(f.startswith("Bỏ qua bước tự chấm G-Eval") for f in (out_bad2["state"].get("flags") or []))


def test_bug_057_frontend_rerun_from_controls_and_dom_contract():
    """BUG-057: Kiểm tra hợp đồng HTML/CSS/JS cho thanh AI 4 nút 1-click không trùng lặp
    (all, from_extract, from_abstract, judge), bảo toàn tooltip và chặn thiếu đầu vào."""
    import re
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = (web_dir / "static" / "app.css").read_text(encoding="utf-8")
    editor_js = (web_dir / "static" / "modules" / "editor.js").read_text(encoding="utf-8")
    sidebar_js = (web_dir / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")

    # Thanh AI chỉ gồm đúng 4 nút 1-click không trùng lặp theo thứ tự pipeline, không còn dropdown hay nút đơn lẻ thừa
    found_steps = re.findall(r'data-rerun="([^"]+)"', html)
    assert found_steps == ["all", "from_extract", "from_abstract", "judge"]
    assert 'id="sel-rerun-from"' not in html
    assert 'id="btn-rerun-from"' not in html

    # CSS & JS wiring
    assert ".ai-rerun-bar input" not in css  # bảo toàn BUG-020
    assert "from_extract" in editor_js and "from_abstract" in editor_js
    assert "from_extract" in sidebar_js and "from_abstract" in sidebar_js
    assert "judge_skipped_reason" in editor_js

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

    function makeEl(id = "", title = "") {{
      const el = {{
        id, value: "", textContent: "", innerHTML: "", disabled: false, title,
        dataset: {{}}, style: {{}},
        addEventListener() {{}},
        removeAttribute(attr) {{ if (attr === "title") this.title = ""; }},
        querySelectorAll() {{ return []; }},
      }};
      el.classList = makeClassList();
      return el;
    }}

    const els = new Map();
    for (const id of [
      "sel-style", "txt-extract", "txt-abstract",
      "btn-stop-file-ai", "btn-approve", "btn-save", "btn-rollback-prev",
      "cur-version-badge", "version-dirty-badge", "versions-count", "versions-count-btn",
      "cur-status", "batch-progress", "btn-stop-batch", "btn-run-pending", "toast"
    ]) {{
      els.set(id, makeEl(id));
    }}
    const rerunButtons = [
      makeEl("btn-all", "Chạy lại từ đầu"),
      makeEl("btn-from-ext", "Giữ nguyên nhãn và chạy từ Trích chọn"),
      makeEl("btn-from-abs", "Giữ nguyên trích chọn và chạy từ Biên soạn"),
      makeEl("btn-judge", "Chỉ chấm G-Eval"),
    ];
    let fetchCount = 0;
    globalThis.fetch = async () => {{ fetchCount += 1; return {{ ok: true, status: 200, json: async () => ({{}}) }}; }};
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: (sel) => (sel === "button[data-rerun]" ? rerunButtons : []),
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ applyRerunOutcome, rerunStep, syncRerunButtonsState }} = await import("{modules_dir}/editor.js");

    store.CURRENT_STEM = "S87115";
    store.CURRENT_STATE = {{ stem: "S87115", status: "da_co_nhap", status_vi: "đã có nháp", is_suspicious: false }};

    // 1. Khi file đang chạy hoặc bị nghi hủy -> khóa cả 4 nút; khi mở lại -> khôi phục nguyên tooltip gốc
    store.RUNNING_STEMS.add("S87115");
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === true));
    store.RUNNING_STEMS.clear();

    store.CURRENT_STATE.is_suspicious = true;
    store.CURRENT_STATE.suspicious_decision = "";
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === true && b.title.includes("Nghi hủy")));

    store.CURRENT_STATE.is_suspicious = false;
    syncRerunButtonsState();
    assert.ok(rerunButtons.every((b) => b.disabled === false));
    assert.equal(rerunButtons[1].title, "Giữ nguyên nhãn và chạy từ Trích chọn");

    // 2. Thiếu nhãn -> chặn from_extract ở frontend, không gọi fetch
    els.get("sel-style").value = "";
    await rerunStep("from_extract");
    assert.equal(fetchCount, 0);
    assert.ok(els.get("toast").textContent.includes("nhãn phong cách"));

    // 3. Có nhãn nhưng thiếu bản trích chọn -> chặn from_abstract ở frontend, không gọi fetch
    els.get("sel-style").value = "khoa học";
    els.get("txt-extract").value = "   ";
    await rerunStep("from_abstract");
    assert.equal(fetchCount, 0);
    assert.ok(els.get("toast").textContent.includes("Bản trích chọn"));

    // 4. applyRerunOutcome hiển thị cảnh báo khi G-Eval bị gatekeeper bỏ qua
    applyRerunOutcome("S87115", "from_abstract", "Từ Biên soạn → hết", {{
      ok: true,
      judge_skipped_reason: "Bỏ qua bước tự chấm G-Eval vì bản nháp còn 2 lỗi cơ học",
    }});
    assert.ok(els.get("toast").textContent.includes("Bỏ qua bước tự chấm G-Eval"));
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node test BUG-057 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-058: Chế độ nén trực tiếp (compress_only) + nhịp nén cứu hộ cho bài dài
#          vượt B/T > 70% (S87115) & sửa lỗi hiển thị G-Eval "0.00 (AI)" khi judge=null
# ═══════════════════════════════════════════════════════════════════════════════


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


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-059: Diệt tận gốc 429 QPS (gộp system_instruction vào cuối input + prompt
#          đặt văn bản gốc trước) và tăng tốc xử lý (song song label+extract,
#          leo thang hạ nhiệt 503, tự tránh model quá chậm ở bước nhẹ)
# ═══════════════════════════════════════════════════════════════════════════════


def test_bug_059_inline_system_instruction_and_doc_first_prompts(tmp_path, monkeypatch):
    """BUG-059 (1):
    1) config.yaml bật mặc định inline_system_instruction=true, parallel_label_extract=true,
       model_outage_threshold=3, model_outage_cooldown_s=90, slow_step_threshold_s={label:50, extract:75},
       slow_step_cooldown_s=300; Config.reload() giữ/nạp lại parallel_label_extract.
    2) _call_once và _call_background khi inline_system_instruction=true KHÔNG truyền system_instruction
       tĩnh lên Interactions API mà gộp sạch vào cuối input (sau văn bản gốc), đồng thời giữ nguyên
       log JSON (record["system"], record["prompt"]) và _differentiate_request_payload sạch 100%;
       hỗ trợ tắt inline_system_instruction=false nếu cần.
    3) Cả 4 prompt (label.md, extract.md, abstract.md cả thường & compress_only, judge.md) đặt nội dung
       văn bản riêng của từng file LÊN ĐẦU (document-first) để 2 file khác nhau có LCP rất nhỏ (< 250 ký tự).
    """
    import json
    from types import SimpleNamespace
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.prompts import PromptRenderer

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["inline_system_instruction"] is True
    assert int(g_raw["model_outage_threshold"]) == 3
    assert float(g_raw["model_outage_cooldown_s"]) == 90.0
    assert g_raw["slow_step_threshold_s"] == {"label": 50, "extract": 100}
    assert float(g_raw["slow_step_cooldown_s"]) == 300.0
    assert raw_cfg["parallel_label_extract"] is True

    # Config.reload() nạp lại parallel_label_extract
    cfg_rl = load_config()
    cfg_rl["parallel_label_extract"] = False
    cfg_rl.reload()
    assert cfg_rl["parallel_label_extract"] is True

    # Wire-level _call_once & _call_background với inline_system_instruction=True vs False
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0

    keys = ["AIzaBug59WireKey_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    client = GeminiClient(cfg, keys)

    wire_calls: list[dict] = []

    class FakeSyncInteractions:
        def create(self, **kw):
            wire_calls.append(dict(kw))
            return SimpleNamespace(output_text='{"ok": true}', usage=None, status="completed")

    fake_sync_sdk = SimpleNamespace(interactions=FakeSyncInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sync_sdk)

    raw_sys = "Nguyên tắc hệ thống chuẩn của dự án."
    raw_prm = "## DỮ LIỆU ĐẦU VÀO\nNội dung riêng của hồ sơ S99901.\n\n# NHIỆM VỤ: BƯỚC 1"
    log_dir = tmp_path / "work" / "S99901" / "logs"
    res = client.generate_json(
        step="label", system=raw_sys, prompt=raw_prm, schema={"type": "object"}, log_dir=log_dir, attempt=1
    )
    assert res.data == {"ok": True}
    assert len(wire_calls) == 1
    assert "system_instruction" not in wire_calls[0]
    sent_inp = wire_calls[0]["input"]
    assert sent_inp.startswith("## DỮ LIỆU ĐẦU VÀO\nNội dung riêng của hồ sơ S99901.")
    assert sent_inp.endswith(f"## NGUYÊN TẮC NGHIỆP VỤ CHUNG\n{raw_sys}")
    # Log JSON vẫn giữ nguyên system/prompt sạch
    saved_log = json.loads(sorted(log_dir.glob("*.json"))[0].read_text(encoding="utf-8"))
    assert saved_log["system"] == raw_sys
    assert saved_log["prompt"] == raw_prm

    # Edge cases của _compose_wire_inputs: system rỗng, prompt rỗng, và inline_system_instruction=False
    assert client._compose_wire_inputs("", "doc only") == ("doc only", None)
    assert client._compose_wire_inputs(raw_sys, "") == (raw_sys, None)

    # Kiểm tra _call_background cũng bỏ system_instruction khi inline_system_instruction=True
    bg_calls: list[dict] = []

    class FakeBgInteractions:
        def create(self, **kw):
            bg_calls.append(dict(kw))
            return SimpleNamespace(id="bg-59", status="completed", output_text='{"ok": "bg"}', usage=None)

        def get(self, *, id, timeout=None):
            return SimpleNamespace(id=id, status="completed", output_text='{"ok": "bg"}', usage=None)

        def delete(self, *, id, timeout=None):
            pass

    client._call_background(
        SimpleNamespace(interactions=FakeBgInteractions()),
        "gemini-4-hydrogen",
        "abstract",
        raw_sys,
        raw_prm,
        {"type": "object"},
        600.0,
        None,
    )
    assert len(bg_calls) == 1
    assert "system_instruction" not in bg_calls[0]
    assert bg_calls[0]["input"].endswith(f"## NGUYÊN TẮC NGHIỆP VỤ CHUNG\n{raw_sys}")

    # Tắt inline_system_instruction -> khôi phục legacy system_instruction
    cfg["gemini"]["inline_system_instruction"] = False
    client.sync_config(cfg)
    wire_calls.clear()
    client._call_once("gemini-4-hydrogen", "label", raw_sys, raw_prm, {}, client=fake_sync_sdk)
    assert wire_calls[0]["system_instruction"] == raw_sys
    assert wire_calls[0]["input"] == raw_prm

    # Kiểm tra cả 4 prompt template đều đặt văn bản gốc lên trước hướng dẫn và có LCP < 250 giữa 2 bài khác nhau
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")

    def _lcp_len(a: str, b: str) -> int:
        n = 0
        for ca, cb in zip(a, b):
            if ca == cb:
                n += 1
            else:
                break
        return n

    doc_a = "Hồ sơ A: Nông nghiệp công nghệ cao tại Đồng bằng sông Cửu Long tăng trưởng 12,4% năm 2026."
    doc_b = "Hồ sơ B: Tuyến đường sắt đô thị số 3 tại Hà Nội hoàn tất chạy thử kỹ thuật đoạn ngầm."
    docs_mock = [{"n": 1, "words": 200}]

    # 1. label.md
    lb_a = renderer.render("label.md", docs=docs_mock, source_text=doc_a, learned_label_memory="Ghi nhớ mẫu")
    lb_b = renderer.render("label.md", docs=docs_mock, source_text=doc_b, learned_label_memory="Ghi nhớ mẫu")
    assert lb_a.index(doc_a) < lb_a.index("# NHIỆM VỤ: BƯỚC 1")
    assert _lcp_len(lb_a, lb_b) < 250

    # 2. extract.md
    budget = {
        "total_words": 200, "extract_min": 20, "extract_max": 100,
        "extract_target_low": 40, "extract_target_high": 90, "extract_target_mid": 66,
        "target_low_pct": 20, "target_high_pct": 45, "target_mid_pct": 33,
    }
    ex_a = renderer.render("extract.md", docs=docs_mock, budget=budget, query="", ai_extract="", units_listing=f"[1] {doc_a}", retry_message="")
    ex_b = renderer.render("extract.md", docs=docs_mock, budget=budget, query="", ai_extract="", units_listing=f"[1] {doc_b}", retry_message="")
    assert ex_a.index(doc_a) < ex_a.index("# NHIỆM VỤ: BƯỚC 2")
    assert _lcp_len(ex_a, ex_b) < 250

    # 3. abstract.md (thường + compress_only)
    targets = {"short_low": 40, "short_high": 50, "short_max": 58, "direction": "shorter"}
    ab_a = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_a, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn phong cách", retry_errors=[],
        previous_abstract="", compress_only=False, compress_info=None, learned_style_memory="",
        query="", ai_abstract="", source_text=doc_a, merged_source=f"【{doc_a}】",
    )
    ab_b = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_b, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn phong cách", retry_errors=[],
        previous_abstract="", compress_only=False, compress_info=None, learned_style_memory="",
        query="", ai_abstract="", source_text=doc_b, merged_source=f"【{doc_b}】",
    )
    assert ab_a.index(doc_a) < ab_a.index("# NHIỆM VỤ: BƯỚC 3")
    assert _lcp_len(ab_a, ab_b) < 250

    cinfo = {"prev_words": 70, "prev_pct": "87.5", "excess_words": 12, "goal_low": 35, "goal_high": 45, "cut_pct": 40, "line_count": 3, "avg_words_per_line": 23}
    ab_ca = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_a, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn", retry_errors=[],
        previous_abstract=doc_a, compress_only=True, compress_info=cinfo, learned_style_memory="",
        query="", ai_abstract="", source_text="NGUON_KHONG_DUOC_GUI", merged_source="MERGED_KHONG_DUOC_GUI",
    )
    ab_cb = renderer.render(
        "abstract.md", style="khoa học", docs=docs_mock, extract=doc_b, extract_words=80,
        targets=targets, ratio_limit=0.70, style_guide="Hướng dẫn", retry_errors=[],
        previous_abstract=doc_b, compress_only=True, compress_info=cinfo, learned_style_memory="",
        query="", ai_abstract="", source_text="NGUON_KHONG_DUOC_GUI", merged_source="MERGED_KHONG_DUOC_GUI",
    )
    assert ab_ca.index(doc_a) < ab_ca.index("CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP")
    assert "MERGED_KHONG_DUOC_GUI" not in ab_ca and "NGUON_KHONG_DUOC_GUI" not in ab_ca
    assert _lcp_len(ab_ca, ab_cb) < 250

    # 4. judge.md
    jg_a = renderer.render(
        "judge.md", style="khoa học", style_guide="Hướng dẫn", docs=docs_mock, query="",
        extract=doc_a, abstract=f"Tóm tắt A: {doc_a}", abstract_words=20,
        source_text=doc_a, merged_source=f"【{doc_a}】",
    )
    jg_b = renderer.render(
        "judge.md", style="khoa học", style_guide="Hướng dẫn", docs=docs_mock, query="",
        extract=doc_b, abstract=f"Tóm tắt B: {doc_b}", abstract_words=20,
        source_text=doc_b, merged_source=f"【{doc_b}】",
    )
    assert jg_a.index(doc_a) < jg_a.index("# NHIỆM VỤ: BƯỚC 5")
    assert _lcp_len(jg_a, jg_b) < 250


def test_bug_059_per_model_qps_backoff_escalating_503_outage_and_slow_step_routing(tmp_path, monkeypatch):
    """BUG-059 (2):
    1) Khi trượt từ model 1 (3 lỗi QPS) sang model 2, _schedule_payload_qps_backoff nhận bước theo model
       (qps_streak + qps_pass = 1, 2, 3) thay vì global_qps_hits cộng dồn (4, 5, 6 -> 33s liên tục).
    2) Mạch ngắt bão 503 leo thang cooldown 90s -> 180s -> 300s (cần 3 lỗi 503 liên tiếp) khi model vẫn
       nghẽn qua nhiều chu kỳ, và tự reset về 90s sau khi có 200 OK; đồng thời fallback 503 giữ khoảng
       cách payload >= 1.5s ngay cả sau lượt 503 chạy lâu (>= 4s).
    3) slow_step_threshold_s / slow_step_cooldown_s: khi model chính chậm >= 50s ở bước nhẹ (label),
       tự đẩy model đó xuống sau model dự phòng nhanh hơn RIÊNG cho bước label trong 300s, nhưng giữ
       nguyên model chính cho bước abstract (và tôn trọng prioritize_primary_model_rpd=True).
    """
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    vclock = {"t": 1_700_800_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Key_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 20.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test cơ chế QPS/503 outage/slow_step khi tắt ưu tiên cạn RPD model chính

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    # 1. Per-model QPS backoff không cộng dồn global_qps_hits sang model fallback
    recorded_qps_hits: list[tuple[str | None, int]] = []
    orig_sched = client._schedule_payload_qps_backoff

    def spy_sched(sig, hits, *, model=None):
        recorded_qps_hits.append((model, hits))
        return orig_sched(sig, hits, model=model)

    monkeypatch.setattr(client, "_schedule_payload_qps_backoff", spy_sched)

    class Err429(Exception):
        status_code = 429

    qps_err_msg = (
        "Error code: 429 - {'error': {'message': 'The query-per-second (QPS) limit for identical or "
        "near-identical request payloads has been exceeded.', 'code': 'too_many_requests'}}"
    )
    m2_seen = {"n": 0}

    def qps_on_h_and_once_on_38(model_name, step, system, prompt, schema, client=None):
        if model_name == "gemini-4-hydrogen":
            raise Err429(qps_err_msg)
        if model_name == "gemini-3.8-flash" and m2_seen["n"] == 0:
            m2_seen["n"] += 1
            raise Err429(qps_err_msg)
        return '{"ok": "after_qps"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", qps_on_h_and_once_on_38)
    res_q = client.generate_json(step="abstract", system="s", prompt="p_qps_59", schema={})
    assert res_q.model == "gemini-3.8-flash"
    # Hydrogen: 1, 2, 3 -> chuyển 3.8-flash bắt đầu lại từ 1 (KHÔNG phải 4!)
    assert recorded_qps_hits == [
        ("gemini-4-hydrogen", 1),
        ("gemini-4-hydrogen", 2),
        ("gemini-4-hydrogen", 3),
        ("gemini-3.8-flash", 1),
    ]

    # 2. Leo thang cooldown bão 503: 90s -> 180s -> 300s (reset sau 200 OK) + gap >= 1.5s sau slow 503
    client2 = GeminiClient(cfg, keys)
    monkeypatch.setattr(client2, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    h_mode = {"state": "503"}

    def slow_503_on_h(model_name, step, system, prompt, schema, client=None):
        if model_name == "gemini-4-hydrogen" and h_mode["state"] == "503":
            vclock["t"] += 5.0  # mô phỏng 503 chậm >= 4s
            raise Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client2, "_call_once", slow_503_on_h)

    # Chu kỳ bão 1 -> cooldown 90s
    r1 = client2.generate_json(step="abstract", system="s", prompt="p_503_1", schema={})
    assert r1.model == "gemini-3.8-flash"
    cd1 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 85.0 <= cd1 <= 91.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 1

    # Hết 90s, vẫn bão -> leo thang 180s
    vclock["t"] += 95.0
    r2 = client2.generate_json(step="abstract", system="s", prompt="p_503_2", schema={})
    assert r2.model == "gemini-3.8-flash"
    cd2 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= cd2 <= 181.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 2

    # Hết 180s, vẫn bão -> leo thang chạm trần 300s (không vượt 300s)
    vclock["t"] += 185.0
    r3 = client2.generate_json(step="abstract", system="s", prompt="p_503_3", schema={})
    assert r3.model == "gemini-3.8-flash"
    cd3 = client2._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 295.0 <= cd3 <= 301.0
    assert client2._model_outage_strikes["gemini-4-hydrogen"] == 3

    # Hết 300s, Hydrogen khỏe lại (200 OK) -> reset strikes về 0
    vclock["t"] += 305.0
    h_mode["state"] = "ok"
    r4 = client2.generate_json(step="abstract", system="s", prompt="p_503_4", schema={})
    assert r4.model == "gemini-4-hydrogen"
    assert client2._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0

    # 3. Step-scoped slow_step_threshold_s: Hydrogen chậm 65s ở bước label -> đẩy sau cho bước label, giữ nguyên cho abstract
    seen_models: list[tuple[str, str]] = []

    def slow_label_on_h(model_name, step, system, prompt, schema, client=None):
        seen_models.append((step, model_name))
        if model_name == "gemini-4-hydrogen" and step == "label":
            vclock["t"] += 65.0  # >= 50s ngưỡng slow_step_threshold_s["label"]
        else:
            vclock["t"] += 2.0
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client2, "_call_once", slow_label_on_h)
    r_lb1 = client2.generate_json(step="label", system="s", prompt="p_slow_1", schema={})
    assert r_lb1.model == "gemini-4-hydrogen"
    # Lượt label kế tiếp phải đi thẳng model nhanh hơn (gemini-3.8-flash), KHÔNG chờ Hydrogen
    assert client2._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    # Nhưng bước abstract vẫn ưu tiên gemini-4-hydrogen đầu tiên!
    assert client2._ordered_models_for_call("abstract")[0] == "gemini-4-hydrogen"
    r_lb2 = client2.generate_json(step="label", system="s", prompt="p_slow_2", schema={})
    assert r_lb2.model == "gemini-3.8-flash"
    r_ab = client2.generate_json(step="abstract", system="s", prompt="p_slow_ab", schema={})
    assert r_ab.model == "gemini-4-hydrogen"

    # Hết 300s cooldown -> Hydrogen quay lại đầu chuỗi cho label; nếu phản hồi nhanh (10s < 50s) thì không bị đẩy nữa
    vclock["t"] += 305.0
    assert client2._ordered_models_for_call("label")[0] == "gemini-4-hydrogen"
    monkeypatch.setattr(
        client2,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 10.0), '{"ok": true}', {}, "completed")[1:],
    )
    r_lb3 = client2.generate_json(step="label", system="s", prompt="p_fast_again", schema={})
    assert r_lb3.model == "gemini-4-hydrogen"
    assert ("gemini-4-hydrogen", "label") not in client2._step_slow_model_until

    # unlock_quota() dọn sạch _step_slow_model_until và _model_outage_strikes
    client2._step_slow_model_until[("gemini-4-hydrogen", "extract")] = vclock["t"] + 300.0
    client2._model_outage_strikes["gemini-4-hydrogen"] = 2
    client2.unlock_quota()
    assert client2._step_slow_model_until == {}
    assert client2._model_outage_strikes == {}


def test_bug_059_parallel_label_extract_concurrency_cancellation_partial_resume_and_ui(tmp_path, make_docx):
    """BUG-059 (3):
    1) Khi chạy cả bài (only_step=None, parallel_label_extract=True) với client hỗ trợ song song,
       step_label và step_extract chạy ĐỒNG THỜI (chứng minh bằng threading.Barrier(2)), gộp sạch
       label + extract + LABEL_REVIEW_FLAG rồi chạy tiếp abstract.
    2) Khi 1 bước lỗi (vd label lỗi) và bước anh em (extract) kịp hoàn tất: bảo toàn extract trên đĩa
       để lần chạy nối tiếp (restart=False) CHỈ chạy lại label + abstract, không đốt thêm RPD cho extract;
       nếu bước anh em đang chờ thì nhận tín hiệu hủy ngay lập tức (fail-fast).
    3) Hủy từ người dùng (cancel_event) dừng sạch cả 2 luồng và trả cancelled=True.
    4) Frontend sidebar.js / editor.js có đủ nhãn tiếng Việt cho trạng thái `label_extract`.
    """
    import threading
    from tomtat.config import load_config
    from tomtat.llm.base import BaseClient, LLMCancelledError, LLMError, LLMResult, get_active_cancel_event
    from tomtat.pipeline import LABEL_REVIEW_FLAG, process_file
    from tomtat.state import FileWorkspace

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["judge"]["enabled"] = False
    cfg["parallel_label_extract"] = True
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    sents = [
        f"Báo cáo khoa học mục số {i} phân tích tác động của nhiệt độ và độ ẩm đến năng suất cây trồng vùng nhiệt đới."
        for i in range(1, 21)
    ]
    doc_path = make_docx(tmp_path / "input" / "S59001.docx", ["", " ".join(sents), "", ""])

    # 1. Chứng minh thực sự chạy đồng thời bằng Barrier(2) (chạy tuần tự sẽ deadlock/BrokenBarrierError)
    barrier = threading.Barrier(2, timeout=3.0)
    seen_steps: list[str] = []
    seen_lock = threading.Lock()
    observed_cur_step = {"val": ""}

    class ParallelBarrierClient(BaseClient):
        model = "fake-par"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            with seen_lock:
                seen_steps.append(step)
            if step in ("label", "extract"):
                # Đọc state hiện tại để xác nhận current_step="label_extract"
                ws_chk = FileWorkspace(cfg.work_dir, doc_path)
                cur_s = ws_chk.load_state().get("current_step")
                if cur_s == "label_extract":
                    observed_cur_step["val"] = cur_s
                barrier.wait()  # Chỉ vượt qua được khi CẢ HAI thread cùng vào song song!
            if step == "label":
                return LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "chuyên ngành"}],
                        "confidence": "trung_binh",  # tạo LABEL_REVIEW_FLAG để kiểm tra gộp flags
                        "reason": "test song song",
                    },
                    text="{}",
                    model="model-lb",
                )
            if step == "extract":
                return LLMResult(
                    data={"selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5, 6, 7]}], "note": "ok"},
                    text="{}",
                    model="model-ex",
                )
            return LLMResult(
                data={"abstract": " ".join(sents[:4]), "note": "ok"},
                text="{}",
                model="model-ab",
            )

    out_par = process_file(doc_path, cfg, ParallelBarrierClient(cfg), force=True, restart=True)
    assert out_par.get("error") is None
    assert observed_cur_step["val"] == "label_extract"
    assert set(seen_steps[:2]) == {"label", "extract"}
    assert seen_steps[2] == "abstract"
    st_ok = out_par["state"]
    assert st_ok["status"] == "da_co_nhap"
    assert st_ok["label"]["value"] == "khoa học"
    assert LABEL_REVIEW_FLAG in st_ok["flags"]
    assert st_ok["extract"]["words"] > 0

    # 2. Lỗi 1 bước + bảo toàn bước anh em đã xong -> lần resume KHÔNG gọi lại bước đã xong
    doc_p2 = make_docx(tmp_path / "input" / "S59002.docx", ["", " ".join(sents), "", ""])
    extract_done = threading.Event()

    class PartialFailClient(BaseClient):
        model = "fake-partial"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "extract":
                res = LLMResult(
                    data={"selections": [{"doc": 1, "ids": [1, 2, 3, 4, 5, 6, 7]}], "note": "saved"},
                    text="{}",
                    model="model-ex",
                )
                extract_done.set()
                return res
            if step == "label":
                extract_done.wait(timeout=2.0)
                raise LLMError("Giả lập lỗi bước label")
            raise AssertionError("Không được chạy abstract khi label lỗi")

    out_pf = process_file(doc_p2, cfg, PartialFailClient(cfg), force=True, restart=True)
    assert out_pf["state"]["status"] == "loi"
    assert out_pf["state"]["extract"]["words"] > 0  # extract đã xong phải được bảo toàn!
    assert not out_pf["state"]["label"].get("value")

    resume_steps: list[str] = []

    class ResumeOnlyMissingClient(BaseClient):
        model = "fake-resume"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            resume_steps.append(step)
            if step == "label":
                return LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "ok"}],
                        "confidence": "cao",
                        "reason": "ok",
                    },
                    text="{}",
                    model="model-lb",
                )
            if step == "abstract":
                return LLMResult(data={"abstract": " ".join(sents[:4]), "note": "ok"}, text="{}", model="model-ab")
            raise AssertionError(f"Không được gọi lại bước đã hoàn tất: {step}")

    out_res = process_file(doc_p2, cfg, ResumeOnlyMissingClient(cfg), force=True, restart=False)
    assert out_res["state"]["status"] == "da_co_nhap"
    assert resume_steps == ["label", "abstract"]  # Không gọi lại extract!

    # 3. Hủy từ người dùng (cancel_event) dừng ngay cả 2 luồng
    doc_p3 = make_docx(tmp_path / "input" / "S59003.docx", ["", " ".join(sents), "", ""])
    cancel_ev = threading.Event()
    started_both = threading.Barrier(2, timeout=3.0)

    class WaitCancelClient(BaseClient):
        model = "fake-cancel"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            started_both.wait()
            ev = get_active_cancel_event()
            assert ev is not None
            if step == "label":
                cancel_ev.set()
            if ev.wait(timeout=3.0):
                raise LLMCancelledError("Đã dừng")
            raise AssertionError("Không nhận được tín hiệu hủy")

    out_can = process_file(doc_p3, cfg, WaitCancelClient(cfg), force=True, restart=True, cancel_event=cancel_ev)
    assert out_can.get("cancelled") is True

    # 4. Hợp đồng nhãn tiếng Việt trên giao diện Web UI
    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    editor_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "editor.js").read_text(encoding="utf-8")
    assert "label_extract:" in sidebar_js
    assert "label_extract:" in editor_js


def test_bug_059_hardening_semaphore_slow_races_half_open_step_timeout_and_cancel_save(
    tmp_path, monkeypatch, make_docx
):
    """BUG-059 (4 — Hardening):
    1) Semaphore cấp >= workers * 2 slot (6 cho 3 luồng) khi bật parallel_label_extract mà không làm vỡ get_pool_scaling.
    2) timeout_s_by_step ({label: 120, extract: 150}) giới hạn thời gian treo cho bước nhẹ, giữ nguyên trần 600s/420s cho abstract
       và tôn trọng prioritize_primary_model_rpd=True.
    3) Slow-step hardening: lan sang mọi bước nhẹ (label <-> extract, KHÔNG chạm abstract), chống race sibling cũ xóa mất cooldown,
       leo thang 300s -> 600s, và phát hiện ngay cuộc gọi đang in-flight vượt ngưỡng.
    4) Outage hardening: 1 lỗi 503 treo >= 30s ngắt mạch ngay, timeout outage leo thang 180s -> 360s -> 600s, và half-open
       single-probe gate chặn nhiều luồng cùng đâm vào model đang hồi phục.
    5) _run_label_and_extract_parallel bảo toàn bước anh em đã kịp xong kể cả khi người dùng bấm Dừng giữa chừng.
    6) prompts/extract.md rút gọn tiêu đề mở đầu và prompts/abstract.md compress_only giữ đủ quy tắc đa văn bản.
    """
    import threading
    from types import SimpleNamespace
    import yaml
    from tomtat.config import get_pool_scaling, load_config
    from tomtat.llm import BaseClient, GeminiClient
    from tomtat.llm.base import LLMCancelledError, LLMResult, get_active_cancel_event
    from tomtat.pipeline import process_file
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    vclock = {"t": 1_700_900_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    # 1. Config & Semaphore sizing (38 keys, 3 workers, parallel_label_extract=True -> sem_limit >= 6)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert raw_cfg["gemini"]["timeout_s_by_step"] == {"label": 120, "extract": 210}

    keys_38 = [f"AIzaBug59HardKey_{i:04d}" for i in range(1, 39)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_38)
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test timeout_s_by_step khi tắt ưu tiên model chính (c_prio bên dưới test =True)

    sc38 = get_pool_scaling(cfg, api_keys=keys_38)
    assert sc38["recommended_workers"] == 3
    client = GeminiClient(cfg, keys_38)
    assert BaseClient._sem_limit >= 6

    # 2. timeout_s_by_step áp cho label/extract nhưng giữ nguyên 420s/600s cho abstract & step=None
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="label") == 120.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="extract") == 210.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p", step="abstract") == 420.0
    assert client._compute_call_timeout_s("gemini-3.8-flash", "s", "p") == 420.0
    assert client._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label", timeout_retries=1) <= 180.0
    cfg_prio = load_config()
    cfg_prio["paths"] = {"work": str(tmp_path / "work_prio")}
    cfg_prio["gemini"]["prioritize_primary_model_rpd"] = True
    c_prio = GeminiClient(cfg_prio, keys_38[:4])
    assert c_prio._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label") == 600.0

    # 3. Cross-step slow propagation, stale-sibling protection, escalation (300s -> 600s), and live in-flight detection
    cfg_r = load_config()
    cfg_r["paths"] = {"work": str(tmp_path / "work_r")}
    cfg_r["gemini"]["model"] = "gemini-4-hydrogen"
    cfg_r["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg_r["gemini"]["min_interval_s"] = 0.0
    cfg_r["gemini"]["rpm_limits"] = {}
    cfg_r["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_r["gemini"]["backoff_base_s"] = 2.0
    cfg_r["gemini"]["backoff_max_s"] = 10.0
    cfg_r["gemini"]["model_outage_threshold"] = 3
    cfg_r["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg_r["gemini"]["model_timeout_outage_threshold"] = 2
    cfg_r["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg_r["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg_r["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg_r["gemini"]["prioritize_primary_model_rpd"] = False  # test slow_step & outage khi tắt ưu tiên model chính
    c_r = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_r, "_get_or_create_client", lambda k: object())

    # 3a. In-flight slow detection: label treo in-flight 55s -> cả label và extract lập tức đẩy Hydrogen xuống sau
    c_r._active_step_calls[("gemini-4-hydrogen", "label")] = [vclock["t"] - 55.0]
    assert c_r._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    assert c_r._ordered_models_for_call("extract") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    assert c_r._ordered_models_for_call("abstract")[0] == "gemini-4-hydrogen"
    c_r._active_step_calls.clear()

    # 3b. Hoàn tất chậm 65s ở label -> lan sang cả extract (KHÔNG chạm abstract); sibling cũ (t0 < set_at) xong nhanh không xóa oan
    monkeypatch.setattr(
        c_r,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 65.0), '{"ok": 1}', {}, "completed")[1:],
    )
    c_r.generate_json(step="label", system="s", prompt="p_slow_prop", schema={})
    assert ("gemini-4-hydrogen", "label") in c_r._step_slow_model_until
    assert ("gemini-4-hydrogen", "extract") in c_r._step_slow_model_until
    assert ("gemini-4-hydrogen", "abstract") not in c_r._step_slow_model_until
    cd_slow_1 = c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] - vclock["t"]
    assert 295.0 <= cd_slow_1 <= 301.0

    # Mô phỏng sibling cũ (bắt đầu trước mốc set_at, xong nhanh 10s) -> TUYỆT ĐỐI không được xóa mất slow cooldown!
    def sibling_started_earlier_finishes_fast(m, st, sy, pr, sc, client=None):
        # Đẩy đồng hồ tiến 10s nhưng đặt set_at mới hơn t0 (mô phỏng luồng khác vừa đặt slow sau khi sibling này khởi chạy)
        c_r._step_slow_model_set_at[(m, "label")] = vclock["t"] + 5.0
        c_r._step_slow_model_until[(m, "label")] = vclock["t"] + 305.0
        vclock["t"] += 10.0
        return '{"ok": "fast_old_sibling"}', {}, "completed"

    monkeypatch.setattr(c_r, "_call_once", sibling_started_earlier_finishes_fast)
    c_r._step_slow_model_until.pop(("gemini-4-hydrogen", "label"), None)
    c_r._step_slow_model_until.pop(("gemini-4-hydrogen", "extract"), None)
    c_r.generate_json(step="label", system="s", prompt="p_stale_sib", schema={})
    assert ("gemini-4-hydrogen", "label") in c_r._step_slow_model_until
    # Khôi phục trạng thái cho bước test leo thang tiếp theo
    c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] = vclock["t"] + 290.0
    c_r._step_slow_model_until[("gemini-4-hydrogen", "extract")] = vclock["t"] + 290.0
    monkeypatch.setattr(
        c_r,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (vclock.__setitem__("t", vclock["t"] + 65.0), '{"ok": 1}', {}, "completed")[1:],
    )

    # Hết 300s -> half-open probe gate: nếu đã có 1 probe đang chạy trên Hydrogen thì luồng thứ 2 không đâm vào Hydrogen
    vclock["t"] += 305.0
    c_r._active_model_calls["gemini-4-hydrogen"] = 1
    assert c_r._ordered_models_for_call("label") == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    c_r._active_model_calls.clear()

    # Probe thứ 2 lại chậm 65s -> leo thang lên 600s!
    c_r.generate_json(step="label", system="s", prompt="p_slow_prop_2", schema={})
    cd_slow_2 = c_r._step_slow_model_until[("gemini-4-hydrogen", "label")] - vclock["t"]
    assert 595.0 <= cd_slow_2 <= 601.0

    # 4. Catastrophic slow 503 (>= 30s) trên 3.8-flash ngắt mạch ngay ở lần 1 + half-open outage gate + timeout outage leo thang
    c_out = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_out, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls_slow503: list[str] = []

    def slow_503_on_38(m, st, sy, pr, sc, client=None):
        calls_slow503.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 35.0  # 1 lỗi 503 treo 35s >= 30s -> ngắt mạch ngay!
            raise Err503("503 slow overload")
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c_out, "_call_once", slow_503_on_38)
    r_s503 = c_out.generate_json(step="abstract", system="s", prompt="p_s503", schema={})
    assert r_s503.model == "gemini-3.8-flash"
    assert calls_slow503 == ["gemini-4-hydrogen", "gemini-3.8-flash"]  # Chỉ 1 lần 503 chậm đã trượt ngay!
    assert c_out._model_outage_until.get("gemini-4-hydrogen", 0.0) > vclock["t"]
    assert "gemini-4-hydrogen" in c_out._model_recovering

    # Khi cooldown outage hết hạn mà có 1 probe đang chạy -> luồng thứ 2 phải tránh sang 3.8-flash
    vclock["t"] += 95.0
    c_out._active_model_calls["gemini-4-hydrogen"] = 1
    assert c_out._ordered_models_for_call("abstract")[0] == "gemini-3.8-flash"
    c_out._active_model_calls.clear()

    # Timeout outage leo thang 180s -> 360s
    c_to = GeminiClient(cfg_r, keys_38[:12])
    monkeypatch.setattr(c_to, "_get_or_create_client", lambda k: object())

    def always_timeout_h(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            vclock["t"] += 120.0
            raise TimeoutError("Request timed out")
        return '{"ok": "after_to"}', {}, "completed"

    monkeypatch.setattr(c_to, "_call_once", always_timeout_h)
    r_to1 = c_to.generate_json(step="abstract", system="s", prompt="p_to1", schema={})
    assert r_to1.model == "gemini-3.8-flash"
    to_cd1 = c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= to_cd1 <= 181.0

    vclock["t"] += 185.0
    r_to2 = c_to.generate_json(step="abstract", system="s", prompt="p_to2", schema={})
    assert r_to2.model == "gemini-3.8-flash"
    to_cd2 = c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 355.0 <= to_cd2 <= 361.0

    # 5. _run_label_and_extract_parallel bảo toàn bước anh em đã kịp xong khi người dùng bấm Dừng
    cfg_can = load_config()
    cfg_can["paths"] = {
        "input": str(tmp_path / "input_can"),
        "output": str(tmp_path / "output_can"),
        "work": str(tmp_path / "work_can"),
        "prompts": str(cfg_can.prompts_dir),
        "report": str(tmp_path / "output_can" / "baocao.xlsx"),
    }
    cfg_can["judge"]["enabled"] = False
    cfg_can["parallel_label_extract"] = True
    (tmp_path / "input_can").mkdir(parents=True, exist_ok=True)
    sents = [
        f"Nghiên cứu thực nghiệm mục số {i} phân tích hiệu quả xử lý nước thải sinh học bằng tảo lục."
        for i in range(1, 21)
    ]
    doc_can = make_docx(tmp_path / "input_can" / "S59099.docx", ["", " ".join(sents), "", ""])
    cancel_ev = threading.Event()
    label_done = threading.Event()

    class LabelFinishesBeforeCancelClient(BaseClient):
        model = "fake-can-keep"
        supports_parallel_steps = True

        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            if step == "label":
                res = LLMResult(
                    data={
                        "label": "khoa học",
                        "per_doc": [{"doc": 1, "label": "khoa học", "reason": "chuyên ngành"}],
                        "confidence": "cao",
                        "reason": "ok",
                    },
                    text="{}",
                    model="model-lb",
                )
                label_done.set()
                return res
            if step == "extract":
                label_done.wait(timeout=2.0)
                cancel_ev.set()
                ev = get_active_cancel_event()
                assert ev is not None and ev.is_set()
                raise LLMCancelledError("Đã dừng")
            raise AssertionError(f"Unexpected step {step}")

    out_can_keep = process_file(
        doc_can, cfg_can, LabelFinishesBeforeCancelClient(cfg_can), force=True, restart=True, cancel_event=cancel_ev
    )
    assert out_can_keep.get("cancelled") is True
    st_saved = FileWorkspace(cfg_can.work_dir, doc_can).load_state()
    assert st_saved["label"]["value"] == "khoa học"  # Không bị mất nhãn đã hoàn tất!

    # 6. Hợp đồng prompt extract.md gọn đầu & abstract.md compress_only đa văn bản đầy đủ
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    ext_txt = (PROJECT_ROOT / "prompts" / "extract.md").read_text(encoding="utf-8")
    assert ext_txt.startswith("## VĂN BẢN ĐÁNH SỐ\n")
    cinfo = {"prev_words": 90, "prev_pct": "90.0", "excess_words": 20, "goal_low": 48, "goal_high": 58, "cut_pct": 40, "line_count": 2, "avg_words_per_line": 45}
    ab_multi_c = renderer.render(
        "abstract.md",
        style="báo chí - công luận",
        docs=[{"n": 1, "words": 50}, {"n": 2, "words": 50}],
        extract="a",
        extract_words=100,
        targets={"short_low": 48, "short_high": 60, "short_max": 70, "direction": "shorter"},
        ratio_limit=0.70,
        style_guide="SG",
        retry_errors=[],
        previous_abstract="Đoạn 1.\n\nĐoạn 2.",
        compress_only=True,
        compress_info=cinfo,
        learned_style_memory="",
        query="",
        ai_abstract="",
        source_text="",
        merged_source="",
    )
    assert "đâm thẳng trực tiếp vào tóm tắt nội dung" in ab_multi_c


def test_bug_059_half_open_probe_lease_blocks_concurrent_workers_and_retries(tmp_path, monkeypatch):
    """BUG-059 (5 — Half-open single-probe lease):
    1) Khi model rời outage (_model_recovering), 4 luồng chạy đồng thời (giống parallel label+extract trên 2 file)
       chỉ ĐÚNG 1 luồng được giành lease probe vào model đó; 3 luồng kia lập tức đi sang model dự phòng
       ngay cả trước khi probe kịp vào _call_once hoặc đang ngủ dispatch_stagger.
    2) Khi probe gặp lỗi retryable theo key (vd JSONDecodeError) và chuyển sang key kế tiếp trên cùng model
       (_active_model_calls tạm về 0), lease _model_outage_probe_owner VẪN giữ nguyên nên luồng khác
       không thể lọt vào giữa 2 nhịp retry.
    3) Tương tự cho _step_slow_recovering ở bước nhẹ (chỉ 1 probe bước nhẹ, trong khi abstract vẫn đi thẳng
       vào model chính) và giải phóng lease sạch kể cả khi bị hủy (LLMCancelledError).
    """
    import threading
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import LLMCancelledError, bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Lease_{i:04d}" for i in range(1, 15)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.05
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.1
    cfg["gemini"]["backoff_max_s"] = 2.5
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test half-open probe lease khi tắt ưu tiên model chính

    # --- 1. 4 luồng đồng thời đua nhau ngay khi outage vừa hết hạn ---
    c1 = GeminiClient(cfg, keys)
    monkeypatch.setattr(c1, "_get_or_create_client", lambda k: object())
    c1._model_recovering.add("gemini-4-hydrogen")

    barrier4 = threading.Barrier(4, timeout=5.0)
    h_entered = threading.Event()
    release_h = threading.Event()
    fb_done_count = {"n": 0}
    fb_lock = threading.Lock()
    call_models: list[str] = []

    def gated_call_once(m, st, sy, pr, sc, client=None):
        with fb_lock:
            call_models.append(m)
        if m == "gemini-4-hydrogen":
            h_entered.set()
            assert release_h.wait(timeout=5.0)
            return '{"ok": "h_probe"}', {}, "completed"
        with fb_lock:
            fb_done_count["n"] += 1
            if fb_done_count["n"] >= 3:
                release_h.set()
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c1, "_call_once", gated_call_once)

    results1: list[str] = []
    errors1: list[BaseException] = []

    def worker1(idx: int):
        try:
            barrier4.wait()
            step_nm = "label" if idx % 2 == 0 else "extract"
            res = c1.generate_json(step=step_nm, system="s", prompt=f"p_race_{idx}", schema={})
            with fb_lock:
                results1.append(res.model)
        except BaseException as exc:  # noqa: BLE001
            with fb_lock:
                errors1.append(exc)

    threads = [threading.Thread(target=worker1, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8.0)

    assert not errors1
    assert len(results1) == 4
    assert call_models.count("gemini-4-hydrogen") == 1
    assert call_models.count("gemini-3.8-flash") == 3
    assert c1._model_outage_probe_owner == {}
    assert "gemini-4-hydrogen" not in c1._model_recovering

    # --- 2. Giữ chặt probe lease XUYÊN SUỐT giữa 2 lần retry trên cùng model ---
    cfg2 = load_config()
    cfg2["paths"] = {"work": str(tmp_path / "work2")}
    cfg2["gemini"] = dict(cfg["gemini"])
    cfg2["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg2["gemini"]["backoff_base_s"] = 0.0
    cfg2["gemini"]["backoff_max_s"] = 2.5
    c2 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c2, "_get_or_create_client", lambda k: object())
    c2._model_recovering.add("gemini-4-hydrogen")

    between_retries = threading.Event()
    resume_retry = threading.Event()
    h_retry_calls = {"n": 0}
    orig_acquire = c2._acquire_paced_key_client_with_ts

    def hooked_acquire(model, skip=None):
        if model == "gemini-4-hydrogen" and skip:
            # Ngay giữa 2 lần retry: _active_model_calls đã về 0 nhưng lease vẫn phải khóa!
            assert c2._active_model_calls.get("gemini-4-hydrogen", 0) == 0
            between_retries.set()
            assert resume_retry.wait(timeout=5.0)
        return orig_acquire(model, skip=skip)

    monkeypatch.setattr(c2, "_acquire_paced_key_client_with_ts", hooked_acquire)

    def retry_then_ok(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            h_retry_calls["n"] += 1
            if h_retry_calls["n"] == 1:
                return "not-valid-json", {}, "completed"
            return '{"ok": "retry_ok"}', {}, "completed"
        return '{"ok": "fb_during_retry"}', {}, "completed"

    monkeypatch.setattr(c2, "_call_once", retry_then_ok)

    t1_out = {}
    t1 = threading.Thread(
        target=lambda: t1_out.__setitem__(
            "res", c2.generate_json(step="abstract", system="s", prompt="p_retry_probe", schema={})
        )
    )
    t1.start()
    assert between_retries.wait(timeout=5.0)

    # Trong lúc luồng 1 đang ở giữa 2 lần retry, luồng 2 phải bị đẩy sang gemini-3.8-flash!
    res_sib = c2.generate_json(step="abstract", system="s", prompt="p_sib_during_retry", schema={})
    assert res_sib.model == "gemini-3.8-flash"
    resume_retry.set()
    t1.join(timeout=5.0)
    assert t1_out["res"].model == "gemini-4-hydrogen"
    assert h_retry_calls["n"] == 2
    assert c2._model_outage_probe_owner == {}

    # --- 3. Slow-step half-open lease: chặn bước nhẹ thứ 2, giữ nguyên abstract, và giải phóng lease khi hủy ---
    c3 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c3, "_get_or_create_client", lambda k: object())
    c3._step_slow_recovering.add("gemini-4-hydrogen")

    probe_in_call = threading.Event()
    cancel_probe = threading.Event()
    seen_c3: list[tuple[str, str]] = []

    def slow_probe_call_once(m, st, sy, pr, sc, client=None):
        seen_c3.append((st, m))
        if st == "label" and m == "gemini-4-hydrogen":
            probe_in_call.set()
            cancel_probe.wait(timeout=5.0)
            return '{"ok": "late"}', {}, "completed"
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c3, "_call_once", slow_probe_call_once)

    probe_exc: list[BaseException] = []

    def run_cancelable_probe():
        try:
            with bind_cancel_event(cancel_probe):
                c3.generate_json(step="label", system="s", prompt="p_slow_probe", schema={})
        except BaseException as exc:  # noqa: BLE001
            probe_exc.append(exc)

    tp = threading.Thread(target=run_cancelable_probe)
    tp.start()
    assert probe_in_call.wait(timeout=5.0)

    # Bước nhẹ thứ 2 (extract) phải nhảy sang 3.8-flash, nhưng abstract vẫn dùng 4-hydrogen!
    r_ext = c3.generate_json(step="extract", system="s", prompt="p_slow_sib_ext", schema={})
    assert r_ext.model == "gemini-3.8-flash"
    r_abs = c3.generate_json(step="abstract", system="s", prompt="p_slow_abs", schema={})
    assert r_abs.model == "gemini-4-hydrogen"

    # Hủy probe -> phải ném LLMCancelledError và giải phóng sạch _step_slow_probe_owner!
    cancel_probe.set()
    tp.join(timeout=5.0)
    assert len(probe_exc) == 1 and isinstance(probe_exc[0], LLMCancelledError)
    assert c3._step_slow_probe_owner == {}
    assert c3._model_outage_probe_owner == {}


def test_bug_059_wait_and_semaphore_pre_call_skip_on_probe_inflight_slow_and_slow_cooldown(tmp_path, monkeypatch):
    """BUG-059 (6 — Wait loop & semaphore pre-call checks):
    1) Trong vòng chờ eff_wait_s > 0: nếu cuộc gọi khác trên model vượt ngưỡng in-flight slow
       (_is_model_inflight_slow_unlocked) HOẶC luồng khác vừa giành half-open outage probe,
       luồng đang chờ lập tức bỏ qua model đó sang model dự phòng (fallback_slow_model / fallback_model_outage).
    2) Ngay sau khi lấy semaphore (cả nhánh đồng bộ cancel_ev=None lẫn _call_once_cancellable):
       nếu model vừa vào slow-step cooldown hoặc vừa bị in-flight slow trong lúc chờ semaphore,
       _PreCallSkipped(entered_slow=True) đẩy thẳng sang model dự phòng với action='fallback_slow_model'.
    """
    import json
    import threading
    import time as _real_time
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59PreCall_{i:04d}" for i in range(1, 10)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test wait-loop & semaphore skip khi tắt ưu tiên model chính

    # --- 1. Wait-loop: phát hiện in-flight slow mới và half-open probe mới trong lúc ngủ chờ ---
    vclock = {"t": 1_701_000_000.0}
    sleep_hook = {"fn": None}

    def fake_sleep(s):
        vclock["t"] += max(0.0, float(s))
        if sleep_hook["fn"] is not None:
            fn = sleep_hook["fn"]
            sleep_hook["fn"] = None
            fn()

    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=fake_sleep,
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)

    c_wait = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_wait, "_get_or_create_client", lambda k: object())
    # Đặt dispatch slot vừa gửi để _reserve_gateway_wait ép eff_wait_s > 0
    c_wait.global_min_dispatch_interval_s = 3.0

    called_w: list[str] = []
    monkeypatch.setattr(
        c_wait,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (called_w.append(m), ('{"ok": true}', {}, "completed"))[1],
    )

    # 1a. In-flight slow xuất hiện trong lúc ngủ chờ -> fallback_slow_model
    c_wait._dispatch_slots = [vclock["t"]]
    sleep_hook["fn"] = lambda: c_wait._active_step_calls.__setitem__(
        ("gemini-4-hydrogen", "label"), [vclock["t"] - 55.0]
    )
    log_dir_1a = tmp_path / "work" / "W1A" / "logs"
    r1a = c_wait.generate_json(step="extract", system="s", prompt="p_wait_inflight", schema={}, log_dir=log_dir_1a)
    assert r1a.model == "gemini-3.8-flash"
    assert called_w == ["gemini-3.8-flash"]
    logs_1a = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_1a.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_1a)
    c_wait._active_step_calls.clear()

    # 1b. Luồng khác giành half-open outage probe trong lúc ngủ chờ -> fallback_model_outage
    called_w.clear()
    c_wait._dispatch_slots = [vclock["t"]]

    def _inject_other_probe():
        c_wait._model_recovering.add("gemini-4-hydrogen")
        c_wait._model_outage_probe_owner["gemini-4-hydrogen"] = object()

    sleep_hook["fn"] = _inject_other_probe
    log_dir_1b = tmp_path / "work" / "W1B" / "logs"
    r1b = c_wait.generate_json(step="abstract", system="s", prompt="p_wait_probe", schema={}, log_dir=log_dir_1b)
    assert r1b.model == "gemini-3.8-flash"
    assert called_w == ["gemini-3.8-flash"]
    logs_1b = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_1b.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_model_outage" for lg in logs_1b)

    # --- 2. Semaphore pre-call checks (dùng real clock + semaphore 1 slot bị chiếm) ---
    monkeypatch.setattr("tomtat.llm.gemini.time", _real_time)
    monkeypatch.setattr("tomtat.llm.base.time", _real_time)

    cfg_sem = load_config()
    cfg_sem["paths"] = {"work": str(tmp_path / "work_sem")}
    cfg_sem["gemini"] = dict(cfg["gemini"])
    cfg_sem["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_sem["gemini"]["backoff_base_s"] = 0.0
    cfg_sem["gemini"]["backoff_max_s"] = 2.5

    c_sem = GeminiClient(cfg_sem, keys)
    monkeypatch.setattr(c_sem, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c_sem, "_reserve_payload_wait", lambda sig, min_wait_s=0.0, *, model=None: 0.0)
    monkeypatch.setattr(c_sem, "_reserve_gateway_wait", lambda min_wait_s=0.0, *, model=None: 0.0)
    called_sem: list[str] = []
    monkeypatch.setattr(
        c_sem,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (called_sem.append(m), ('{"ok": true}', {}, "completed"))[1],
    )

    # Dùng semaphore 1 slot riêng cho client test để không ảnh hưởng luồng khác
    one_sem = threading.Semaphore(1)
    c_sem._semaphore = one_sem

    # 2a. Nhánh đồng bộ (cancel_ev=None): trong lúc chờ semaphore, Hydrogen vào slow-step cooldown
    one_sem.acquire()
    res_sync = {}
    log_dir_2a = tmp_path / "work_sem" / "S2A" / "logs"

    def _run_sync():
        res_sync["res"] = c_sem.generate_json(
            step="label", system="s", prompt="p_sem_sync", schema={}, log_dir=log_dir_2a
        )

    ts = threading.Thread(target=_run_sync)
    ts.start()
    # Chờ luồng ghi log calling_api (đã vượt qua wait loop và đang đứng chờ semaphore)
    deadline = _real_time.monotonic() + 3.0
    while _real_time.monotonic() < deadline and not list(log_dir_2a.glob("*.json")):
        _real_time.sleep(0.01)
    _real_time.sleep(0.05)
    with c_sem._key_lock:
        c_sem._mark_model_slow_steps_unlocked("gemini-4-hydrogen", _real_time.time(), escalate=False)
    one_sem.release()
    ts.join(timeout=5.0)

    assert res_sync["res"].model == "gemini-3.8-flash"
    assert called_sem == ["gemini-3.8-flash"]
    logs_2a = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_2a.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_2a)

    # 2b. Nhánh có cancel_ev (_call_once_cancellable): trong lúc chờ semaphore, Hydrogen bị in-flight slow
    c_sem.unlock_quota()
    called_sem.clear()
    one_sem.acquire()
    res_can = {}
    log_dir_2b = tmp_path / "work_sem" / "S2B" / "logs"
    cancel_ev = threading.Event()

    def _run_cancellable():
        with bind_cancel_event(cancel_ev):
            res_can["res"] = c_sem.generate_json(
                step="label", system="s", prompt="p_sem_cancel", schema={}, log_dir=log_dir_2b
            )

    tc = threading.Thread(target=_run_cancellable)
    tc.start()
    deadline = _real_time.monotonic() + 3.0
    while _real_time.monotonic() < deadline and not list(log_dir_2b.glob("*.json")):
        _real_time.sleep(0.01)
    _real_time.sleep(0.05)
    with c_sem._key_lock:
        c_sem._active_step_calls[("gemini-4-hydrogen", "extract")] = [_real_time.time() - 80.0]
    one_sem.release()
    tc.join(timeout=5.0)
    c_sem._active_step_calls.clear()

    assert res_can["res"].model == "gemini-3.8-flash"
    assert called_sem == ["gemini-3.8-flash"]
    logs_2b = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir_2b.glob("*.json"))]
    assert any(lg.get("model") == "gemini-4-hydrogen" and lg.get("action") == "fallback_slow_model" for lg in logs_2b)


def test_bug_059_half_open_probe_reopens_on_first_failure_and_light_timeout_marks_slow(tmp_path, monkeypatch):
    """BUG-059 (7 — Immediate half-open re-open & first-timeout slow-step marking):
    1) Probe thăm dò trên model đang ở _model_recovering gặp 1 lỗi 503 nhanh (< 30s) lập tức mở lại mạch ngắt
       ngay ở lần đầu (leo thang 180s), KHÔNG chờ đủ model_outage_threshold=3 lần.
    2) Probe thăm dò trên model đang ở _model_recovering gặp 1 lỗi Timeout lập tức mở lại mạch ngắt
       ngay ở lần đầu (leo thang 360s), KHÔNG chờ đủ model_timeout_outage_threshold=2 lần.
    3) Lần timeout ĐẦU TIÊN (120s/150s) trên bước nhẹ (label/extract) lập tức đánh dấu model chậm
       trên cả label & extract (300s) và trượt sang model dự phòng nhanh hơn, đồng thời giữ nguyên model
       chính cho bước abstract (chưa vào outage toàn bộ khi chưa đạt threshold=2).
    """
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    vclock = {"t": 1_701_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Reopen_{i:04d}" for i in range(1, 12)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash", "gemini-3.6-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test half-open reopen & light timeout khi tắt ưu tiên model chính

    # 1. Probe half-open 503 nhanh (< 30s) -> mở lại mạch ngay ở lần 1 (KHÔNG đốt 3 lần!)
    c_503 = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_503, "_get_or_create_client", lambda k: object())
    c_503._model_recovering.add("gemini-4-hydrogen")
    c_503._model_outage_strikes["gemini-4-hydrogen"] = 1

    class Err503(Exception):
        status_code = 503

    calls_503: list[str] = []

    def fast_503_on_h(m, st, sy, pr, sc, client=None):
        calls_503.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 1.0  # 503 nhanh (< 30s)
            raise Err503("503 unavailable")
        return '{"ok": "fb_503"}', {}, "completed"

    monkeypatch.setattr(c_503, "_call_once", fast_503_on_h)
    r503 = c_503.generate_json(step="abstract", system="s", prompt="p_reopen_503", schema={})
    assert r503.model == "gemini-3.8-flash"
    assert calls_503 == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_503._model_outage_strikes["gemini-4-hydrogen"] == 2
    assert 174.0 <= (c_503._model_outage_until["gemini-4-hydrogen"] - vclock["t"]) <= 181.0

    # 2. Probe half-open Timeout -> mở lại mạch ngay ở lần 1 (KHÔNG đốt 2 lần!)
    c_to = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_to, "_get_or_create_client", lambda k: object())
    c_to._model_recovering.add("gemini-4-hydrogen")
    c_to._model_timeout_outage_strikes["gemini-4-hydrogen"] = 1

    calls_to: list[str] = []

    def one_timeout_on_h(m, st, sy, pr, sc, client=None):
        calls_to.append(m)
        if m == "gemini-4-hydrogen":
            vclock["t"] += 60.0
            raise TimeoutError("Request timed out")
        return '{"ok": "fb_to"}', {}, "completed"

    monkeypatch.setattr(c_to, "_call_once", one_timeout_on_h)
    rto = c_to.generate_json(step="abstract", system="s", prompt="p_reopen_to", schema={})
    assert rto.model == "gemini-3.8-flash"
    assert calls_to == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_to._model_timeout_outage_strikes["gemini-4-hydrogen"] == 2
    assert 354.0 <= (c_to._model_outage_until["gemini-4-hydrogen"] - vclock["t"]) <= 361.0

    # 3. Lần timeout ĐẦU TIÊN (120s) ở bước nhẹ (label) -> đánh dấu chậm cả label & extract, trượt ngay, giữ nguyên abstract
    c_lt = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_lt, "_get_or_create_client", lambda k: object())
    calls_lt: list[tuple[str, str]] = []

    def light_timeout_on_h(m, st, sy, pr, sc, client=None):
        calls_lt.append((st, m))
        if m == "gemini-4-hydrogen" and st == "label":
            vclock["t"] += 120.0
            raise TimeoutError("Request timed out after 120.0s")
        vclock["t"] += 2.0
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c_lt, "_call_once", light_timeout_on_h)
    r_lb = c_lt.generate_json(step="label", system="s", prompt="p_lt_1", schema={})
    assert r_lb.model == "gemini-3.8-flash"
    # Chỉ 1 lần timeout trên Hydrogen đã trượt ngay sang 3.8-flash
    assert calls_lt == [("label", "gemini-4-hydrogen"), ("label", "gemini-3.8-flash")]
    # Cả label lẫn extract bị đánh dấu chậm 300s, nhưng chưa khóa outage toàn bộ (abstract vẫn dùng Hydrogen)
    assert ("gemini-4-hydrogen", "label") in c_lt._step_slow_model_until
    assert ("gemini-4-hydrogen", "extract") in c_lt._step_slow_model_until
    assert ("gemini-4-hydrogen", "abstract") not in c_lt._step_slow_model_until
    assert c_lt._model_outage_until.get("gemini-4-hydrogen", 0.0) <= vclock["t"]

    calls_lt.clear()
    r_ex = c_lt.generate_json(step="extract", system="s", prompt="p_lt_ext", schema={})
    assert r_ex.model == "gemini-3.8-flash"
    assert calls_lt == [("extract", "gemini-3.8-flash")]

    calls_lt.clear()
    r_ab = c_lt.generate_json(step="abstract", system="s", prompt="p_lt_abs", schema={})
    assert r_ab.model == "gemini-4-hydrogen"
    assert calls_lt == [("abstract", "gemini-4-hydrogen")]

    # 4. Stale-sibling outage protection (_model_outage_set_at):
    # Luồng anh em bắt đầu TRƯỚC khi outage được đặt nhưng trả 200 OK sau đó KHÔNG được xóa mất
    # _model_outage_until / _model_outage_strikes / _model_recovering của model đang bão!
    c_st = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_st, "_get_or_create_client", lambda k: object())

    def stale_sibling_finishes_after_outage_set(m, st, sy, pr, sc, client=None):
        # Trong lúc luồng này đang in-flight (api_call_t0 = t), luồng khác đặt outage tại t + 5s!
        c_st._model_outage_set_at[m] = vclock["t"] + 5.0
        c_st._model_outage_until[m] = vclock["t"] + 95.0
        c_st._model_outage_strikes[m] = 1
        c_st._model_recovering.add(m)
        vclock["t"] += 110.0  # hoàn tất sau khi outage đã hết hạn, nhưng bắt đầu TRƯỚC outage_set_at
        return '{"ok": "stale_200"}', {}, "completed"

    monkeypatch.setattr(c_st, "_call_once", stale_sibling_finishes_after_outage_set)
    r_stale = c_st.generate_json(step="abstract", system="s", prompt="p_stale_outage", schema={})
    assert r_stale.model == "gemini-4-hydrogen"
    # Outage strikes và _model_recovering PHẢI còn nguyên để probe mới thực sự kiểm chứng hồi phục!
    assert "gemini-4-hydrogen" in c_st._model_recovering
    assert c_st._model_outage_strikes.get("gemini-4-hydrogen") == 1

    # 5. Lỗi 503 nối tiếp bởi timeout dài (>= 30s) trên cùng model (không có 200 OK xen giữa)
    #    phải kích hoạt ngay outage breaker thay vì để các bước abstract tiếp tục treo 420s!
    c_mix = GeminiClient(cfg, keys)
    monkeypatch.setattr(c_mix, "_get_or_create_client", lambda k: object())
    mix_seq = {"n": 0}
    mix_calls: list[str] = []

    def err503_then_long_timeout_on_h(m, st, sy, pr, sc, client=None):
        mix_calls.append(m)
        if m == "gemini-4-hydrogen":
            mix_seq["n"] += 1
            if mix_seq["n"] == 1:
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            vclock["t"] += 150.0
            raise TimeoutError("Request timed out after 150.0s")
        return '{"ok": "mix_fb"}', {}, "completed"

    monkeypatch.setattr(c_mix, "_call_once", err503_then_long_timeout_on_h)
    r_mix = c_mix.generate_json(step="extract", system="s", prompt="p_mix_1", schema={})
    assert r_mix.model == "gemini-3.8-flash"
    assert mix_calls == ["gemini-4-hydrogen", "gemini-4-hydrogen", "gemini-3.8-flash"]
    assert c_mix._model_outage_until.get("gemini-4-hydrogen", 0.0) > vclock["t"]
    # Lượt abstract kế tiếp phải bỏ qua ngay 4-hydrogen đang outage thay vì treo 420s/600s!
    mix_calls.clear()
    r_mix_ab = c_mix.generate_json(step="abstract", system="s", prompt="p_mix_ab", schema={})
    assert r_mix_ab.model == "gemini-3.8-flash"
    assert mix_calls == ["gemini-3.8-flash"]


def test_bug_059_concurrent_wave_stale_outage_routing_fallback_and_cancellable_thinking(tmp_path, monkeypatch):
    """BUG-059 (8 — Hardening chống leo thang lặp, routing fallback & adaptive thinking hủy được):
    1) Cuộc gọi bước nặng (abstract) đang in-flight trên model chính KHÔNG được chặn probe bước nhẹ
       (label/extract) khi slow-step cooldown hết hạn (_has_other_slow_probe_unlocked).
    2) Hai luồng cùng đợt bão 503 hoặc luồng cũ khởi chạy TRƯỚC outage_set_at trả 503/timeout muộn
       KHÔNG được cộng dồn strikes hay mở lại mạch ngắt oan (already_in_outage / is_stale_pre_outage).
    3) Nếu model đầu bị bỏ qua do outage/probe-busy rồi toàn bộ model đứng sau đột ngột cạn key giữa chừng,
       vòng quét bù routing_fallback_passes phải quay lại thử model còn key đã bỏ qua thay vì báo nhầm hết RPD.
    4) _call_once_cancellable truyền đúng _tls_timeout_retries sang luồng con để adaptive_thinking_on_timeout
       hạ thinking_level (medium -> low) khi retry sau timeout kể cả khi có cancel_event.
    """
    import threading
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import bind_cancel_event

    vclock = {"t": 1_701_200_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug59Polish_{i:04d}" for i in range(1, 8)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["model"] = "gemini-4-hydrogen"
    cfg["gemini"]["fallback_models"] = ["gemini-3.8-flash"]
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["adaptive_thinking_on_timeout"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test concurrent wave outage & slow probe khi tắt ưu tiên model chính

    # 1. Abstract in-flight trên 4-hydrogen KHÔNG chặn label probe khi slow-step hồi phục
    c1 = GeminiClient(cfg, keys)
    c1._step_slow_recovering.add("gemini-4-hydrogen")
    c1._active_model_calls["gemini-4-hydrogen"] = 1
    c1._active_step_calls[("gemini-4-hydrogen", "abstract")] = [vclock["t"] - 20.0]
    assert c1._ordered_models_for_call("label")[0] == "gemini-4-hydrogen"
    # Nhưng nếu là cuộc gọi bước nhẹ đang chạy thì VẪN phải chặn luồng bước nhẹ thứ 2!
    c1._active_step_calls.clear()
    c1._active_step_calls[("gemini-4-hydrogen", "extract")] = [vclock["t"] - 5.0]
    assert c1._ordered_models_for_call("label")[0] == "gemini-3.8-flash"

    class Err503(Exception):
        status_code = 503

    class Err429Zero(Exception):
        status_code = 429

    # 2a. Cùng đợt bão 503 (already_in_outage) -> trượt sang 3.8-flash, KHÔNG leo thang strikes 1 -> 2
    c2 = GeminiClient(cfg, keys)
    monkeypatch.setattr(c2, "_get_or_create_client", lambda k: object())

    def wave_sibling_503(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            # Trong lúc luồng này đang chạy, luồng anh em cùng đợt đã kích hoạt outage strike=1
            c2._model_outage_set_at[m] = vclock["t"] + 1.0
            c2._model_outage_until[m] = vclock["t"] + 91.0
            c2._model_outage_strikes[m] = 1
            c2._model_recovering.add(m)
            vclock["t"] += 35.0  # 503 chậm >= 30s nhưng model đã đang trong outage!
            raise Err503("503 same wave")
        return '{"ok": "wave_fb"}', {}, "completed"

    monkeypatch.setattr(c2, "_call_once", wave_sibling_503)
    r_wave = c2.generate_json(step="abstract", system="s", prompt="p_wave", schema={})
    assert r_wave.model == "gemini-3.8-flash"
    assert c2._model_outage_strikes["gemini-4-hydrogen"] == 1

    # 2b. Luồng cũ khởi chạy TRƯỚC outage_set_at trả 503 muộn sau khi cooldown hết -> KHÔNG bị coi là probe lỗi
    c3 = GeminiClient(cfg, keys)
    monkeypatch.setattr(c3, "_get_or_create_client", lambda k: object())
    stale_calls = {"n": 0}

    def stale_pre_outage_503(m, st, sy, pr, sc, client=None):
        if m == "gemini-4-hydrogen":
            stale_calls["n"] += 1
            if stale_calls["n"] == 1:
                # Outage được đặt sau t0 (t+5) và đã hết hạn tại t+95; luồng cũ về lỗi tại t+100
                c3._model_outage_set_at[m] = vclock["t"] + 5.0
                c3._model_outage_until[m] = vclock["t"] + 95.0
                c3._model_outage_strikes[m] = 1
                c3._model_recovering.add(m)
                vclock["t"] += 100.0
                raise Err503("503 late stale sibling")
            return '{"ok": "fresh_retry_ok"}', {}, "completed"
        return '{"ok": "fb"}', {}, "completed"

    monkeypatch.setattr(c3, "_call_once", stale_pre_outage_503)
    r_st503 = c3.generate_json(step="abstract", system="s", prompt="p_stale_503", schema={})
    assert r_st503.model == "gemini-4-hydrogen"
    assert stale_calls["n"] == 2
    assert c3._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0

    # 3. Routing fallback sweep: model đầu bị skip vì vừa vào outage sau _ordered_models_for_call,
    #    model sau cạn sạch key giữa chừng -> vòng quét bù routing_fallback_passes quay lại model đầu!
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys[:1])
    c4 = GeminiClient(cfg, keys[:1])
    monkeypatch.setattr(c4, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c4, "_ordered_models_for_call", lambda st=None: ["gemini-4-hydrogen", "gemini-3.8-flash"])
    c4._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 90.0
    c4._model_outage_set_at["gemini-4-hydrogen"] = vclock["t"]
    c4._model_recovering.add("gemini-4-hydrogen")
    sweep_calls: list[str] = []

    def downstream_exhausts_then_skipped_succeeds(m, st, sy, pr, sc, client=None):
        sweep_calls.append(m)
        if m == "gemini-3.8-flash":
            raise Err429Zero("429 RESOURCE_EXHAUSTED: daily quota exceeded ('quota_limit_value': '0')")
        return '{"ok": "recovered_from_skipped"}', {}, "completed"

    monkeypatch.setattr(c4, "_call_once", downstream_exhausts_then_skipped_succeeds)
    r_sw = c4.generate_json(step="abstract", system="s", prompt="p_sweep", schema={})
    assert r_sw.model == "gemini-4-hydrogen"
    assert sweep_calls == ["gemini-3.8-flash", "gemini-4-hydrogen"]

    # 4. _call_once_cancellable truyền _tls_timeout_retries -> hạ thinking_level medium -> low ở lần retry sau timeout
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys[:2])
    c5 = GeminiClient(cfg, keys[:2])
    seen_thinking: list[str | None] = []
    c5_tries = {"n": 0}

    class FakeCancellableInteractions:
        def create(self, **kw):
            gc = kw.get("generation_config") or {}
            seen_thinking.append(gc.get("thinking_level"))
            c5_tries["n"] += 1
            if c5_tries["n"] == 1:
                raise TimeoutError("Request timed out")
            return SimpleNamespace(output_text='{"ok": "lower_think"}', usage=None, status="completed")

    fake_sdk = SimpleNamespace(interactions=FakeCancellableInteractions())
    monkeypatch.setattr(c5, "_get_or_create_client", lambda k: fake_sdk)
    # Tắt global/model timeout outage để chắc chắn retry lần 2 trên cùng model 4-hydrogen
    c5.model_timeout_outage_threshold = 0
    cancel_ev = threading.Event()
    with bind_cancel_event(cancel_ev):
        r_th = c5.generate_json(step="abstract", system="s", prompt="p_cancel_think", schema={})
    assert r_th.model == "gemini-4-hydrogen"
    assert seen_thinking == ["medium", "low"]


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-060: Tự động chạy bù file lỗi tạm thời tới 100% hoàn thành &
#          tự động đưa file nghi hủy đã duyệt "Hợp lệ" vào luồng chạy AI
# ═══════════════════════════════════════════════════════════════════════════════


def test_bug_060_batch_auto_retries_transient_llm_and_mechanical_errors_until_all_complete(
    tmp_path, monkeypatch
):
    """BUG-060 (1): BatchManager tự động phát hiện file trả về res['error'] (status='loi') hoặc còn lỗi cơ học
    sau lượt đầu, giữ nguyên các bước đã xong (label/extract) và tự chạy lại ở các vòng hồi phục cuối batch
    cho tới khi 100% file đạt 'da_co_nhap'; đồng thời dừng ngay không retry vô ích khi cạn sạch RPD hoặc lỗi cấu trúc."""
    from pathlib import Path
    import shutil
    import time as _real_time

    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient
    from tomtat.services.batch_service import BatchManager
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    stems = ["M60001", "M60002", "M60003"]
    for s in stems:
        shutil.copy(fixture, inp_dir / f"{s}.docx")

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 3
    cfg["batch_retry_cooldown_s"] = 0.01
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    abstract_attempts: dict[str, int] = {}
    label_calls: dict[str, int] = {}

    class TransientFlakyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_key = "UNKNOWN"
            if log_dir is not None:
                stem_key = Path(log_dir).parent.name
            if step == "label":
                label_calls[stem_key] = label_calls.get(stem_key, 0) + 1
            if step == "abstract":
                cnt = abstract_attempts.get(stem_key, 0) + 1
                abstract_attempts[stem_key] = cnt
                if stem_key == "M60002" and cnt == 1:
                    raise LLMError(
                        "Đã dừng sớm sau 8 lỗi API liên tiếp trong 1 bước. Lỗi cuối: "
                        "429 The query-per-second (QPS) limit for identical or near-identical request payloads has been exceeded."
                    )
                if stem_key == "M60003" and cnt <= 2:
                    raise LLMError("503 Service Unavailable: Model overloaded")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    svc = FileService(cfg)
    mgr = BatchManager(
        cfg,
        files_resolver=lambda _c: svc.resolve_files(),
        client_factory=lambda c, force_mock=False: TransientFlakyClient(c),
    )

    res_start = mgr.start(stems, concurrency=2, use_mock=True)
    assert res_start["ok"] is True

    deadline = _real_time.monotonic() + 25.0
    while _real_time.monotonic() < deadline:
        st = mgr.status()
        if not st["active"]:
            break
        _real_time.sleep(0.05)

    st_final = mgr.status()
    assert st_final["active"] is False
    assert st_final["total"] == 3
    assert st_final["done_count"] == 3
    assert st_final["err_count"] == 0
    assert st_final["errors"] == {}
    assert st_final["retry_round"] >= 2
    assert set(st_final["completed"]) == set(stems)

    # Cả 3 file đều phải đạt trạng thái 'da_co_nhap' và bảo toàn bước label từ lần chạy đầu (không gọi lại label ở vòng retry!)
    for s in stems:
        ws = FileWorkspace(work_dir, inp_dir / f"{s}.docx")
        f_state = ws.load_state()
        assert f_state["status"] == "da_co_nhap", f"File {s} chưa đạt da_co_nhap: {f_state['status']}"
        assert f_state["checks"]["ok"] is True
        assert label_calls.get(s) == 1, f"Bước label của {s} đã xong ở vòng 1 thì vòng retry không được gọi lại!"

    # Kiểm tra nhánh dừng ngay khi lỗi không thể hồi phục (hết sạch RPD toàn bộ key)
    shutil.copy(fixture, inp_dir / "M60009.docx")
    exhausted_calls = {"n": 0}

    class ExhaustedClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            exhausted_calls["n"] += 1
            raise LLMError("Toàn bộ API key đã hết hạn mức RPD trong ngày.")

    mgr_exh = BatchManager(
        cfg,
        files_resolver=lambda _c: svc.resolve_files(),
        client_factory=lambda c, force_mock=False: ExhaustedClient(c),
    )
    mgr_exh.start(["M60009"], concurrency=1, use_mock=True)
    deadline = _real_time.monotonic() + 10.0
    while _real_time.monotonic() < deadline and mgr_exh.status()["active"]:
        _real_time.sleep(0.03)

    st_exh = mgr_exh.status()
    assert st_exh["done_count"] == 0
    assert st_exh["err_count"] == 1
    assert "M60009" in st_exh["errors"]
    assert st_exh["retry_round"] == 0
    assert exhausted_calls["n"] == 1


def test_bug_060_suspicious_confirmed_valid_auto_enqueued_in_active_batch_and_merged_start(
    tmp_path, monkeypatch, make_docx
):
    """BUG-060 (2): Khi batch đang chạy mà người dùng duyệt file nghi hủy thành 'Hợp lệ'
    (qua POST /api/file/<stem>/suspicious-decision hoặc gọi thêm /api/batch/start),
    file đó phải tự động được xếp vào hàng đợi batch đang chạy và xử lý xong tới 'da_co_nhap'
    trước khi batch kết thúc."""
    from pathlib import Path
    import shutil
    import threading
    import time as _real_time

    from tomtat.config import load_config
    from tomtat.llm import MockClient
    from tomtat.services.file_service import FileService
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()

    shutil.copy(fixture, inp_dir / "M60101.docx")
    susp_sents = [
        f"Tài liệu tham khảo trực tuyến số {i} phục vụ kiểm tra dữ liệu tại đường dẫn https://example.com/item/{i} trong hệ thống lưu trữ."
        for i in range(1, 9)
    ]
    make_docx(inp_dir / "S60102.docx", ["", " ".join(susp_sents), "AI ext", "AI abs"])
    make_docx(inp_dir / "S60103.docx", ["", " ".join(susp_sents), "AI ext", "AI abs"])

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    svc = FileService(cfg)
    # Khởi tạo 2 file nghi hủy chưa quyết định
    for s in ("S60102", "S60103"):
        svc.process(inp_dir / f"{s}.docx", MockClient(cfg), only_step="inspect")

    gate_ev = threading.Event()
    norm_started_ev = threading.Event()

    class GatedMockClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_key = Path(log_dir).parent.name if log_dir is not None else ""
            if stem_key == "M60101" and step == "label":
                norm_started_ev.set()
                gate_ev.wait(timeout=5.0)
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda c, force_mock=False: GatedMockClient(c)
    tc = app.test_client()

    # Bắt đầu batch với cả 3 file (1 file thường + 2 file nghi hủy)
    r_start = tc.post(
        "/api/batch/start",
        json={"stems": ["M60101", "S60102", "S60103"], "concurrency": 2, "mock": True},
    )
    assert r_start.status_code == 200
    d_start = r_start.get_json()
    assert d_start["ok"] is True
    assert set(d_start["skipped_suspicious"]) == {"S60102", "S60103"}

    assert norm_started_ev.wait(timeout=5.0), "M60101 phải bắt đầu chạy"

    # Trong lúc batch đang chạy M60101, người dùng bấm "✓ Xác nhận hợp lệ" cho S60102
    r_dec_a = tc.post("/api/file/S60102/suspicious-decision", json={"decision": "valid"})
    assert r_dec_a.status_code == 200
    d_dec_a = r_dec_a.get_json()
    assert d_dec_a["ok"] is True
    assert d_dec_a["enqueued_in_batch"] is True
    assert d_dec_a["batch_active"] is True

    # Với S60103, giả lập người dùng xác nhận hợp lệ trên đĩa (hoặc qua tiến trình khác) trước khi batch kết thúc
    svc.set_suspicious_decision("S60103", "valid")

    # Mở cổng cho M60101 chạy tiếp
    gate_ev.set()

    deadline = _real_time.monotonic() + 25.0
    while _real_time.monotonic() < deadline:
        st_b = tc.get("/api/batch/status").get_json()
        if not st_b["active"]:
            break
        _real_time.sleep(0.05)

    st_end = tc.get("/api/batch/status").get_json()
    assert st_end["active"] is False
    assert st_end["done_count"] == 3
    assert st_end["total"] == 3
    assert st_end["err_count"] == 0
    assert st_end["skipped_suspicious"] == []
    assert set(st_end["completed"]) == {"M60101", "S60102", "S60103"}

    for s in ("M60101", "S60102", "S60103"):
        ws = FileWorkspace(work_dir, inp_dir / f"{s}.docx")
        assert ws.load_state()["status"] == "da_co_nhap"


def test_bug_060_rerun_process_batch_cli_auto_retry_and_frontend_valid_suspicious_contract(
    tmp_path, monkeypatch
):
    """BUG-060 (3):
    - /api/file/<stem>/rerun, /api/process-batch và CLI cmd_process tự động thử lại khi gặp lỗi API tạm thời (status='loi'),
      giữ nguyên các bước đã xong từ lần thử trước (restart=False ở lượt retry).
    - Frontend batch.js (runPendingFiles, uploadFiles) lấy toàn bộ file chưa duyệt (không bị kẹt bởi bộ lọc #filter-status)
      và gửi kèm cả danh sách file nghi hủy lên /api/batch/start.
    - Frontend editor.js (submitSuspiciousDecision('valid'), rerunStep(step, targetStem)) tự động chạy AI ngay cho file nghi hủy
      vừa được xác nhận hợp lệ khi không có batch đang chạy, và truyền targetStem cố định tránh lệch file khi người dùng chuyển dòng."""
    import argparse
    from pathlib import Path
    import shutil

    from tomtat.cli import cmd_process
    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    inp_dir = tmp_path / "input"
    out_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    inp_dir.mkdir()
    out_dir.mkdir()
    work_dir.mkdir()
    shutil.copy(fixture, inp_dir / "M60201.docx")

    cfg = load_config()
    cfg["paths"].update({"input": str(inp_dir), "output": str(out_dir), "work": str(work_dir)})
    cfg["batch_auto_retries"] = 2
    cfg["parallel_label_extract"] = False
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    calls = {"label": 0, "abstract": 0}

    class FailOnceAbstractClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            calls[step] = calls.get(step, 0) + 1
            if step == "abstract" and calls["abstract"] == 1:
                raise LLMError("429 The query-per-second (QPS) limit has been exceeded.")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    monkeypatch.setattr(
        "tomtat.web.routes.process.make_client",
        lambda c, force_mock=False: FailOnceAbstractClient(c),
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_rerun = tc.post("/api/file/M60201/rerun", json={"step": "all", "mock": True})
    assert r_rerun.status_code == 200
    d_rerun = r_rerun.get_json()
    assert d_rerun["ok"] is True
    assert d_rerun["state"]["status"] == "da_co_nhap"
    assert calls["label"] == 1, "Lượt tự retry trong api_rerun phải dùng restart=False để không chạy lại bước label đã xong"
    assert calls["abstract"] >= 2

    # Kiểm tra CLI cmd_process tự phục hồi file lỗi tạm thời
    shutil.copy(fixture, inp_dir / "M60202.docx")
    cli_abs_calls = {"n": 0}

    class CliFlakyClient(MockClient):
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            stem_k = Path(log_dir).parent.name if log_dir is not None else ""
            if stem_k == "M60202" and step == "abstract":
                cli_abs_calls["n"] += 1
                if cli_abs_calls["n"] == 1:
                    raise LLMError("503 Service Unavailable")
            return super().generate_json(
                step,
                system,
                prompt,
                schema,
                log_dir=log_dir,
                attempt=attempt,
                context=context,
            )

    monkeypatch.setattr("tomtat.cli._build_client", lambda c, mock=False: CliFlakyClient(c))
    rc = cmd_process(
        argparse.Namespace(
            target=str(inp_dir / "M60202.docx"),
            workers=1,
            force=True,
            only=None,
            mock=True,
            ignore_mismatch=False,
            allow_suspicious=False,
        ),
        cfg,
    )
    assert rc == 0
    ws_cli = FileWorkspace(work_dir, inp_dir / "M60202.docx")
    assert ws_cli.load_state()["status"] == "da_co_nhap"

    # Kiểm tra hợp đồng mã nguồn JS trong batch.js và editor.js
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    editor_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "editor.js").read_text(encoding="utf-8")

    assert "const allUnapproved = sortFiles((store.FILES || []).filter((r) => !isApprovedStatus(r.status)));" in batch_js
    assert "const batchTargets = [...todo, ...suspBlockedStems.filter((s) => !todo.includes(s))];" in batch_js
    assert "export async function rerunStep(step, targetStem = null)" in editor_js
    assert "if (data.enqueued_in_batch)" in editor_js
    assert 'await rerunStep("all", stem);' in editor_js


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-061: Ưu tiên chất lượng tuyệt đối — dùng hết gemini-4-hydrogen (thử đủ mọi
#          key kể cả khi 503/timeout, trần 600s, không đóng băng outage/slow_step)
#          trước khi tạm chuyển 3.8/3.6, và TUYỆT ĐỐI không hạ xuống nhóm *-lite
#          cho label/extract/abstract chừng nào model non-lite vẫn còn RPD
#          (riêng bước judge G-Eval vẫn dùng *-lite).
# ═══════════════════════════════════════════════════════════════════════════════

def test_bug_061_quality_first_hydrogen_503_rotates_all_keys_before_38_36_and_never_uses_lite(tmp_path, monkeypatch):
    """BUG-061 (1):
    1) Hợp đồng config.yaml: prioritize_primary_model_rpd=True, reserve_lite_until_non_lite_exhausted=True,
       max_errors_per_call='auto', judge vẫn dùng gemini-3.5-flash-lite -> gemini-3.1-flash-lite,
       parallel_label_extract=True; max_errors_per_call='auto' tự giãn theo số key (sync_keys cập nhật nóng).
    2) Với 10 key (> model_outage_threshold=3 và > max_transient_per_model=6):
       - Nếu 9/10 key trên Hydrogen bị 503 (gồm cả 503 chậm >= 35s) và key thứ 10 trả 200 OK ->
         vẫn thành công trên gemini-4-hydrogen, không đóng băng _model_outage_until.
       - Nếu TẤT CẢ 10/10 key Hydrogen đều bị 503 -> thử đủ 10 key Hydrogen (1 vòng, không lặp vòng 2),
         rồi tạm chuyển sang gemini-3.8-flash; lượt gọi kế tiếp VẪN bắt đầu từ gemini-4-hydrogen.
       - Nếu cả Hydrogen (10/10 key) và 3.8-flash (bão 503) đều lỗi -> tạm chuyển sang gemini-3.6-flash.
       - Nếu cả 3 model non-lite (Hydrogen, 3.8, 3.6) đều bị 503 trong khi vẫn còn RPD ->
         TUYỆT ĐỐI 0 lượt gọi xuống gemini-3.5-flash-lite / gemini-3.1-flash-lite,
         ném LLMError ghi rõ lý do và được batch_service xem là lỗi tạm thời có thể tự thử lại (BUG-060).
    """
    from types import SimpleNamespace
    import pytest
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError
    from tomtat.services.batch_service import _client_has_available_quota, _is_unrecoverable_batch_error

    vclock = {"t": 1_702_000_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    # 1. Hợp đồng config.yaml & auto max_errors_per_call
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["prioritize_primary_model_rpd"] is True
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["max_errors_per_call"] == "auto"
    assert g_raw["model_by_step"]["judge"] == "gemini-3.5-flash-lite"
    assert g_raw["fallback_models_by_step"]["judge"] == ["gemini-3.1-flash-lite"]
    assert raw_cfg["parallel_label_extract"] is True

    keys_38 = [f"AIzaBug61Scale_{i:04d}" for i in range(1, 39)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_38)
    cfg_scale = load_config()
    cfg_scale["paths"] = {"work": str(tmp_path / "work_scale")}
    c_scale = GeminiClient(cfg_scale, keys_38)
    assert c_scale._effective_max_errors_per_call() == 53  # max(20, 38 + 15)
    assert c_scale._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="label") == 600.0
    assert c_scale._compute_call_timeout_s("gemini-4-hydrogen", "s", "p", step="extract") == 600.0
    assert c_scale._ordered_models_for_call("label") == [
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"
    ]
    assert c_scale._ordered_models_for_call("judge") == [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"
    ]
    # Đồng bộ nóng thêm/bớt key tự cập nhật auto max_errors_per_call
    c_scale.sync_keys(keys_38 + ["AIzaBug61Scale_0039", "AIzaBug61Scale_0040"])
    assert c_scale._effective_max_errors_per_call() == 55

    # 2. Kịch bản 503 với 10 key (> model_outage_threshold=3 và > max_transient_per_model=6)
    keys_10 = [f"AIzaBug61Key_{i:04d}" for i in range(1, 11)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_10)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work_main")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0

    client = GeminiClient(cfg, keys_10)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[tuple[str, str]] = []
    mode = {"case": "9_503_then_ok"}

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        case = mode["case"]
        if case == "9_503_then_ok":
            if model_name == "gemini-4-hydrogen":
                if len([1 for m, _ in calls if m == "gemini-4-hydrogen"]) <= 9:
                    # Kể cả 503 chậm >= 35s cũng KHÔNG được đóng băng Hydrogen
                    vclock["t"] += 35.0 if len(calls) == 1 else 2.0
                    raise Err503("503 high demand")
                return '{"ok": "hydrogen_key_10"}', {}, "completed"
            return '{"ok": "unexpected_fb"}', {}, "completed"
        if case == "all_h_503_38_ok":
            if model_name == "gemini-4-hydrogen":
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            if model_name == "gemini-3.8-flash":
                return '{"ok": "from_38"}', {}, "completed"
            return '{"ok": "unexpected"}', {}, "completed"
        if case == "h_and_38_503_36_ok":
            if model_name in ("gemini-4-hydrogen", "gemini-3.8-flash"):
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            if model_name == "gemini-3.6-flash":
                return '{"ok": "from_36"}', {}, "completed"
            return '{"ok": "unexpected"}', {}, "completed"
        if case == "all_non_lite_503":
            if model_name in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
                vclock["t"] += 2.0
                raise Err503("503 high demand")
            # Nhóm *-lite cố tình trả OK nếu bị gọi nhầm
            return '{"ok": "MUST_NOT_USE_LITE"}', {}, "completed"
        return '{"ok": "hydrogen_recovered"}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 2a. 9/10 key Hydrogen bị 503 (gồm 503 chậm 35s), key #10 trả OK -> vẫn dùng Hydrogen!
    r_a = client.generate_json(step="abstract", system="s", prompt="p_61a", schema={})
    assert r_a.model == "gemini-4-hydrogen"
    assert r_a.data == {"ok": "hydrogen_key_10"}
    assert len(calls) == 10
    assert all(m == "gemini-4-hydrogen" for m, _ in calls)
    assert "gemini-4-hydrogen" not in client._model_outage_until
    assert "gemini-4-hydrogen" not in client._model_recovering

    # 2b. TẤT CẢ 10/10 key Hydrogen đều bị 503 -> quét đủ 10 key khác nhau trên Hydrogen rồi mới chuyển sang 3.8-flash
    calls.clear()
    mode["case"] = "all_h_503_38_ok"
    r_b = client.generate_json(step="label", system="s", prompt="p_61b", schema={})
    assert r_b.model == "gemini-3.8-flash"
    h_keys_tried = [k for m, k in calls if m == "gemini-4-hydrogen"]
    assert len(h_keys_tried) == 10
    assert set(h_keys_tried) == set(keys_10)
    assert [m for m, _ in calls][-1] == "gemini-3.8-flash"
    assert "gemini-4-hydrogen" not in client._model_outage_until

    # Lượt kế tiếp VẪN thử gemini-4-hydrogen đầu tiên (không bị đóng băng!)
    calls.clear()
    mode["case"] = "ok_all"
    r_b2 = client.generate_json(step="extract", system="s", prompt="p_61b2", schema={})
    assert r_b2.model == "gemini-4-hydrogen"
    assert [m for m, _ in calls] == ["gemini-4-hydrogen"]

    # 2c. Hydrogen (10/10 key) + 3.8-flash (3 lỗi 503 outage) -> rơi êm sang 3.6-flash (chưa đụng *-lite)
    calls.clear()
    mode["case"] = "h_and_38_503_36_ok"
    r_c = client.generate_json(step="abstract", system="s", prompt="p_61c", schema={})
    assert r_c.model == "gemini-3.6-flash"
    assert sum(1 for m, _ in calls if m == "gemini-4-hydrogen") == 10
    assert sum(1 for m, _ in calls if m == "gemini-3.8-flash") == 3
    assert sum(1 for m, _ in calls if "lite" in m) == 0

    # 2d. Cả 3 model non-lite đều 503 (vẫn còn RPD!) -> TUYỆT ĐỐI 0 lượt gọi *-lite, lỗi thuộc loại có thể retry batch
    client.unlock_quota()
    calls.clear()
    mode["case"] = "all_non_lite_503"
    with pytest.raises(LLMError) as exc_nl:
        client.generate_json(step="abstract", system="s", prompt="p_61d", schema={})
    assert sum(1 for m, _ in calls if "lite" in m) == 0
    assert sum(1 for m, _ in calls if m == "gemini-4-hydrogen") == 10
    assert sum(1 for m, _ in calls if m == "gemini-3.8-flash") >= 1
    assert sum(1 for m, _ in calls if m == "gemini-3.6-flash") >= 1
    assert "không hạ xuống nhóm *-lite" in str(exc_nl.value)
    assert _is_unrecoverable_batch_error(str(exc_nl.value)) is False
    assert _client_has_available_quota(client) is True


def test_bug_061_lite_unlocks_only_when_all_non_lite_exhausted_and_judge_keeps_lite(tmp_path, monkeypatch):
    """BUG-061 (2):
    1) Khi Hydrogen và 3.8-flash cạn RPD nhưng 3.6-flash vẫn còn 1 key -> vẫn khóa nhóm *-lite.
    2) Ngay khi key cuối cùng của 3.6-flash cạn RPD (429 daily) NGAY GIỮA LƯỢT GỌI ->
       tự động mở khóa gemini-3.5-flash-lite ngay trong chính lượt generate_json đó và thành công!
    3) Khi toàn bộ 3 model non-lite đều đã cạn RPD -> label/extract/abstract chạy mượt trên *-lite.
    4) Bước judge (G-Eval) LUÔN chạy trực tiếp trên gemini-3.5-flash-lite (0 lượt gọi non-lite),
       và khi 3.5-flash-lite bão 503 vẫn trượt nhanh sang gemini-3.1-flash-lite (không quét hết mọi key).
    5) Hot-reload sync_config bật prioritize_primary_model_rpd=True xóa sạch outage/slow cũ của Hydrogen.
    """
    from types import SimpleNamespace
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError

    vclock = {"t": 1_702_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-22")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug61Gate_{i:04d}" for i in range(1, 9)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["qps_global_cooldown_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 2.0
    cfg["gemini"]["backoff_max_s"] = 10.0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    class Err429Daily(Exception):
        status_code = 429

    # 1. Bước judge luôn dùng *-lite dù non-lite còn đầy RPD, và 503 trượt nhanh sang 3.1-flash-lite (3 lần)
    judge_calls: list[str] = []

    def judge_35_503_31_ok(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        judge_calls.append(model_name)
        if model_name == "gemini-3.5-flash-lite":
            vclock["t"] += 2.0
            raise Err503("503 high demand")
        return '{"relevance": 5, "coherence": 5, "consistency": 5, "fluency": 5, "issues": [], "summary": "ok"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", judge_35_503_31_ok)
    r_judge = client.generate_json(step="judge", system="s", prompt="p_judge_61", schema={})
    assert r_judge.model == "gemini-3.1-flash-lite"
    assert judge_calls == ["gemini-3.5-flash-lite"] * 3 + ["gemini-3.1-flash-lite"]
    assert all("lite" in m for m in judge_calls)

    # 2. Khóa cạn RPD Hydrogen & 3.8-flash và 7/8 key của 3.6-flash (chỉ còn đúng 1 key cuối keys[-1] trên 3.6-flash)
    client.unlock_quota()
    for k in keys:
        client._mark_exhausted(k, "gemini-4-hydrogen", reason="local_ok_rpd")
        client._mark_exhausted(k, "gemini-3.8-flash", reason="local_ok_rpd")
    for k in keys[:-1]:
        client._mark_exhausted(k, "gemini-3.6-flash", reason="local_ok_rpd")

    assert client._ordered_models_for_call("abstract") == [
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"
    ]

    # 2a. Key cuối của 3.6-flash bị 503 -> vẫn KHÔNG được nhảy xuống *-lite!
    calls_last: list[str] = []

    def last_36_503(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls_last.append(model_name)
        if model_name == "gemini-3.6-flash":
            raise Err503("503 high demand")
        return '{"ok": "MUST_NOT_CALL_LITE"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", last_36_503)
    with pytest.raises(LLMError):
        client.generate_json(step="abstract", system="s", prompt="p_last36_503", schema={})
    assert calls_last and all(m == "gemini-3.6-flash" for m in calls_last)

    # 2b. Key cuối của 3.6-flash chạm 429 daily quota (cạn RPD NGAY GIỮA LƯỢT GỌI) -> mở khóa *-lite ngay trong cùng lượt!
    calls_mid: list[str] = []

    def last_36_exhausts_mid_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls_mid.append(model_name)
        if model_name == "gemini-3.6-flash":
            raise Err429Daily("429 RESOURCE_EXHAUSTED: limit: 0 requests per day ('quota_limit_value': '0')")
        return '{"ok": "unlocked_lite_mid_call"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", last_36_exhausts_mid_call)
    r_mid = client.generate_json(step="abstract", system="s", prompt="p_mid_unlock", schema={})
    assert r_mid.model == "gemini-3.5-flash-lite"
    assert r_mid.data == {"ok": "unlocked_lite_mid_call"}
    assert calls_mid == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]

    # 3. Từ giờ trở đi mọi non-lite đã cạn -> label/extract/abstract chạy mượt thẳng sang *-lite
    assert "gemini-3.5-flash-lite" in client._ordered_models_for_call("label")
    calls_after: list[str] = []
    monkeypatch.setattr(
        client,
        "_call_once",
        lambda m, st, sy, pr, sc, client=None: (calls_after.append(m), ('{"ok": "lite_after"}', {}, "completed"))[1],
    )
    r_after = client.generate_json(step="label", system="s", prompt="p_after_exh", schema={})
    assert r_after.model == "gemini-3.5-flash-lite"
    assert calls_after == ["gemini-3.5-flash-lite"]

    # 4. Hot-reload sync_config chuyển prioritize_primary_model_rpd False -> True xóa sạch outage/slow cũ của Hydrogen
    cfg_hr = load_config()
    cfg_hr["paths"] = {"work": str(tmp_path / "work_hr")}
    cfg_hr["gemini"]["prioritize_primary_model_rpd"] = False
    c_hr = GeminiClient(cfg_hr, keys[:3])
    c_hr._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 300.0
    c_hr._model_recovering.add("gemini-4-hydrogen")
    c_hr._step_slow_model_until[("gemini-4-hydrogen", "label")] = vclock["t"] + 300.0
    cfg_hr["gemini"]["prioritize_primary_model_rpd"] = True
    c_hr.sync_config(cfg_hr)
    assert "gemini-4-hydrogen" not in c_hr._model_outage_until
    assert "gemini-4-hydrogen" not in c_hr._model_recovering
    assert ("gemini-4-hydrogen", "label") not in c_hr._step_slow_model_until



# ======================================================================
# BUG-062: Tách câu gặp emoji/bullet/thiếu dấu cách, cảnh báo mid_cut giả,
#          và tính năng tách câu thủ công + tách lại câu từ file .docx gốc
# ======================================================================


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

    # Giữ nguyên câu đầu tiên (kết thúc bằng dấu chấm hợp lệ) -> không báo mid_cut
    res_ok = CheckResult()
    check_extract(data, "Khi mình uống nước ép rau thấy sệt dần lại, béo béo.", cfg, res_ok)
    assert all(i.code != "mid_cut" for i in res_ok.issues)

    # Cắt lửng giữa câu (không có dấu kết câu) -> vẫn báo mid_cut
    res_cut = CheckResult()
    check_extract(data, "Khi mình uống nước ép rau thấy sệt dần lại", cfg, res_cut)
    assert any(i.code == "mid_cut" for i in res_cut.issues)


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


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-063: Hệ thống tự học tích lũy (3 phương án) + Đánh dấu file hủy thủ công
# ═══════════════════════════════════════════════════════════════════════════════

def test_bug_063_dynamic_few_shot_retrieval_large_history_and_backfill(tmp_path):
    """BUG-063 (1):
    - Lưu kho lịch sử vượt mốc cũ 15 ca sửa nhãn / 2 mẫu biên soạn (`approved_history` & `label_corrections`).
    - `format_label_memory` và `format_style_memory` dùng TF-IDF tiếng Việt chọn bài tương đồng nhất
      (không tự rò rỉ `exclude_stem`), vẫn giữ cấu trúc doc-first (BUG-059).
    - `backfill_memory_from_workspace` nạp bài cũ từ `work/` mà không cộng trùng `total_approved_learned`.
    """
    from tomtat.memory import (
        backfill_memory_from_workspace,
        format_label_memory,
        format_style_memory,
        load_memory,
        record_approved_sample,
    )
    from tomtat.prompts import PromptRenderer
    from tomtat.state import write_json_atomic

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Tạo 2 bài y tế/dinh dưỡng cũ nằm sâu ở đầu lịch sử (sẽ bị đẩy khỏi top 15 nếu dùng cửa sổ trượt cũ)
    old_health_samples = [
        (
            "S63_HEALTH_1",
            "báo chí - công luận",
            "khoa học",
            "Cơ chế chuyển hóa insulin và đường huyết ở bệnh nhân tiểu đường tuýp hai phụ thuộc vào chế độ dinh dưỡng giàu chất xơ hòa tan.",
            "Cơ chế chuyển hóa insulin và đường huyết ở bệnh nhân tiểu đường tuýp hai phụ thuộc chất xơ hòa tan.",
            "Chuyển hóa insulin ở bệnh nhân tiểu đường tuýp hai gắn chặt với chất xơ hòa tan.",
        ),
        (
            "S63_HEALTH_2",
            "sinh hoạt hằng ngày",
            "khoa học",
            "Nghiên cứu lâm sàng về huyết áp tâm thu, cholesterol máu và chuyển hóa đường huyết cho thấy vai trò thiết yếu của chế độ ăn Địa Trung Hải.",
            "Nghiên cứu lâm sàng về huyết áp tâm thu và đường huyết khẳng định vai trò chế độ ăn Địa Trung Hải.",
            "Chế độ ăn Địa Trung Hải cải thiện huyết áp tâm thu và đường huyết theo nghiên cứu lâm sàng.",
        ),
    ]
    for stem, ai_lbl, hum_lbl, body, ext, ab in old_health_samples:
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 40, "units": [{"id": 1, "para": 1, "text": body, "words": 40}]}],
            "budget": {"total_words": 40},
        }
        st = {
            "stem": stem,
            "label": {"value": hum_lbl, "model_label": ai_lbl, "confidence": "trung_binh"},
            "abstract": {"text": ab + " (bản AI cũ)"},
        }
        record_approved_sample(work_dir, units, st, hum_lbl, ext, ab)

    # 2. Ghi thêm 20 bài thể thao / công nghệ mới hơn hoàn toàn khác chủ đề
    for i in range(1, 21):
        stem = f"S63_SPORT_{i:02d}"
        body = (
            f"Giải bóng đá ngoại hạng vòng {i} chứng kiến bàn thắng phút bù giờ trên sân vận động "
            f"cùng bản hợp đồng chuyển nhượng tiền đạo và huấn luyện viên trưởng."
        )
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 35, "units": [{"id": 1, "para": 1, "text": body, "words": 35}]}],
            "budget": {"total_words": 35},
        }
        st = {
            "stem": stem,
            "label": {"value": "báo chí - công luận", "model_label": "chính luận", "confidence": "thap"},
            "abstract": {"text": f"Tóm tắt bóng đá vòng {i}."},
        }
        record_approved_sample(
            work_dir,
            units,
            st,
            "báo chí - công luận",
            body,
            f"Vòng {i} giải bóng đá ngoại hạng có bàn thắng phút bù giờ.",
        )

    # 3. Thêm 3 bài khoa học về vật lý thiên văn mới hơn (không liên quan y tế)
    for i in range(1, 4):
        stem = f"S63_ASTRO_{i:02d}"
        body = (
            f"Kính thiên văn không gian quan sát hố đen siêu khối lượng và sóng hấp dẫn trong thiên hà xa xôi lần {i}."
        )
        units = {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": 28, "units": [{"id": 1, "para": 1, "text": body, "words": 28}]}],
            "budget": {"total_words": 28},
        }
        st = {
            "stem": stem,
            "label": {"value": "khoa học", "model_label": "khoa học", "confidence": "cao"},
            "abstract": {"text": f"Hố đen và sóng hấp dẫn lần {i}."},
        }
        record_approved_sample(work_dir, units, st, "khoa học", body, f"Kính thiên văn quan sát hố đen lần {i}.")

    mem = load_memory(work_dir)
    assert mem["total_approved_learned"] == 25
    assert len(mem["approved_history"]) == 25
    assert len(mem["label_corrections"]) == 22  # vượt mốc cũ 15 ca

    # 4. Truy xuất cho văn bản y tế mới -> PHẢI kéo được S63_HEALTH_1 & S63_HEALTH_2 lên đầu!
    health_query = (
        "Cơ chế chuyển hóa insulin, đường huyết và huyết áp tâm thu ở người bệnh tiểu đường tuýp hai "
        "khi áp dụng chế độ dinh dưỡng giàu chất xơ hòa tan."
    )
    lbl_mem = format_label_memory(work_dir, query_text=health_query, exclude_stem="S63_NEW")
    assert "S63_HEALTH_1" in lbl_mem
    assert "S63_HEALTH_2" in lbl_mem
    # Không tự rò rỉ exclude_stem khi chạy lại chính bài đó
    lbl_mem_excl = format_label_memory(work_dir, query_text=health_query, exclude_stem="S63_HEALTH_1")
    assert "S63_HEALTH_1" not in lbl_mem_excl

    # format_style_memory cho phong cách 'khoa học' với query y tế phải chọn đúng 2 bài y tế thay vì 2 bài thiên văn mới hơn!
    st_mem = format_style_memory(work_dir, "khoa học", query_text=health_query, exclude_stem="S63_NEW", n_docs=1)
    assert "S63_HEALTH_1" in st_mem
    assert "S63_HEALTH_2" in st_mem
    assert "S63_ASTRO_03" not in st_mem

    # Kiểm tra bất biến BUG-059 (doc-first) khi render label.md có learned_label_memory
    cfg = load_config()
    renderer = PromptRenderer(cfg.prompts_dir)
    rendered_lbl = renderer.render(
        "label.md",
        docs=[{"n": 1, "words": 30}],
        source_text=health_query,
        learned_label_memory=lbl_mem,
    )
    assert rendered_lbl.index(health_query[:40]) < rendered_lbl.index("S63_HEALTH_1")

    # 5. Backfill từ thư mục work/<stem>/ cũ
    old_dir = work_dir / "S63_LEGACY_DONE"
    old_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(old_dir / "units.json", {
        "file": "S63_LEGACY_DONE.docx",
        "docs": [{"n": 1, "words": 45, "units": [{"id": 1, "para": 1, "text": "Quyết định ban hành nội quy quy chế làm việc tại cơ quan hành chính nhà nước theo đúng thẩm quyền.", "words": 20}]}],
        "budget": {"total_words": 45},
    })
    write_json_atomic(old_dir / "state.json", {
        "stem": "S63_LEGACY_DONE",
        "status": "da_xuat",
        "label": {"value": "hành chính - công vụ", "model_label": "khoa học", "confidence": "cao"},
        "extract": {"text": "Quyết định ban hành nội quy làm việc tại cơ quan hành chính nhà nước."},
        "abstract": {"text": "Cơ quan hành chính ban hành nội quy làm việc theo thẩm quyền."},
    })
    bf1 = backfill_memory_from_workspace(work_dir)
    assert bf1["imported_approved"] == 1
    assert bf1["summary"]["history_count"] == 26
    # Tổng total_approved_learned không cộng đúp sai lệch (vẫn >= 26)
    bf2 = backfill_memory_from_workspace(work_dir)
    assert bf2["imported_approved"] == 0
    assert bf2["summary"]["history_count"] == 26


def test_bug_063_manual_discard_and_adaptive_suspicious_learning_and_calibration(tmp_path, make_docx):
    """BUG-063 (2):
    1) Đánh dấu hủy thủ công trên file bình thường (`is_suspicious=False`):
       - Lưu bền `suspicious_decision='invalid'` & `suspicious_note` qua `sync_suspicious_state` / API.
       - Chặn chạy AI (rerun, batch), chặn `approve_and_export`, phản ánh đúng ở `/api/files`.
       - Hoàn tác (`decision=''`) mở khóa trở lại và xóa khỏi lịch sử học nghi hủy.
    2) Tự học đối chiếu (Contrastive Similarity):
       - Sau khi đánh dấu hủy 2 file rác kiểu mới (không dính luật cứng), file mới cùng kiểu tự động bị gắn cờ
         `[Học từ bài đã hủy]` và chặn tự động; trong khi bài trading/tài chính bình thường vẫn sạch (BUG-001).
    3) Hiệu chỉnh luật mềm (Calibration):
       - Đánh dấu `valid` 6 lần cho luật mềm `url_dump` -> lần thứ 7 tự động hạ luật mềm (hết báo oan).
       - Luật cứng `too_short` (< 35 từ) TUYỆT ĐỐI không bao giờ bị hạ dù bấm `valid` 6 lần.
       - Gọi `/api/memory/suspicious/reset-calibration` -> luật mềm bật lại bình thường.
    """
    from tomtat.memory import load_memory
    from tomtat.services import FileService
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
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)

    normal_text = (
        "Hầu hết các trader chuyên nghiệp không giao dịch với áp lực tâm lý quá lớn vì họ luôn tuân thủ kỷ luật quản lý vốn. "
        "Bạn cần tích lũy một lịch sử giao dịch đủ dài trên thị trường tài chính trước khi nâng quy mô đầu tư thực tế. "
        "Việc ghi chép nhật ký phân tích thị trường giúp giảm thiểu sai lầm cảm tính trong các phiên biến động mạnh."
    )
    make_docx(tmp_path / "input" / "S63001.docx", ["", normal_text, "AI ext", "AI abs"])

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1. File bình thường ban đầu KHÔNG nghi hủy
    d0 = tc.get("/api/file/S63001").get_json()
    assert d0["state"]["is_suspicious"] is False
    assert d0["state"]["suspicious_decision"] == ""

    # Đánh dấu hủy thủ công kèm lý do
    r_inv = tc.post(
        "/api/file/S63001/suspicious-decision",
        json={"decision": "invalid", "note": "Quảng cáo / Spam / Biên lai"},
    )
    assert r_inv.status_code == 200
    inv_body = r_inv.get_json()
    assert inv_body["suspicious_decision"] == "invalid"
    assert inv_body["manual_discard"] is True
    assert inv_body["state"]["suspicious_decision"] == "invalid"
    assert inv_body["state"]["suspicious_note"] == "Quảng cáo / Spam / Biên lai"

    # Reload lại file vẫn bảo toàn quyết định hủy thủ công
    d1 = tc.get("/api/file/S63001").get_json()
    assert d1["state"]["is_suspicious"] is False
    assert d1["state"]["suspicious_decision"] == "invalid"
    assert d1["state"]["suspicious_note"] == "Quảng cáo / Spam / Biên lai"

    rows = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows["S63001.docx"]["suspicious_decision"] == "invalid"
    assert rows["S63001.docx"]["manual_discard"] is True
    assert rows["S63001.docx"]["suspicious_blocked"] is True

    # Chặn chạy AI (rerun + batch) và chặn duyệt xuất
    assert tc.post("/api/file/S63001/rerun", json={"step": "all", "mock": True}).status_code == 400
    b_res = tc.post("/api/batch/start", json={"stems": ["S63001"], "mock": True}).get_json()
    assert b_res["ok"] is False
    assert b_res["all_suspicious_blocked"] is True

    svc = FileService(cfg)
    app_res = svc.approve_and_export(
        "S63001", "sinh hoạt hằng ngày", normal_text[:100], "Quản lý vốn và kỷ luật tâm lý khi giao dịch."
    )
    assert app_res["ok"] is False
    assert "HỦY BÀI" in app_res["error"]

    # Đã lưu vào suspicious_history
    assert any(h["stem"] == "S63001" and h["decision"] == "invalid" for h in load_memory(cfg.work_dir)["suspicious_history"])

    # Hoàn tác (bỏ đánh dấu hủy) -> mở khóa hoàn toàn và xóa khỏi suspicious_history
    r_undo = tc.post("/api/file/S63001/suspicious-decision", json={"decision": ""})
    assert r_undo.status_code == 200
    assert r_undo.get_json()["suspicious_decision"] == ""
    assert not any(h["stem"] == "S63001" for h in load_memory(cfg.work_dir)["suspicious_history"])
    rows_undo = {r["file"]: r for r in tc.get("/api/files").get_json()["files"]}
    assert rows_undo["S63001.docx"]["suspicious_blocked"] is False

    # 2. Tự học đối chiếu (Contrastive Similarity): dạy 2 bài spam quảng cáo mới không dính luật cứng
    spam_1 = (
        "Xả kho siêu khuyến mãi giảm giá sốc cuối tuần cho toàn bộ khách hàng đặt mua combo mỹ phẩm dưỡng trắng da cao cấp. "
        "Inbox ngay số điện thoại để nhận mã giảm giá freeship toàn quốc và quà tặng kèm theo đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu phát hiện hàng giả hàng nhái, số lượng ưu đãi có hạn dành cho khách đăng ký sớm."
    )
    spam_2 = (
        "Siêu khuyến mãi xả kho giảm giá sốc cuối tuần cho khách hàng đặt mua combo mỹ phẩm dưỡng trắng da chính hãng. "
        "Nhắn tin inbox số điện thoại để nhận mã giảm giá freeship toàn quốc cùng nhiều quà tặng hấp dẫn trong hôm nay. "
        "Hoàn tiền gấp đôi nếu phát hiện hàng nhái, số lượng ưu đãi có hạn chỉ áp dụng cho khách chốt đơn sớm nhất."
    )
    spam_new = (
        "Khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da cao cấp chính hãng. "
        "Inbox để lại số điện thoại nhận ngay mã freeship toàn quốc và quà tặng đi kèm cho mọi đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu hàng giả, số lượng ưu đãi rất có hạn cho khách đặt mua sớm."
    )
    make_docx(tmp_path / "input" / "S63010.docx", ["", spam_1, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63011.docx", ["", spam_2, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63012.docx", ["", spam_new, "AI ext", "AI abs"])
    make_docx(tmp_path / "input" / "S63022.docx", ["", normal_text, "AI ext", "AI abs"])

    # Trước khi dạy, S63012 chưa dính luật cứng
    assert tc.get("/api/file/S63012").get_json()["state"]["is_suspicious"] is False

    # Đánh dấu hủy thủ công S63010 & S63011
    tc.post("/api/file/S63010/suspicious-decision", json={"decision": "invalid", "note": "Quảng cáo / Spam"})
    tc.post("/api/file/S63011/suspicious-decision", json={"decision": "invalid", "note": "Quảng cáo / Spam"})

    # Bây giờ S63012 tự động bị phát hiện bởi tầng tự học `[Học từ bài đã hủy]` và chặn chạy AI!
    d_spam_new = tc.get("/api/file/S63012").get_json()
    assert d_spam_new["state"]["is_suspicious"] is True
    assert any("[Học từ bài đã hủy]" in r for r in d_spam_new["state"]["suspicious_reasons"])
    assert tc.post("/api/file/S63012/rerun", json={"step": "all", "mock": True}).status_code == 400

    # Bài trading/tài chính bình thường S63022 vẫn hoàn toàn sạch (không báo oan - BUG-001)
    d_clean = tc.get("/api/file/S63022").get_json()
    assert d_clean["state"]["is_suspicious"] is False
    assert d_clean["state"]["suspicious_reasons"] == []

    # 3. Hiệu chỉnh luật mềm `url_dump` (>= 6 lần báo nhầm -> tự hạ) và bảo vệ luật cứng `too_short`
    for idx in range(1, 7):
        url_doc = " ".join(
            f"Nguồn tư liệu tham khảo học thuật số {j} cho chuyên đề {idx} tại https://edu.example.org/doc/{idx}/{j} trình bày chi tiết."
            for j in range(1, 7)
        )
        stem = f"S63U{idx:02d}"
        make_docx(tmp_path / "input" / f"{stem}.docx", ["", url_doc, "AI ext", "AI abs"])
        assert tc.get(f"/api/file/{stem}").get_json()["state"]["is_suspicious"] is True
        r_v = tc.post(f"/api/file/{stem}/suspicious-decision", json={"decision": "valid", "enqueue_batch": False})
        assert r_v.status_code == 200
        assert r_v.get_json()["suspicious_decision"] == "valid"

    # File thứ 7 cùng dạng `url_dump` -> luật mềm đã tự hạ nên KHÔNG còn chặn oan!
    url_doc_7 = " ".join(
        f"Nguồn tư liệu tham khảo học thuật số {j} cho chuyên đề mới tại https://edu.example.org/doc/7/{j} trình bày chi tiết."
        for j in range(1, 7)
    )
    make_docx(tmp_path / "input" / "S63U07.docx", ["", url_doc_7, "AI ext", "AI abs"])
    d_u7 = tc.get("/api/file/S63U07").get_json()
    assert d_u7["state"]["is_suspicious"] is False

    # Kiểm tra luật cứng `too_short` (< 35 từ): dù đánh dấu valid 6 lần vẫn KHÔNG BAO GIỜ bị tắt!
    for idx in range(1, 7):
        stem = f"S63T{idx:02d}"
        make_docx(tmp_path / "input" / f"{stem}.docx", ["", f"Câu ngắn số {idx} chỉ vài từ.", "AI ext", "AI abs"])
        tc.post(f"/api/file/{stem}/suspicious-decision", json={"decision": "valid", "enqueue_batch": False})
    make_docx(tmp_path / "input" / "S63T07.docx", ["", "Đoạn siêu ngắn bảy từ thôi.", "AI ext", "AI abs"])
    assert tc.get("/api/file/S63T07").get_json()["state"]["is_suspicious"] is True

    # Reset hiệu chỉnh -> S63U07 bị phát hiện lại bởi `url_dump`
    r_rst = tc.post("/api/memory/suspicious/reset-calibration", json={})
    assert r_rst.status_code == 200
    assert tc.get("/api/file/S63U07").get_json()["state"]["is_suspicious"] is True


def test_bug_063_distill_rules_flash_lite_only_api_and_prompt_injection(tmp_path, monkeypatch):
    """BUG-063 (3):
    - `config.yaml` khóa cứng `distill_rules` vào `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`
      (0 RPD lên Hydrogen / 3.8 / 3.6 kể cả khi `reserve_lite_until_non_lite_exhausted=True`).
    - API `/api/memory`, `/api/memory/distill`, `/api/memory/rules`, `/api/memory/suspicious/delete`
      hoạt động đầy đủ và chèn quy tắc vào `format_label_memory` & `format_style_memory` theo cờ `enabled`.
    """
    import yaml
    from tomtat.llm import GeminiClient
    from tomtat.memory import format_label_memory, format_style_memory, record_approved_sample
    from tomtat.web import create_app

    # 1. Hợp đồng config.yaml & định tuyến GeminiClient
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["model_by_step"]["distill_rules"] == "gemini-3.5-flash-lite"
    assert g_raw["fallback_models_by_step"]["distill_rules"] == ["gemini-3.1-flash-lite"]
    # Không phá vỡ assertion BUG-036 / BUG-051 trên thinking_level
    assert g_raw["thinking_level"] == {"label": "low", "extract": "medium", "abstract": "medium", "judge": "low"}

    keys = ["AIzaBug63Key_0001", "AIzaBug63Key_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)
    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    client = GeminiClient(cfg, keys)
    assert client.models_chain_for_step("distill_rules") == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    # Kể cả khi reserve_lite_until_non_lite_exhausted=True và Hydrogen còn full RPD,
    # bước distill_rules chỉ chạy trên Flash-Lite, tuyệt đối không đụng Hydrogen/3.8/3.6
    ordered = client._ordered_models_for_call("distill_rules")
    assert ordered == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # 2. Luồng Web API đầy đủ với mock client
    units = {
        "file": "S63D01.docx",
        "docs": [{"n": 1, "words": 30, "units": [{"id": 1, "para": 1, "text": "Mình chia sẻ kinh nghiệm cá nhân khi học ngoại ngữ mỗi buổi sáng ở nhà.", "words": 15}]}],
        "budget": {"total_words": 30},
    }
    st = {
        "stem": "S63D01",
        "label": {"value": "sinh hoạt hằng ngày", "model_label": "báo chí - công luận", "confidence": "trung_binh"},
        "abstract": {"text": "Bản AI cũ hơi dài dòng."},
    }
    record_approved_sample(
        cfg.work_dir,
        units,
        st,
        "sinh hoạt hằng ngày",
        "Mình chia sẻ kinh nghiệm cá nhân khi học ngoại ngữ mỗi sáng.",
        "Chia sẻ kinh nghiệm học ngoại ngữ buổi sáng tại nhà.",
    )

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    r_info = tc.get("/api/memory")
    assert r_info.status_code == 200
    info_json = r_info.get_json()
    assert info_json["distill_model_chain"] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert info_json["history_count"] == 1

    r_dist = tc.post("/api/memory/distill", json={"mock": True})
    assert r_dist.status_code == 200
    dist_json = r_dist.get_json()
    assert dist_json["ok"] is True
    assert len(dist_json["summary"]["distilled_rules"]["label_rules"]) >= 1
    assert len(dist_json["summary"]["distilled_rules"]["abstract_rules"]) >= 1

    # Chỉnh sửa quy tắc thủ công & bật áp dụng -> phải xuất hiện trong format_label_memory & format_style_memory
    r_save = tc.post(
        "/api/memory/rules",
        json={
            "enabled": True,
            "label_rules": ["Quy tắc nhãn tùy chỉnh 63: bài tâm sự xưng mình/tôi -> sinh hoạt hằng ngày."],
            "abstract_rules": ["Quy tắc biên soạn tùy chỉnh 63: giữ nguyên số liệu gốc."],
        },
    )
    assert r_save.status_code == 200
    lbl_prompt_mem = format_label_memory(cfg.work_dir, query_text="Mình tâm sự chuyện học tập")
    abs_prompt_mem = format_style_memory(cfg.work_dir, "sinh hoạt hằng ngày", query_text="kinh nghiệm học tập")
    assert "Quy tắc nhãn tùy chỉnh 63" in lbl_prompt_mem
    assert "Quy tắc biên soạn tùy chỉnh 63" in abs_prompt_mem

    # Tắt cờ enabled -> quy tắc ngừng chèn vào prompt
    tc.post("/api/memory/rules", json={"enabled": False})
    assert "Quy tắc nhãn tùy chỉnh 63" not in format_label_memory(cfg.work_dir, query_text="Mình tâm sự")
    assert "Quy tắc biên soạn tùy chỉnh 63" not in format_style_memory(cfg.work_dir, "sinh hoạt hằng ngày")


def test_bug_063_frontend_manual_discard_and_memory_modal_contract():
    """BUG-063 (4): Kiểm tra hợp đồng HTML/CSS/JS cho nút Đánh dấu hủy thủ công & Hộp thoại Bộ nhớ học,
    bảo toàn 4 nút `.ai-rerun-bar` (BUG-057) và kiểm thử runtime Node ESM trên `sidebar.js`."""
    import re
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    html = (PROJECT_ROOT / "src" / "tomtat" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    css = (static_dir / "app.css").read_text(encoding="utf-8")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    editor_js = (static_dir / "modules" / "editor.js").read_text(encoding="utf-8")
    modals_js = (static_dir / "modules" / "modals.js").read_text(encoding="utf-8")

    # Giữ nguyên bất biến BUG-057 (đúng 4 nút data-rerun trong .ai-rerun-bar)
    rerun_btns = re.findall(r'data-rerun="([^"]+)"', html)
    assert rerun_btns == ["all", "from_extract", "from_abstract", "judge"]

    for token in ("btn-manual-discard", "btn-memory-modal", "mode-badge-clickable"):
        assert token in html, f"Thiếu {token} trong index.html"
    for cls in (".discard-modal-box", ".discard-chip", ".mem-modal-wrap", ".mem-rules-grid", ".mem-table"):
        assert cls in css, f"Thiếu {cls} trong app.css"
    assert "openManualDiscardModal" in app_js and "openManualDiscardModal" in editor_js
    assert "openMemoryModal" in app_js and "openMemoryModal" in modals_js
    assert "/api/memory/distill" in modals_js
    assert "/api/memory/backfill" in modals_js
    assert "/api/memory/rules" in modals_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elems = new Map([["filter-status", {{ value: "" }}]]);
globalThis.document = {{
  getElementById: (id) => elems.get(id) || null,
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ isRowSuspiciousBlocked, pendingFiles }} = await import("{modules_dir}/sidebar.js");

store.FILES = [
  {{ file: "S1.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "" }},
  {{ file: "S2.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "valid" }},
  {{ file: "S3.docx", status: "chua_xu_ly", is_suspicious: true, suspicious_decision: "invalid" }},
  {{ file: "S4.docx", status: "chua_xu_ly", is_suspicious: false, suspicious_decision: "" }},
  {{ file: "S5.docx", status: "chua_xu_ly", is_suspicious: false, suspicious_decision: "invalid", manual_discard: true }},
];

assert.equal(isRowSuspiciousBlocked(store.FILES[0]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[1]), false);
assert.equal(isRowSuspiciousBlocked(store.FILES[2]), true);
assert.equal(isRowSuspiciousBlocked(store.FILES[3]), false);
assert.equal(isRowSuspiciousBlocked(store.FILES[4]), true);

elems.get("filter-status").value = "__suspicious_invalid__";
assert.deepEqual(pendingFiles().map((r) => r.file).sort(), ["S3.docx", "S5.docx"]);
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test thất bại:\n{proc.stderr}\n{proc.stdout}"


def test_bug_064_skipped_log_display_not_shown_as_success():
    """BUG-064: Bản ghi log có status='skipped' (chưa từng gửi request tới Gemini API do key vừa cạn/khóa
    hoặc model vào outage/slow/QPS trong lúc chờ) tuyệt đối không được hiển thị nhầm là '✓ Thành công'
    với phản hồi '(trống)' trên hộp thoại Nhật ký gọi Gemini."""
    import shutil
    import subprocess

    static_dir = PROJECT_ROOT / "src" / "tomtat" / "web" / "static"
    modals_js = (static_dir / "modules" / "modals.js").read_text(encoding="utf-8")

    assert 'lg.status === "skipped"' in modals_js
    assert "formatSkippedLogLabels" in modals_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (static_dir / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

globalThis.document = {{
  getElementById: () => null,
  querySelectorAll: () => [],
  activeElement: null,
}};
globalThis.window = {{}};

const {{ buildLogSummaryHtml, buildLogBodyHtml }} = await import("{modules_dir}/modals.js");

const skippedRequeue = {{
  step: "extract",
  attempt: 1,
  net_try: 24,
  model: "gemini-4-hydrogen",
  key_label: "Key #25 (...EPgA)",
  started_at: "2026-11-23T00:41:11",
  in_progress: false,
  phase: "done",
  wait_s: 5.9,
  wait_reason: "dispatch_stagger",
  status: "skipped",
  action: "requeue_after_wait",
  prompt: "Nội dung prompt mẫu",
}};
const s1 = buildLogSummaryHtml(skippedRequeue);
const b1 = buildLogBodyHtml(skippedRequeue);
assert.ok(!s1.includes("Thành công"), "Không được báo Thành công cho log skipped");
assert.ok(s1.includes("Đã bỏ qua"), "Phải hiển thị nhãn Đã bỏ qua");
assert.ok(s1.includes("chờ 5.9s, chưa gửi API"), "Phải thể hiện thời gian chờ và chưa gửi API");
assert.ok(!b1.includes("(trống)"), "Không được hiển thị (trống) cho log skipped");
assert.ok(b1.includes("0 RPD"), "Phải nêu rõ không tốn request / 0 RPD");
assert.ok(b1.includes("Lý do bỏ qua (chưa gửi tới Gemini):"));

for (const [act, expectToken] of [
  ["fallback_model_outage", "tạm hạ nhiệt"],
  ["fallback_slow_model", "quá chậm"],
  ["fallback_qps_wait", "429 QPS"],
  ["unknown_skip_action", "bỏ qua"],
]) {{
  const lg = {{ ...skippedRequeue, action: act, wait_s: 0 }};
  const sh = buildLogSummaryHtml(lg);
  const bh = buildLogBodyHtml(lg);
  assert.ok(!sh.includes("Thành công"), `Không báo Thành công với action=${{act}}`);
  assert.ok(sh.includes("Đã bỏ qua"));
  assert.ok(bh.includes(expectToken), `Thiếu mô tả '${{expectToken}}' với action=${{act}}`);
}}

const okLog = {{
  step: "extract",
  attempt: 1,
  net_try: 34,
  model: "gemini-4-hydrogen",
  key_label: "Key #36 (...KTMA)",
  started_at: "2026-11-23T00:42:21",
  in_progress: false,
  phase: "done",
  duration_s: 32.46,
  status: "completed",
  response_text: '{{"selections": []}}',
}};
const sOk = buildLogSummaryHtml(okLog);
const bOk = buildLogBodyHtml(okLog);
assert.ok(sOk.includes("✓ Thành công"));
assert.ok(sOk.includes("32.46s"));
assert.ok(bOk.includes("selections"));
"""
    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert proc.returncode == 0, f"Node test BUG-064 thất bại:\n{proc.stderr}\n{proc.stdout}"


