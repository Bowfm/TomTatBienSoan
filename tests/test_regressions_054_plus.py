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

    # CSS & JS wiring (ô ghi chú AI mới ở BUG-074 nằm trong .ai-rerun-controls, giữ nguyên .ai-rerun-bar chỉ gồm các nút)
    assert ".ai-rerun-bar input" not in css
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
    # BUG-070: siết mạch ngắt 503 xuống threshold=1 và cooldown=180s (3p->6p->12p->15p) để tiết kiệm RPD khi Google tính 503 vào RPD
    assert int(g_raw["model_outage_threshold"]) == 1
    assert float(g_raw["model_outage_cooldown_s"]) == 180.0
    assert float(g_raw["model_outage_max_cooldown_s"]) == 900.0
    assert int(g_raw["max_503_retries_per_model"]) == 1
    assert g_raw["slow_step_threshold_s"] == {"label": 50, "extract": 100}
    assert float(g_raw["slow_step_cooldown_s"]) == 300.0
    assert raw_cfg["combine_label_extract"] is True
    assert raw_cfg["parallel_label_extract"] is False

    # Config.reload() nạp lại parallel_label_extract & combine_label_extract
    cfg_rl = load_config()
    cfg_rl["parallel_label_extract"] = True
    cfg_rl.reload()
    assert cfg_rl["parallel_label_extract"] is False
    assert cfg_rl["combine_label_extract"] is True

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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0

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
    cfg["combine_label_extract"] = False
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["combine_label_extract"] = False
    cfg["parallel_label_extract"] = True
    cfg["workers"] = 3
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
    cfg_can["combine_label_extract"] = False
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test half-open reopen & light timeout khi tắt ưu tiên model chính

    def _sub_cfg(sub_name: str) -> dict:
        return {**cfg, "paths": {"work": str(tmp_path / sub_name)}}

    # 1. Probe half-open 503 nhanh (< 30s) -> mở lại mạch ngay ở lần 1 (KHÔNG đốt 3 lần!)
    c_503 = GeminiClient(_sub_cfg("work_503"), keys)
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
    # (Mỗi kịch bản độc lập dùng thư mục work riêng vì BUG-070 đã lưu bền vững model_outages xuống đĩa)
    c_to = GeminiClient(_sub_cfg("work_to"), keys)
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
    c_lt = GeminiClient(_sub_cfg("work_lt"), keys)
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
    c_st = GeminiClient(_sub_cfg("work_st"), keys)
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
    c_mix = GeminiClient(_sub_cfg("work_mix"), keys)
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"
    cfg["gemini"]["model_outage_threshold"] = 3
    cfg["gemini"]["model_outage_cooldown_s"] = 90.0
    cfg["gemini"]["model_timeout_outage_threshold"] = 2
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180.0
    cfg["gemini"]["slow_step_threshold_s"] = {"label": 50.0, "extract": 75.0}
    cfg["gemini"]["slow_step_cooldown_s"] = 300.0
    cfg["gemini"]["adaptive_thinking_on_timeout"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = False  # test concurrent wave outage & slow probe khi tắt ưu tiên model chính

    def _sub_cfg_p(sub_name: str) -> dict:
        return {**cfg, "paths": {"work": str(tmp_path / sub_name)}}

    # 1. Abstract in-flight trên 4-hydrogen KHÔNG chặn label probe khi slow-step hồi phục
    c1 = GeminiClient(_sub_cfg_p("work_p1"), keys)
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
    c2 = GeminiClient(_sub_cfg_p("work_p2"), keys)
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
    # (Dùng thư mục work riêng vì BUG-070 lưu bền vững model_outages của c2 xuống đĩa)
    c3 = GeminiClient(_sub_cfg_p("work_p3"), keys)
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
    c4 = GeminiClient(_sub_cfg_p("work_p4"), keys[:1])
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
    c5 = GeminiClient(_sub_cfg_p("work_p5"), keys[:2])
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
    cfg["combine_label_extract"] = False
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
    cfg["combine_label_extract"] = False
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
    cfg["combine_label_extract"] = False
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

    # 1. Hợp đồng config.yaml (BUG-065/BUG-067: bật mạch ngắt đầu chuỗi, giữ reserve_lite_until_non_lite_exhausted=True)
    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["prioritize_primary_model_rpd"] is False
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["max_errors_per_call"] == 6
    assert g_raw["model_by_step"]["judge"] == "gemini-3.5-flash-lite"
    assert g_raw["fallback_models_by_step"]["judge"] == ["gemini-3.1-flash-lite"]
    assert raw_cfg["combine_label_extract"] is True

    keys_38 = [f"AIzaBug61Scale_{i:04d}" for i in range(1, 39)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys_38)
    cfg_scale = load_config()
    cfg_scale["paths"] = {"work": str(tmp_path / "work_scale")}
    cfg_scale["gemini"]["prioritize_primary_model_rpd"] = True
    cfg_scale["gemini"]["max_errors_per_call"] = "auto"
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"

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

    # 2c. Hydrogen (10/10 key) + 3.8-flash (BUG-070: 1 lỗi 503 kích hoạt mạch ngắt ngay) -> rơi êm sang 3.6-flash (chưa đụng *-lite)
    calls.clear()
    mode["case"] = "h_and_38_503_36_ok"
    r_c = client.generate_json(step="abstract", system="s", prompt="p_61c", schema={})
    assert r_c.model == "gemini-3.6-flash"
    assert sum(1 for m, _ in calls if m == "gemini-4-hydrogen") == 10
    assert sum(1 for m, _ in calls if m == "gemini-3.8-flash") == 1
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
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True
    cfg["gemini"]["prioritize_primary_model_rpd"] = True
    cfg["gemini"]["max_errors_per_call"] = "auto"

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    class Err429Daily(Exception):
        status_code = 429

    # 1. Bước judge luôn dùng *-lite dù non-lite còn đầy RPD, và 503 trượt ngay sang 3.1-flash-lite sau 1 lần (BUG-070)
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
    assert judge_calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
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

    # 2a. Key cuối của 3.6-flash bị 503 -> vẫn KHÔNG được nhảy xuống *-lite (và kích hoạt hạ nhiệt 180s cho 3.6-flash)!
    calls_last: list[str] = []

    def last_36_503(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls_last.append(model_name)
        if model_name == "gemini-3.6-flash":
            raise Err503("503 high demand")
        return '{"ok": "MUST_NOT_CALL_LITE"}', {}, "completed"

    monkeypatch.setattr(client, "_call_once", last_36_503)
    with pytest.raises(LLMError):
        client.generate_json(step="abstract", system="s", prompt="p_last36_503", schema={})
    assert calls_last == ["gemini-3.6-flash"]

    # 2b. Sau khi hết hạ nhiệt 180s (BUG-070), key cuối của 3.6-flash chạm 429 daily quota (cạn RPD NGAY GIỮA LƯỢT GỌI)
    #     -> mở khóa *-lite ngay trong cùng lượt!
    vclock["t"] += 200.0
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
    assert g_raw["thinking_level"] == {
        "label": "low",
        "extract": "medium",
        "label_extract": "medium",
        "abstract": "medium",
        "judge": "low",
    }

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




# ═══════════════════════════════════════════════════════════════════════════════
# BUG-065: Phòng chống triệt để Warned/Suspended trên Gemini Free Tier (0 đồng)
# ═══════════════════════════════════════════════════════════════════════════════

def test_bug_065_sticky_key_drains_first_key_and_no_hop_on_transient(tmp_path, monkeypatch):
    """BUG-065 (1):
    - Ở chế độ `key_selection_strategy='sticky'`, mọi lượt gọi OK bám chặt Key #1 (không xoay vòng sang Key #2/#3).
    - Với `hop_key_on_transient=False`, gặp 503 hoặc 429 QPS tuyệt đối KHÔNG nhảy sang Key #2:
      thử lại tối đa max_retries lần trên chính Key #1 rồi tạm hạ model dự phòng trên CÙNG Key #1.
    """
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaStickyKey_0001", "AIzaStickyKey_0002", "AIzaStickyKey_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["max_retries"] = 2
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    seen_calls: list[tuple[str, str]] = []
    mode = {"val": "ok"}

    class Err503(Exception):
        status_code = 503

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        seen_calls.append((model_name, cur_k))
        if mode["val"] == "503_h" and model_name == "gemini-4-hydrogen":
            raise Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    # 1. 4 lượt gọi OK liên tiếp đều phải bám duy nhất Key #1
    for i in range(4):
        r = client.generate_json(step="abstract", system="s", prompt=f"p{i}", schema={})
        assert r.model == "gemini-4-hydrogen"
    assert len(seen_calls) == 4
    assert {k for _, k in seen_calls} == {keys[0]}

    # 2. Gặp 503 trên gemini-4-hydrogen -> thử lại đúng 2 lần trên Key #1 rồi rơi sang gemini-3.8-flash CŨNG trên Key #1
    seen_calls.clear()
    mode["val"] = "503_h"
    r2 = client.generate_json(step="abstract", system="s", prompt="p_503", schema={})
    assert r2.model == "gemini-3.8-flash"
    assert {k for _, k in seen_calls} == {keys[0]}
    assert seen_calls == [
        ("gemini-4-hydrogen", keys[0]),
        ("gemini-4-hydrogen", keys[0]),
        ("gemini-3.8-flash", keys[0]),
    ]


def test_bug_065_rpd_soft_cap_stops_at_19_non_lite_and_490_lite(tmp_path, monkeypatch):
    """BUG-065 (2) (đã cập nhật bỏ ngưỡng mềm theo yêu cầu): mặc định `rpd_soft_cap_margin` = 0
    để dừng ở đúng 100% quota (`20/20` OK cho non-lite và `500/500` OK cho lite) rồi chuyển sang Key #2;
    khi người dùng cấu hình margin > 0 vẫn trừ đúng đệm an toàn."""
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaSoftCap_0001", "AIzaSoftCap_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0

    client = GeminiClient(cfg, keys)
    assert client._effective_rpd_stop_limit("gemini-4-hydrogen") == 20
    assert client._effective_rpd_stop_limit("gemini-3.8-flash") == 20
    assert client._effective_rpd_stop_limit("gemini-3.5-flash-lite") == 500
    assert client._effective_rpd_stop_limit("gemini-3.1-flash-lite") == 500

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    used_keys: list[str] = []

    def fake_call_once(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        used_keys.append(getattr(c_ref, "_tls_call_key").value)
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    for i in range(21):
        client.generate_json(step="abstract", system="s", prompt=f"doc{i}", schema={})

    # Đủ 20 lượt đầu dùng Key #1 rồi khóa local_ok_rpd; lượt thứ 21 chuyển sạch sang Key #2
    assert used_keys[:20] == [keys[0]] * 20
    assert used_keys[20] == keys[1]
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "local_ok_rpd"

    # Nếu người dùng vẫn chủ động cấu hình margin > 0 trong config thì vẫn tôn trọng
    cfg_custom = load_config()
    cfg_custom["paths"] = {"work": str(tmp_path / "work_custom")}
    cfg_custom["gemini"]["rpd_soft_cap_margin"] = {"default_non_lite": 1, "default_lite": 10}
    client_custom = GeminiClient(cfg_custom, keys)
    assert client_custom._effective_rpd_stop_limit("gemini-4-hydrogen") == 19
    assert client_custom._effective_rpd_stop_limit("gemini-3.5-flash-lite") == 490


def test_bug_065_anti_sweep_trips_and_aborts_batch_on_two_keys(tmp_path, monkeypatch):
    """BUG-065 (3): Cầu dao Anti-Sweep ngắt ngay khi >= 2 key khác nhau bị 429_zero_quota trong cùng cửa sổ,
    bảo vệ tuyệt đối Key #3, dừng ngay toàn bộ BatchManager (0 auto-retry), và hỗ trợ reset qua API."""
    import shutil
    import time as _t
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAntiSweepError
    from tomtat.services.batch_service import BatchManager
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaSweep_0001", "AIzaSweep_0002", "AIzaSweep_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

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
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 2

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class ErrZeroQ(Exception):
        status_code = 429

    touched: list[str] = []

    def fake_zero_q(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        k = getattr(c_ref, "_tls_call_key").value
        touched.append(k)
        raise ErrZeroQ(
            "Quota exceeded for quota metric 'API requests' and limit 'Request limit per minute for a region' "
            "'quota_limit_value': '0'"
        )

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_zero_q)

    with pytest.raises(LLMAntiSweepError):
        client.generate_json(step="label_extract", system="s", prompt="p", schema={})

    # Key #3 tuyệt đối không bị chạm tới!
    assert touched == [keys[0], keys[1]]
    assert keys[2] not in touched
    st_as = client.get_anti_sweep_status()
    assert st_as["tripped"] is True
    assert st_as["affected_keys_count"] == 2

    # BatchManager bắt LLMAntiSweepError -> dừng ngay toàn bộ batch (không chạy file 2, không auto-retry)
    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    shutil.copy(fixture, inp_dir / "M65001.docx")
    shutil.copy(fixture, inp_dir / "M65002.docx")

    mgr = BatchManager(cfg, client_factory=lambda c, force_mock=False: client)
    mgr.start(["M65001", "M65002"], concurrency=1, use_mock=False)
    deadline = _t.monotonic() + 10.0
    while _t.monotonic() < deadline and mgr.status().get("active"):
        _t.sleep(0.05)
    assert mgr.status().get("active") is False
    assert mgr.stop_requested is True
    assert mgr.retry_round == 0
    assert "M65001" in mgr.errors
    assert "Anti-Sweep" in mgr.errors["M65001"]

    # Reset qua API /api/rpd/reset-anti-sweep
    monkeypatch.setattr("tomtat.services.batch_service._CACHED_CLIENT", client)
    monkeypatch.setattr("tomtat.services.batch_service._CACHED_KEYS", list(keys))
    app = create_app(cfg, mock=False)
    tc = app.test_client()
    r_rst = tc.post("/api/rpd/reset-anti-sweep", json={})
    assert r_rst.status_code == 200
    assert client.get_anti_sweep_status()["tripped"] is False


def test_bug_065_persistent_zero_quota_quarantines_after_two_cycles(tmp_path, monkeypatch):
    """BUG-065 (4): Key bị 429_zero_quota trên >= 2 chu kỳ ngày khác nhau tự động được đưa vào disabled_keys.json."""
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient
    from tomtat.llm.base import _load_disabled_keys

    cur_day = {"d": "2026-11-22"}
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: cur_day["d"])
    keys = ["AIzaPersistZQ_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["persistent_zero_quota_cycles"] = 2
    cfg["gemini"]["anti_sweep_zero_quota_threshold"] = 0

    client = GeminiClient(cfg, keys)
    with client._key_lock:
        client._quarantine_zero_quota_key_unlocked(keys[0], "gemini-4-hydrogen", "quota_limit_value=0 day 1")
    assert keys[0] not in _load_disabled_keys(tmp_path / "work")

    # Chu kỳ ngày thứ 2 tiếp tục bị zero_quota -> tự cách ly bền vững!
    cur_day["d"] = "2026-11-23"
    with client._key_lock:
        client._quarantine_zero_quota_key_unlocked(keys[0], "gemini-4-hydrogen", "quota_limit_value=0 day 2")
    dis = _load_disabled_keys(tmp_path / "work")
    assert keys[0] in dis
    assert dis[keys[0]]["kind"] == "persistent_zero_quota"


def test_bug_065_combined_label_extract_and_config_ui_contract(tmp_path):
    """BUG-065 (5):
    - `process_file` với `combine_label_extract=True` và `judge.enabled=False` chỉ gọi 2 lượt AI
      (`label_extract` + `abstract`) thay vì 4, giữ nguyên đầy đủ dữ liệu nhãn & trích chọn.
    - Xác nhận hợp đồng `config.yaml`, `get_key_rpd_details` và `modals.js`.
    """
    import shutil
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import MockClient, get_key_rpd_details
    from tomtat.pipeline import process_file

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert raw_cfg["combine_label_extract"] is True
    assert raw_cfg["parallel_label_extract"] is False
    assert raw_cfg["batch_auto_retries"] == 1
    assert raw_cfg["judge"]["enabled"] is False
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False
    assert g_raw["rpd_soft_cap_margin"] == {"default_non_lite": 0, "default_lite": 0}
    assert g_raw["anti_sweep_zero_quota_threshold"] == 2
    assert g_raw["persistent_zero_quota_cycles"] == 2
    assert g_raw["max_errors_per_call"] == 6

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    inp = tmp_path / "input" / "M54629.docx"
    inp.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(PROJECT_ROOT / "samples" / "M54629.docx", inp)

    mock_client = MockClient(cfg)
    out = process_file(inp, cfg, mock_client, force=True)
    assert out["state"]["status"] == "da_co_nhap"
    assert mock_client.calls == ["label_extract", "abstract"]
    assert out["state"]["label"]["value"]
    assert out["state"]["extract"]["text"]
    assert out["state"]["abstract"]["text"]
    assert out["state"]["judge"] is None

    # Cảnh báo quá nhiều key (> 3) trong get_key_rpd_details + hợp đồng modals.js
    details = get_key_rpd_details(cfg, api_keys=[f"AIzaTooMany_{i:04d}" for i in range(1, 6)])
    assert details["safety_mode"] == "sticky"
    assert details["too_many_keys_warning"] is True
    assert "anti_sweep" in details
    modals_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
    assert "/api/rpd/reset-anti-sweep" in modals_js
    assert "too_many_keys_warning" in modals_js


def test_bug_066_explicit_daily_rpd_429_exhausts_immediately_without_three_strikes(tmp_path, monkeypatch):
    """BUG-066: Lỗi 429 hết RPD ngày (vd 'limit: 20 requests per day on Free Tier') phải khóa NGAY cặp (key, model)
    ở lần đầu tiên (bỏ cơ chế chờ 3 lần), không gọi lại key đó trên model đó nữa (kể cả sau restart),
    và không đặt cooldown lây sang model fallback khác của cùng key."""
    import json
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBug66Key_0001", "AIzaBug66Key_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["max_rounds_per_model"] = 3
    cfg["gemini"]["max_errors_per_call"] = 0
    cfg["gemini"]["key_selection_strategy"] = "round_robin"
    cfg["gemini"]["hop_key_on_transient"] = True

    client = GeminiClient(cfg, keys)
    client_map = {}

    def fake_get(k):
        return client_map.setdefault(k, object())

    class RateLimitError(Exception):
        status_code = 429

    calls: list[tuple[str, str]] = []
    exact_err = (
        "Error code: 429 - {'error': {'message': "
        "'Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier). "
        "Please retry in 11h51m46s or upgrade your tier at https://ai.dev/rate-limit.', "
        "'code': 'too_many_requests'}}"
    )

    def fake_call_once(model_name, step, system, prompt, schema, client=None):
        k = next(key for key, obj in client_map.items() if obj is client)
        calls.append((model_name, k))
        if model_name == "gemini-4-hydrogen" and k == keys[0]:
            raise RateLimitError(exact_err)
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(client, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client, "_call_once", fake_call_once)

    log_dir = tmp_path / "work" / "S66" / "logs"
    res = client.generate_json(step="abstract", system="sys", prompt="p1", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-4-hydrogen"
    # Key #1 chỉ bị gọi ĐÚNG 1 lần trên gemini-4-hydrogen rồi chuyển sang Key #2 thành công
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-4-hydrogen", keys[1])]
    # Key #1 bị khóa NGAY LẬP TỨC trên gemini-4-hydrogen với reason=429_daily, không cần chờ 3 lần
    assert (keys[0], "gemini-4-hydrogen") in client._exhausted
    assert client._exhausted_meta[(keys[0], "gemini-4-hydrogen")]["reason"] == "429_daily"
    assert (keys[0], "gemini-4-hydrogen") not in client._idle_429_strikes
    assert (keys[0], "gemini-4-hydrogen") not in client._pair_cooldown
    # Không làm ảnh hưởng model fallback khác của Key #1 và không đặt key-wide cooldown
    assert (keys[0], "gemini-3.8-flash") not in client._exhausted
    assert client._key_cooldown.get(keys[0], 0.0) == 0.0

    # Log ghi nhận mark_exhausted_rpd ngay ở lần lỗi đầu tiên
    log_items = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("*.json"))]
    err_logs = [d for d in log_items if d.get("status") == "error"]
    assert len(err_logs) == 1
    assert err_logs[0]["action"] == "mark_exhausted_rpd"
    assert err_logs[0]["strikes_429"] == 1

    # Gọi thêm lần nữa & sau khi reload client từ đĩa -> tuyệt đối không gọi lại (key_1, gemini-4-hydrogen)
    calls.clear()
    client_reloaded = GeminiClient(cfg, keys)
    monkeypatch.setattr(client_reloaded, "_get_or_create_client", fake_get)
    monkeypatch.setattr(client_reloaded, "_call_once", fake_call_once)
    client_reloaded._model_cursor["gemini-4-hydrogen"] = 0
    res2 = client_reloaded.generate_json(step="abstract", system="sys", prompt="p2", schema={})
    assert res2.model == "gemini-4-hydrogen"
    assert calls == [("gemini-4-hydrogen", keys[1])]


# ---------------------------------------------------------------------------
# BUG-067: SSE Streaming + Idle Timeout (300s) + Dead-Stream Circuit Breaker + workers=2 sticky
# ---------------------------------------------------------------------------

def test_bug_067_streaming_assembles_text_ignores_thoughts_uses_idle_httpx_timeout(tmp_path, monkeypatch):
    """BUG-067: Khi use_streaming=True, interactions.create được gọi với stream=True và
    httpx.Timeout(read=stream_idle_timeout_s); đọc từng chunk SSE (bỏ qua thought delta, ghép text delta,
    lấy usage/status từ interaction.completed), đóng stream sạch và tôn trọng hủy giữa chừng."""
    import threading
    import pytest
    try:
        import httpx2 as _httpx_mod
    except ImportError:
        import httpx as _httpx_mod
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMCancelledError, bind_cancel_event

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["use_streaming"] = True
    cfg["gemini"]["stream_idle_timeout_s"] = 300
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0

    keys = ["AIzaBug67_Stream_0001"]
    client = GeminiClient(cfg, keys)

    captured_kwargs = []
    closed_flags = []

    class FakeSSEStream:
        def __init__(self, events):
            self._events = list(events)

        def __iter__(self):
            return iter(self._events)

        def close(self):
            closed_flags.append(True)

    usage_obj = SimpleNamespace(
        total_input_tokens=100,
        total_output_tokens=20,
        total_thought_tokens=500,
        total_cached_tokens=0,
        total_tokens=620,
    )
    events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="i1", status="in_progress")),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="thought", thought="thinking...")),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text='{"ok": ')),
        SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="true}")),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="i1", status="completed", usage=usage_obj),
        ),
    ]

    class FakeInteractions:
        def create(self, *, stream=False, timeout=None, **kwargs):
            captured_kwargs.append({"stream": stream, "timeout": timeout, **kwargs})
            return FakeSSEStream(events)

    fake_sdk = SimpleNamespace(interactions=FakeInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sdk)

    res = client.generate_json(step="abstract", system="sys", prompt="prompt", schema={})
    assert res.data == {"ok": True}
    assert res.usage["total_thought_tokens"] == 500
    assert res.usage["total_tokens"] == 620
    assert closed_flags == [True]
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["stream"] is True
    assert captured_kwargs[0]["store"] is False
    assert isinstance(captured_kwargs[0]["timeout"], _httpx_mod.Timeout)
    assert captured_kwargs[0]["timeout"].read == 300.0

    # Hủy giữa luồng SSE phải dừng ngay và đóng stream
    cancel_ev = threading.Event()
    cancel_ev.set()
    with bind_cancel_event(cancel_ev):
        with pytest.raises(LLMCancelledError):
            client.generate_json(step="abstract", system="sys", prompt="prompt2", schema={})


def test_bug_067_dead_stream_timeout_opens_circuit_breaker_and_config_contract(tmp_path, monkeypatch):
    """BUG-067:
    - Hợp đồng config.yaml: use_streaming=True, stream_idle_timeout_s=300,
      prioritize_primary_model_rpd=False, reserve_lite_until_non_lite_exhausted=True,
      workers=2, max_workers=3, key_selection_strategy='sticky', hop_key_on_transient=False.
    - Khi một lượt stream im bặt quá 300s (APITimeoutError thật), phải mở mạch ngắt outage
      ngay ở lần đầu (không chờ retry lần 2 trên model đang chết) và các lượt sau nhảy thẳng
      sang model non-lite khỏe kế tiếp (3.6-flash), tuyệt đối không rớt xuống *-lite.
    """
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert raw_cfg["workers"] == 2
    assert raw_cfg["max_workers"] == 3
    assert g_raw["use_streaming"] is True
    assert g_raw["stream_idle_timeout_s"] == 300
    assert g_raw["prioritize_primary_model_rpd"] is False
    assert g_raw["reserve_lite_until_non_lite_exhausted"] is True
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-23")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["backoff_base_s"] = 0.1
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180

    keys = ["AIzaBug67_Dead_0001", "AIzaBug67_Dead_0002"]
    client = GeminiClient(cfg, keys)

    calls = []

    class APITimeoutError(Exception):
        pass

    class FakeSSEStream:
        def __init__(self, text):
            self._text = text

        def __iter__(self):
            yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text=self._text))
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="ok1", status="completed", usage=None),
            )

        def close(self):
            pass

    class FakeInteractions:
        def create(self, *, stream=False, timeout=None, **kwargs):
            m = kwargs["model"]
            calls.append((m, stream))
            if m == "gemini-3.8-flash":
                raise APITimeoutError("Request timed out. This is a client-side timeout.")
            return FakeSSEStream('{"style": "bao-chi", "ids": [1]}')

    fake_sdk = SimpleNamespace(interactions=FakeInteractions())
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: fake_sdk)

    # Lượt 1: 3.8-flash chết stream -> trượt NGAY sau đúng 1 lần timeout sang 3.6-flash (không retry lần 2 trên 3.8-flash!)
    res1 = client.generate_json(step="label_extract", system="sys", prompt="doc 1", schema={})
    assert res1.model == "gemini-3.6-flash"
    assert calls == [("gemini-3.8-flash", True), ("gemini-3.6-flash", True)]
    assert "gemini-3.8-flash" in client._model_outage_until

    # Lượt 2: vì 3.8-flash đang trong mạch ngắt outage -> nhảy thẳng sang 3.6-flash ngay lập tức (0 lần gọi 3.8-flash)
    calls.clear()
    res2 = client.generate_json(step="label_extract", system="sys", prompt="doc 2", schema={})
    assert res2.model == "gemini-3.6-flash"
    assert calls == [("gemini-3.6-flash", True)]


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


# ---------------------------------------------------------------------------
# BUG-070: Fail-Fast 503 sau 1 lần gọi, leo thang 3p->6p->12p->15p, chặn bắn mù
#          khi toàn bộ model outage, tạm nghỉ Batch & hiển thị bão 503 trên UI
# ---------------------------------------------------------------------------

def test_bug_070_503_fail_fast_single_attempt_escalating_cooldown_and_conn_error_separation(tmp_path, monkeypatch):
    """BUG-070 (1):
    - Mặc định config.yaml: model_outage_threshold=1, max_503_retries_per_model=1,
      model_outage_cooldown_s=180, model_outage_max_cooldown_s=900,
      all_outage_inline_wait_s=45, allow_lite_on_all_non_lite_outage=False.
    - 1 lần 503 trên gemini-4-hydrogen (sticky key) lập tức trượt sang gemini-3.8-flash
      (chỉ tốn ĐÚNG 1 RPD, không đốt 2-3 lần) và mở mạch ngắt 180s.
    - Các lượt tiếp theo trong thời gian hạ nhiệt bỏ qua 4-hydrogen (0 RPD thừa).
    - Chuỗi probe half-open liên tiếp dính 503 leo thang 180s -> 360s -> 720s -> 900s (mỗi lần 1 probe),
      và reset sạch strikes về 0 ngay khi 4-hydrogen trả 200 OK.
    - Lỗi kết nối cục bộ ConnectionError (0 RPD) KHÔNG mở mạch ngắt 3 phút cho model.
    """
    from types import SimpleNamespace
    import yaml
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert int(g_raw["max_503_retries_per_model"]) == 1
    assert int(g_raw["model_outage_threshold"]) == 1
    assert float(g_raw["model_outage_cooldown_s"]) == 180.0
    assert float(g_raw["model_outage_max_cooldown_s"]) == 900.0
    assert float(g_raw["all_outage_inline_wait_s"]) == 45.0
    assert g_raw["allow_lite_on_all_non_lite_outage"] is False
    assert g_raw["key_selection_strategy"] == "sticky"
    assert g_raw["hop_key_on_transient"] is False

    vclock = {"t": 1_702_000_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = [f"AIzaBug70Key_{i:04d}" for i in range(1, 16)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[tuple[str, str]] = []
    mode = {"h": "503", "conn_once": False}

    def fake_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        calls.append((model_name, cur_k))
        if model_name == "gemini-4-hydrogen":
            if mode["conn_once"]:
                mode["conn_once"] = False
                raise ConnectionError("Local connection reset by peer")
            if mode["h"] == "503":
                vclock["t"] += 0.6
                raise Err503("Error code: 503 - {'error': {'message': 'gemini-4-hydrogen is currently experiencing high demand', 'code': 'service_unavailable'}}")
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", fake_call)

    # 1. Đợt 1: 1 lần 503 trên 4-hydrogen -> trượt NGAY sang 3.8-flash trên CÙNG Key #1 và mở mạch 180s
    r1 = client.generate_json(step="abstract", system="s", prompt="p1", schema={})
    assert r1.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 1
    cd1 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 175.0 <= cd1 <= 181.0

    # 2. Trong lúc 4-hydrogen đang hạ nhiệt -> bỏ qua hẳn 4-hydrogen (0 RPD thừa)
    calls.clear()
    vclock["t"] += 30.0
    r_mid = client.generate_json(step="abstract", system="s", prompt="p_mid", schema={})
    assert r_mid.model == "gemini-3.8-flash"
    assert calls == [("gemini-3.8-flash", keys[0])]

    # 3. Hết 180s -> probe 2 vẫn 503 -> chỉ tốn ĐÚNG 1 RPD -> leo thang 360s
    calls.clear()
    vclock["t"] += 155.0
    r2 = client.generate_json(step="abstract", system="s", prompt="p2", schema={})
    assert r2.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 2
    cd2 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 355.0 <= cd2 <= 361.0

    # 4. Hết 360s -> probe 3 vẫn 503 -> leo thang 720s
    calls.clear()
    vclock["t"] += 365.0
    r3 = client.generate_json(step="abstract", system="s", prompt="p3", schema={})
    assert r3.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 3
    cd3 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 715.0 <= cd3 <= 721.0

    # 5. Hết 720s -> probe 4 vẫn 503 -> chạm trần 900s (15 phút)
    calls.clear()
    vclock["t"] += 725.0
    r4 = client.generate_json(step="abstract", system="s", prompt="p4", schema={})
    assert r4.model == "gemini-3.8-flash"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-3.8-flash", keys[0])]
    assert client._model_outage_strikes["gemini-4-hydrogen"] == 4
    cd4 = client._model_outage_until["gemini-4-hydrogen"] - vclock["t"]
    assert 895.0 <= cd4 <= 901.0

    # 6. Hết 900s -> 4-hydrogen khỏe lại (200 OK) -> reset strikes = 0 và dùng lại bình thường
    calls.clear()
    vclock["t"] += 905.0
    mode["h"] = "ok"
    r_ok = client.generate_json(step="abstract", system="s", prompt="p_ok", schema={})
    assert r_ok.model == "gemini-4-hydrogen"
    assert client._model_outage_strikes.get("gemini-4-hydrogen", 0) == 0
    assert "gemini-4-hydrogen" not in client._model_outage_until

    # 7. Lỗi kết nối cục bộ ConnectionError (0 RPD) -> retry sạch trên 4-hydrogen, KHÔNG mở outage 3 phút
    calls.clear()
    mode["conn_once"] = True
    r_conn = client.generate_json(step="abstract", system="s", prompt="p_conn", schema={})
    assert r_conn.model == "gemini-4-hydrogen"
    assert calls == [("gemini-4-hydrogen", keys[0]), ("gemini-4-hydrogen", keys[0])]
    assert "gemini-4-hydrogen" not in client._model_outage_until


def test_bug_070_all_models_outage_blocks_blind_calls_persists_restart_and_optional_lite(tmp_path, monkeypatch):
    """BUG-070 (2):
    - Tái hiện chính xác kịch bản log 02:58:38: cả 3 model non-lite (4-hydrogen, 3.8-flash, 3.6-flash)
      đều dính 503 khi reserve_lite_until_non_lite_exhausted=True & allow_lite_on_all_non_lite_outage=False:
      * Lượt 1 chỉ tốn đúng 1 + 1 + 1 = 3 RPD (không bao giờ thử lại lần 2 trên model đang 503, không rớt *-lite)
        và ném LLMAllModelsOutageError kèm retry_after_s ~ 180s.
      * Lượt 2 gọi ngay sau đó tốn ĐÚNG 0 request (chặn tuyệt đối bắn mù vào model đang outage).
      * Khi khởi tạo GeminiClient mới (mô phỏng restart server), trạng thái model_outages được khôi phục
        từ quota_exhausted.json -> vẫn 0 request mù; unlock_quota(model='gemini-3.6-flash') xóa đúng outage của 3.6-flash.
      * Khi còn <= all_outage_inline_wait_s (45s), hệ thống chờ gọn rồi thả đúng 1 probe.
      * Khi bật allow_lite_on_all_non_lite_outage=True, tạm mượn gemini-3.5-flash-lite trong lúc cả 3 non-lite outage.
    """
    from types import SimpleNamespace
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError

    vclock = {"t": 1_702_100_000.0}
    fake_time = SimpleNamespace(
        time=lambda: vclock["t"],
        monotonic=lambda: vclock["t"],
        sleep=lambda s: vclock.__setitem__("t", vclock["t"] + max(0.0, float(s))),
    )
    monkeypatch.setattr("tomtat.llm.gemini.time", fake_time)
    monkeypatch.setattr("tomtat.llm.base.time", fake_time)
    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    keys = ["AIzaBug70AllOut_0001", "AIzaBug70AllOut_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["min_interval_s"] = 0.0
    cfg["gemini"]["rpm_limits"] = {}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())

    class Err503(Exception):
        status_code = 503

    calls: list[str] = []
    healthy_models: set[str] = set()

    def fake_call(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        calls.append(model_name)
        if model_name in healthy_models:
            return '{"ok": true}', {}, "completed"
        raise Err503(f"Error code: 503 - {model_name} is currently experiencing high demand")

    monkeypatch.setattr(client, "_call_once", fake_call)

    # 1. Cả 3 non-lite cùng 503 -> chỉ tốn ĐÚNG 1+1+1=3 RPD (không retry lần 2, không rớt *-lite)
    with pytest.raises(LLMAllModelsOutageError) as exc1:
        client.generate_json(step="abstract", system="s", prompt="p_all_out_1", schema={})
    assert calls == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    assert 170.0 <= exc1.value.retry_after_s <= 185.0
    assert set(exc1.value.outage_models) == {"gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"}

    # 2. Lượt 2 sau 10s -> ĐÚNG 0 request gửi ra Google (chặn tuyệt đối bắn mù vào model đang outage)
    calls.clear()
    vclock["t"] += 10.0
    with pytest.raises(LLMAllModelsOutageError) as exc2:
        client.generate_json(step="abstract", system="s", prompt="p_all_out_2", schema={})
    assert calls == []
    assert 160.0 <= exc2.value.retry_after_s <= 175.0

    # 3. Restart server (tạo GeminiClient mới từ quota_exhausted.json) -> vẫn nhớ cả 3 model đang outage (0 request!)
    reloaded = GeminiClient(cfg, keys)
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(reloaded, "_call_once", fake_call)
    with pytest.raises(LLMAllModelsOutageError):
        reloaded.generate_json(step="abstract", system="s", prompt="p_after_restart", schema={})
    assert calls == []

    # 4. Mở khóa riêng gemini-3.6-flash qua unlock_quota(model=...) -> chạy ngay được 3.6-flash
    healthy_models.add("gemini-3.6-flash")
    assert reloaded.unlock_quota(key=None, model="gemini-3.6-flash") >= 1
    r_36 = reloaded.generate_json(step="abstract", system="s", prompt="p_unlock_36", schema={})
    assert r_36.model == "gemini-3.6-flash"
    assert calls == ["gemini-3.6-flash"]

    # 5. Khi tất cả 3 model chỉ còn <= 25s (<= all_outage_inline_wait_s=45s) -> ngủ chờ gọn rồi thả đúng 1 probe
    calls.clear()
    reloaded._model_outage_until["gemini-4-hydrogen"] = vclock["t"] + 25.0
    reloaded._model_outage_until["gemini-3.8-flash"] = vclock["t"] + 40.0
    reloaded._model_outage_until["gemini-3.6-flash"] = vclock["t"] + 40.0
    reloaded._model_recovering.add("gemini-4-hydrogen")
    healthy_models.add("gemini-4-hydrogen")
    r_inline = reloaded.generate_json(step="abstract", system="s", prompt="p_inline_wait", schema={})
    assert r_inline.model == "gemini-4-hydrogen"
    assert calls == ["gemini-4-hydrogen"]

    # 6. Tùy chọn allow_lite_on_all_non_lite_outage=True -> tạm mượn 3.5-flash-lite khi cả 3 non-lite đang outage
    calls.clear()
    healthy_models.clear()
    healthy_models.add("gemini-3.5-flash-lite")
    cfg_lite = load_config()
    cfg_lite["paths"] = {"work": str(tmp_path / "work_opt_lite")}
    cfg_lite["gemini"]["min_interval_s"] = 0.0
    cfg_lite["gemini"]["rpm_limits"] = {}
    cfg_lite["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_lite["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg_lite["gemini"]["allow_lite_on_all_non_lite_outage"] = True
    c_lite = GeminiClient(cfg_lite, keys)
    monkeypatch.setattr(c_lite, "_get_or_create_client", lambda k: object())
    monkeypatch.setattr(c_lite, "_call_once", fake_call)
    r_lite = c_lite.generate_json(step="abstract", system="s", prompt="p_opt_lite", schema={})
    assert r_lite.model == "gemini-3.5-flash-lite"
    assert calls == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]


def test_bug_070_rerun_cooldown_batch_outage_pause_and_ui_contract(tmp_path, monkeypatch):
    """BUG-070 (3):
    - `api_rerun` không tự retry 0ms khi dính LLMAllModelsOutageError (tránh nhân đôi RPD 503),
      và tôn trọng `batch_retry_cooldown_s` khi retry lỗi tạm thời khác trên client có backoff_max > 0.5.
    - `BatchManager` tạm nghỉ thả file khi gặp `all_models_outage`, xuất `outage_pause_remaining_s`
      trong `status()`, và hoàn tất 100% file sau khi hết tạm nghỉ.
    - `get_key_rpd_details` trả về `model_outages` + trạng thái `in_outage` từng model; hợp đồng
      `modals.js` / `batch.js` / `app.css` hiển thị rõ trạng thái tạm nghỉ bão 503.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError, MockClient, get_key_rpd_details
    from tomtat.services.batch_service import BatchManager
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug70UI_0001", "AIzaBug70UI_0002"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 1
    cfg["batch_retry_cooldown_s"] = 0.05
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    shutil.copy(fixture, inp_dir / "M70001.docx")
    shutil.copy(fixture, inp_dir / "M70002.docx")

    # 1. api_rerun gặp LLMAllModelsOutageError -> KHÔNG auto-retry ngay lập tức (chỉ gọi đúng 1 lần!)
    rerun_calls = {"n": 0}

    class AlwaysAllOutageClient(MockClient):
        backoff_max = 10.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            rerun_calls["n"] += 1
            raise LLMAllModelsOutageError(
                "Toàn bộ model đang tạm nghỉ bão 503",
                retry_after_s=180.0,
                outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
            )

    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: AlwaysAllOutageClient(cfg))
    tc = app.test_client()
    r_err = tc.post("/api/file/M70001/rerun", json={"step": "all", "mock": False, "ignore_mismatch": True})
    assert r_err.status_code == 400
    assert rerun_calls["n"] == 1  # Không auto-retry 0ms!

    # 2. BatchManager gặp LLMAllModelsOutageError ở file 1 -> tạm nghỉ bão 503 rồi chạy tiếp hoàn tất cả 2 file
    batch_state = {"tripped": False, "saw_pause": False}

    class OneTimeOutageBatchClient(MockClient):
        backoff_max = 0.0  # để pause ngắn (<= 0.2s) trong unit test

        def generate_json(self, step, system, prompt, schema, **kwargs):
            if not batch_state["tripped"]:
                batch_state["tripped"] = True
                raise LLMAllModelsOutageError(
                    "Toàn bộ model đang tạm nghỉ bão 503",
                    retry_after_s=0.18,
                    outage_models=["gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    mgr = BatchManager(cfg, client_factory=lambda c, force_mock=False: OneTimeOutageBatchClient(cfg))
    mgr.start(["M70001", "M70002"], concurrency=1, use_mock=False)
    deadline = _t.monotonic() + 10.0
    while _t.monotonic() < deadline and mgr.status().get("active"):
        st_now = mgr.status()
        if st_now.get("outage_pause_remaining_s", 0) > 0 or mgr._outage_pause_until > _t.time():
            batch_state["saw_pause"] = True
        _t.sleep(0.02)
    final_st = mgr.status()
    assert final_st["active"] is False
    assert final_st["done_count"] == 2
    assert final_st["err_count"] == 0
    assert batch_state["saw_pause"] is True

    # 3. get_key_rpd_details & hợp đồng UI (modals.js, batch.js, app.css)
    live_cli = GeminiClient(cfg, keys)
    live_cli._model_outage_until["gemini-4-hydrogen"] = _t.time() + 150.0
    live_cli._model_outage_strikes["gemini-4-hydrogen"] = 2
    details = get_key_rpd_details(cfg, api_keys=keys, live_client=live_cli)
    assert any(mo["model"] == "gemini-4-hydrogen" and mo["strikes"] == 2 and mo["remaining_s"] > 0 for mo in details["model_outages"])
    h_row = next(m for m in details["models"] if m["model"] == "gemini-4-hydrogen")
    assert h_row["in_outage"] is True and h_row["outage_strikes"] == 2

    modals_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    app_css = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.css").read_text(encoding="utf-8")
    assert "rpd-outage-pill" in modals_js and "data-clear-outage-model" in modals_js
    assert "outage_pause_remaining_s" in batch_js
    assert ".rpd-outage-pill" in app_css


# ---------------------------------------------------------------------------
# BUG-071: Background Streaming (background=True + stream=True + last_event_id)
#          cho gemini-4-hydrogen & gemini-3.8-flash vượt trần 600s + tiến độ trực tiếp
# ---------------------------------------------------------------------------

def test_bug_071_background_streaming_reconnects_last_event_id_past_600s_and_cleans_up(tmp_path, monkeypatch):
    """BUG-071 (1):
    - Hợp đồng config.yaml: ưu tiên 4-hydrogen -> 3.8-flash -> 3.6-flash, giữ thinking_level=medium,
      bật background_execution='auto' với background_models=['gemini-4-hydrogen', 'gemini-3.8-flash'],
      background_min_wait_s=900, background_queue_timeout_s=300, use_streaming=True.
    - gemini-3.8-flash chạy Background Streaming (background=True, store=True, stream=True,
      thinking_summaries='auto', timeout_s=900.0); khi SSE gặp proxy deadline_exceeded sau 600s
      nhưng tác vụ nền trên server vẫn in_progress, phải nối lại bằng interactions.get(stream=True,
      last_event_id=...), ghép trọn JSON không trùng lặp, ghi tiến độ vào log và gọi delete (không cancel).
    - gemini-3.6-flash và *-lite giữ tiền cảnh (store=False, không background=True, không thinking_summaries).
    - Nếu model báo HTTP 400 không hỗ trợ background -> tự lùi êm về tiền cảnh stream=True, store=False;
      nếu báo 400 không hỗ trợ thinking_summaries -> tự thử lại bỏ thinking_summaries.
    """
    import json
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["model"] == "gemini-4-hydrogen"
    assert g_raw["fallback_models"].index("gemini-3.8-flash") < g_raw["fallback_models"].index("gemini-3.6-flash")
    assert g_raw["model_by_step"]["label_extract"] == "gemini-3.8-flash"
    assert g_raw["thinking_level"]["label_extract"] == "medium"
    assert g_raw["thinking_level"]["abstract"] == "medium"
    assert g_raw["use_streaming"] is True
    assert g_raw["background_execution"] == "never"  # BUG-076: mặc định chạy tiền cảnh cho mọi model; năng lực Background Streaming vẫn giữ nguyên khi bật auto
    assert g_raw["background_models"] == []
    assert g_raw["background_min_wait_s"] == 900
    assert g_raw["background_queue_timeout_s"] == 300

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    client = GeminiClient(cfg, ["AIzaBug71_BGStream_0001"])
    log_dir = tmp_path / "logs"

    create_calls = []
    get_calls = []
    cancelled_ids = []
    deleted_ids = []
    closed_streams = []

    class FakeSSEStream:
        def __init__(self, events, name):
            self._events = list(events)
            self._name = name

        def __iter__(self):
            return iter(self._events)

        def close(self):
            closed_streams.append(self._name)

    usage_obj = SimpleNamespace(
        total_input_tokens=10121,
        total_output_tokens=1864,
        total_thought_tokens=8864,
        total_cached_tokens=0,
        total_tokens=20849,
    )

    class FakeBGStreamInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            create_calls.append({
                "model": kwargs.get("model"),
                "stream": stream,
                "background": background,
                "store": store,
                "generation_config": dict(kwargs.get("generation_config") or {}),
                "timeout": timeout,
            })
            if kwargs.get("model") == "gemini-3.8-flash":
                return FakeSSEStream([
                    SimpleNamespace(
                        event_type="interaction.created",
                        event_id="ev_0",
                        interaction=SimpleNamespace(id="bg_38_1", status="in_progress"),
                    ),
                    SimpleNamespace(
                        event_type="step.start",
                        event_id="ev_1",
                        step=SimpleNamespace(type="thought"),
                    ),
                    SimpleNamespace(
                        event_type="step.delta",
                        event_id="ev_2",
                        delta=SimpleNamespace(
                            type="thought_summary",
                            content=SimpleNamespace(type="text", text="Đang phân tích cấu trúc bài..."),
                        ),
                    ),
                    SimpleNamespace(
                        event_type="step.start",
                        event_id="ev_3",
                        step=SimpleNamespace(type="model_output"),
                    ),
                    SimpleNamespace(
                        event_type="step.delta",
                        event_id="ev_4",
                        delta=SimpleNamespace(type="text", text='{"style": "khoa-hoc", '),
                    ),
                    # Giả lập proxy SSE chạm mốc 600s nhưng interaction nền vẫn đang chạy trên server
                    SimpleNamespace(
                        event_type="error",
                        error=SimpleNamespace(
                            code="deadline_exceeded",
                            message="Deadline expired before operation could complete.",
                        ),
                    ),
                ], "create_38")
            # 3.6-flash (tiền cảnh store=False)
            return FakeSSEStream([
                SimpleNamespace(
                    event_type="step.delta",
                    delta=SimpleNamespace(type="text", text='{"abstract": "ok 3.6", "note": ""}'),
                ),
                SimpleNamespace(
                    event_type="interaction.completed",
                    interaction=SimpleNamespace(id="fg_36_1", status="completed", usage=usage_obj),
                ),
            ], "create_36")

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            get_calls.append({"id": id, "stream": stream, "last_event_id": last_event_id})
            if not stream:
                return SimpleNamespace(id=id, status="in_progress")
            return FakeSSEStream([
                SimpleNamespace(
                    event_type="step.delta",
                    event_id="ev_5",
                    delta=SimpleNamespace(type="text", text='"ids": [1, 2]}'),
                ),
                SimpleNamespace(
                    event_type="interaction.completed",
                    event_id="ev_6",
                    interaction=SimpleNamespace(id=id, status="completed", usage=usage_obj),
                ),
            ], "reconn_38")

        def cancel(self, *, id, timeout=None):
            cancelled_ids.append(id)

        def delete(self, *, id, timeout=None):
            deleted_ids.append(id)

    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBGStreamInteractions()))

    # 1) label_extract gọi gemini-3.8-flash -> Background Streaming + tự nối lại qua last_event_id="ev_4"
    res = client.generate_json(step="label_extract", system="sys", prompt="prompt 38", schema={}, log_dir=log_dir, attempt=1)
    assert res.model == "gemini-3.8-flash"
    assert res.data == {"style": "khoa-hoc", "ids": [1, 2]}
    assert res.usage["total_tokens"] == 20849
    assert len(create_calls) == 1
    assert create_calls[0]["background"] is True
    assert create_calls[0]["store"] is True
    assert create_calls[0]["stream"] is True
    assert create_calls[0]["generation_config"].get("thinking_summaries") == "auto"
    assert create_calls[0]["generation_config"].get("thinking_level") == "medium"
    # Probe status + reconnect stream với đúng last_event_id="ev_4"
    assert any(g["id"] == "bg_38_1" and g["stream"] is False for g in get_calls)
    assert any(g["id"] == "bg_38_1" and g["stream"] is True and g["last_event_id"] == "ev_4" for g in get_calls)
    assert deleted_ids == ["bg_38_1"]
    assert cancelled_ids == []
    assert "create_38" in closed_streams and "reconn_38" in closed_streams

    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 1
    rec = json.loads(log_files[0].read_text(encoding="utf-8"))
    assert rec["background"] is True
    assert rec["stream"] is True
    assert rec["timeout_s"] == 900.0
    assert rec["stream_reconnects"] == 1
    assert rec["stream_text_chars"] > 0
    assert rec["stream_thought_chars"] > 0

    # 2) gemini-3.6-flash không nằm trong background_models -> giữ tiền cảnh store=False, không thinking_summaries
    cfg_36 = load_config()
    cfg_36["paths"] = {"work": str(tmp_path / "work36")}
    cfg_36["gemini"]["model"] = "gemini-3.6-flash"
    cfg_36["gemini"]["fallback_models"] = ["gemini-3.5-flash-lite"]
    cfg_36["gemini"]["backoff_base_s"] = 0.0
    cfg_36["gemini"]["backoff_max_s"] = 0.0
    cfg_36["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_36["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    create_calls.clear()
    cli36 = GeminiClient(cfg_36, ["AIzaBug71_FG36_0001"])
    monkeypatch.setattr(cli36, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeBGStreamInteractions()))
    res36 = cli36.generate_json(step="abstract", system="sys", prompt="prompt 36", schema={})
    assert res36.data == {"abstract": "ok 3.6", "note": ""}
    assert len(create_calls) == 1
    assert create_calls[0]["background"] is False
    assert create_calls[0]["store"] is False
    assert create_calls[0]["stream"] is True
    assert "thinking_summaries" not in create_calls[0]["generation_config"]

    # 3) HTTP 400 từ chối background -> tự lùi êm về tiền cảnh stream=True, store=False
    class Http400Error(Exception):
        status_code = 400

    fb_calls = []

    class FakeUnsupportedBGInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            fb_calls.append({"background": background, "store": store, "stream": stream, "gc": dict(kwargs.get("generation_config") or {})})
            if background and "thinking_summaries" in (kwargs.get("generation_config") or {}):
                raise Http400Error("Invalid argument: thinking_summaries is not supported")
            if background:
                raise Http400Error("Invalid argument: background execution is not supported for this model")
            return FakeSSEStream([
                SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text='{"ok": 1}')),
                SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(id="fg_fb", status="completed", usage=usage_obj)),
            ], "fg_fb")

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            return SimpleNamespace(id=id, status="completed")

    cli_fb = GeminiClient(cfg, ["AIzaBug71_FB_0001"])
    monkeypatch.setattr(cli_fb, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeUnsupportedBGInteractions()))
    res_fb = cli_fb.generate_json(step="label_extract", system="sys", prompt="prompt fb", schema={})
    assert res_fb.data == {"ok": 1}
    assert len(fb_calls) == 3
    assert fb_calls[0]["background"] is True and fb_calls[0]["gc"].get("thinking_summaries") == "auto"
    assert fb_calls[1]["background"] is True and "thinking_summaries" not in fb_calls[1]["gc"]
    assert fb_calls[2]["background"] is False and fb_calls[2]["store"] is False and fb_calls[2]["stream"] is True


def test_bug_071_background_stream_queued_watchdog_900s_cap_circuit_breaker_cancel_and_ui(tmp_path, monkeypatch):
    """BUG-071 (2):
    - Nếu tác vụ Background Streaming kẹt 'queued' quá 300s (background_queue_timeout_s) hoặc quá trần 900s
      (background_min_wait_s): phải hủy + xóa interaction trên server (cancel + delete), mở mạch hạ nhiệt
      180s cho model vừa treo và trượt NGAY sang gemini-3.6-flash (không đốt thêm lượt 900s lặp lại).
    - Hủy giữa chừng bởi người dùng (cancel_ev) phải dừng ngay, gọi cancel + delete và ném LLMCancelledError.
    - FileService.get_file_logs trả đủ stream/stream_phase/stream_text_chars/stream_thought_chars/stream_reconnects,
      và modals.js hiển thị rõ từng pha (queued / thinking / writing / reconnecting).
    """
    import json
    import threading
    import time as _t
    import pytest
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMCancelledError, bind_cancel_event
    from tomtat.llm import gemini as gemini_mod
    from tomtat.services.file_service import FileService

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["gemini"]["background_execution"] = "auto"
    cfg["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["model_timeout_outage_cooldown_s"] = 180

    # 1) Queued watchdog (> 300s) -> cancel + delete + mở mạch hạ nhiệt 180s + trượt NGAY sang 3.6-flash
    fake_clock = [1000.0]
    real_monotonic = _t.monotonic
    monkeypatch.setattr(gemini_mod.time, "monotonic", lambda: fake_clock[0])

    cancelled = []
    deleted = []
    called_models = []

    class QueuedHangStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="q0",
                interaction=SimpleNamespace(id="bg_queued_1", status="queued"),
            )
            fake_clock[0] += 305.0
            yield SimpleNamespace(
                event_type="interaction.status_update",
                event_id="q1",
                status="queued",
            )

        def close(self):
            pass

    class Fast36Stream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="step.delta",
                delta=SimpleNamespace(type="text", text='{"style": "bao-chi", "ids": [1]}'),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="ok36", status="completed", usage=None),
            )

        def close(self):
            pass

    class FakeQueuedInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            called_models.append((m, background, stream))
            if m == "gemini-3.8-flash":
                return QueuedHangStream()
            return Fast36Stream()

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            return SimpleNamespace(id=id, status="queued")

        def cancel(self, *, id, timeout=None):
            cancelled.append(id)

        def delete(self, *, id, timeout=None):
            deleted.append(id)

    cli = GeminiClient(cfg, ["AIzaBug71_Queue_0001"])
    monkeypatch.setattr(cli, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeQueuedInteractions()))

    res = cli.generate_json(step="label_extract", system="sys", prompt="p1", schema={})
    assert res.model == "gemini-3.6-flash"
    assert res.data == {"style": "bao-chi", "ids": [1]}
    assert called_models == [("gemini-3.8-flash", True, True), ("gemini-3.6-flash", False, True)]
    assert "bg_queued_1" in cancelled and "bg_queued_1" in deleted
    assert cli._model_outage_until.get("gemini-3.8-flash", 0.0) > _t.time() + 100.0

    # 2) Trần tổng 900s khi đang in_progress -> cancel + delete + mở mạch 180s + trượt NGAY sang 3.6-flash
    cancelled.clear()
    deleted.clear()
    called_models.clear()
    cli._model_outage_until.clear()
    cli._model_recovering.clear()
    fake_clock[0] = 5000.0

    class Over900sStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="t0",
                interaction=SimpleNamespace(id="bg_900_1", status="in_progress"),
            )
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="t1",
                delta=SimpleNamespace(type="thought_summary", content=SimpleNamespace(type="text", text="thinking")),
            )
            fake_clock[0] += 905.0
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="t2",
                delta=SimpleNamespace(type="thought_summary", content=SimpleNamespace(type="text", text="still thinking")),
            )

        def close(self):
            pass

    class Fake900Interactions(FakeQueuedInteractions):
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            called_models.append((m, background, stream))
            if m == "gemini-3.8-flash":
                return Over900sStream()
            return Fast36Stream()

    monkeypatch.setattr(cli, "_get_or_create_client", lambda k: SimpleNamespace(interactions=Fake900Interactions()))
    res2 = cli.generate_json(step="label_extract", system="sys", prompt="p2", schema={})
    assert res2.model == "gemini-3.6-flash"
    assert called_models == [("gemini-3.8-flash", True, True), ("gemini-3.6-flash", False, True)]
    assert "bg_900_1" in cancelled and "bg_900_1" in deleted
    assert cli._model_outage_until.get("gemini-3.8-flash", 0.0) > _t.time() + 100.0

    # 3) Người dùng bấm Dừng giữa luồng Background Streaming -> hủy + xóa trên server & ném LLMCancelledError
    monkeypatch.setattr(gemini_mod.time, "monotonic", real_monotonic)
    cancelled.clear()
    deleted.clear()
    cancel_ev = threading.Event()

    class CancelMidStream:
        def __iter__(self):
            yield SimpleNamespace(
                event_type="interaction.created",
                event_id="c0",
                interaction=SimpleNamespace(id="bg_cancel_1", status="in_progress"),
            )
            cancel_ev.set()
            yield SimpleNamespace(
                event_type="step.delta",
                event_id="c1",
                delta=SimpleNamespace(type="text", text="partial"),
            )

        def close(self):
            pass

    class FakeCancelInteractions(FakeQueuedInteractions):
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            assert kwargs["model"] == "gemini-3.8-flash" and background is True and stream is True
            return CancelMidStream()

    cfg_c = load_config()
    cfg_c["paths"] = {"work": str(tmp_path / "work_cancel")}
    cfg_c["gemini"]["background_execution"] = "auto"
    cfg_c["gemini"]["background_models"] = ["gemini-4-hydrogen", "gemini-3.8-flash"]
    cfg_c["gemini"]["backoff_base_s"] = 0.05
    cfg_c["gemini"]["backoff_max_s"] = 2.0
    cfg_c["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_c["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cli_c = GeminiClient(cfg_c, ["AIzaBug71_Cancel_0001"])
    monkeypatch.setattr(cli_c, "_get_or_create_client", lambda k: SimpleNamespace(interactions=FakeCancelInteractions()))
    with bind_cancel_event(cancel_ev):
        with pytest.raises(LLMCancelledError):
            cli_c.generate_json(step="label_extract", system="sys", prompt="p_cancel", schema={})
    assert "bg_cancel_1" in cancelled and "bg_cancel_1" in deleted

    # 4) FileService.get_file_logs & hợp đồng UI modals.js cho tiến độ trực tiếp
    ws_dir = tmp_path / "work" / "S71001"
    (ws_dir / "logs").mkdir(parents=True, exist_ok=True)
    (ws_dir / "state.json").write_text(
        json.dumps({"file": "S71001.docx", "status": "dang_xu_ly", "current_step": "abstract"}),
        encoding="utf-8",
    )
    (ws_dir / "logs" / "20261124-033000-000001_abstract_1_t1.json").write_text(
        json.dumps({
            "step": "abstract",
            "attempt": 1,
            "net_try": 1,
            "model": "gemini-3.8-flash",
            "key_label": "Key #1 (...0001)",
            "started_at": "2026-11-24T03:30:00",
            "started_epoch": _t.time() - 12.0,
            "timeout_s": 900.0,
            "in_progress": True,
            "phase": "calling_api",
            "status": "running",
            "background": True,
            "stream": True,
            "stream_phase": "writing",
            "stream_text_chars": 1240,
            "stream_thought_chars": 380,
            "stream_reconnects": 1,
        }),
        encoding="utf-8",
    )
    fs = FileService(cfg)
    logs_data = fs.get_file_logs("S71001", is_running=True)
    assert len(logs_data["logs"]) == 1
    it = logs_data["logs"][0]
    assert it["background"] is True
    assert it["stream"] is True
    assert it["stream_phase"] == "writing"
    assert it["stream_text_chars"] == 1240
    assert it["stream_thought_chars"] == 380
    assert it["stream_reconnects"] == 1

    modals_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "modals.js").read_text(encoding="utf-8")
    assert "formatRunningLogLabels" in modals_js
    assert "stream_phase" in modals_js
    assert "stream_text_chars" in modals_js
    assert "stream_reconnects" in modals_js
    assert "Đang xếp hàng trên máy chủ Google" in modals_js
    assert "Đang suy nghĩ" in modals_js
    assert "Đang viết kết quả" in modals_js
    assert "Đang nối lại luồng" in modals_js


# ---------------------------------------------------------------------------
# BUG-072: Nút chạy lại AI đơn lẻ (`AI: Từ Biên soạn` / `Từ Trích chọn` / `Chạy lại cả bài` / `Chấm G-Eval`)
#          không vào hàng chờ tạm nghỉ bão 503 để tự thăm dò lại khi hết hạ nhiệt
# ---------------------------------------------------------------------------

def test_bug_072_async_rerun_from_abstract_requeues_on_503_outage_and_auto_probes_to_completion(
    tmp_path, monkeypatch
):
    """BUG-072 (1):
    - Khi bấm 'AI: Từ Biên soạn' (async=True) và lượt chạy đầu gặp LLMAllModelsOutageError (bão 503),
      job KHÔNG được dừng chết ở trạng thái lỗi mà phải tự động lùi về hàng chờ bão 503
      (xuất `queued_rerun_outage_stems`, `queued_rerun_outage_s`, `outage_pause_remaining_s`),
      đợi hết hạ nhiệt rồi tự động thăm dò chạy lại đúng bước `from_abstract` tới khi hoàn tất.
    - Khi thành công, cờ cũ 'Gọi Gemini tạm nghỉ...' phải được dọn sạch khỏi `state.flags`.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import LLMAllModelsOutageError, MockClient
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: ["AIzaBug72_0001"])

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 1
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    docx_p = inp_dir / "M72001.docx"
    shutil.copy(fixture, docx_p)

    # Chuẩn bị file đã có nhãn + bản trích chọn hợp lệ sẵn (giống S86366 trước khi bấm 'AI: Từ Biên soạn')
    from tomtat.pipeline import step_extract, step_inspect
    from tomtat.prompts import PromptRenderer
    ws = FileWorkspace(cfg.work_dir, docx_p)
    st0 = ws.load_state()
    units0 = step_inspect(ws, cfg, st0)
    st0["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
    step_extract(ws, units0, MockClient(cfg), PromptRenderer(cfg.prompts_dir), cfg, st0)
    sample_ext = st0["extract"]["text"]
    st0["status"] = "da_co_nhap"
    ws.save_state(st0)

    calls: list[str] = []
    saw = {"outage_queued": False, "outage_files_api": False}

    class OneTimeOutageAbstractClient(MockClient):
        backoff_max = 0.0  # để pause <= 0.2s trong test

        def generate_json(self, step, system, prompt, schema, **kwargs):
            calls.append(step)
            if len(calls) == 1:
                raise LLMAllModelsOutageError(
                    "Gọi Gemini tạm nghỉ ở bước abstract: Toàn bộ model khả dụng đều đang hạ nhiệt sau bão 503.",
                    retry_after_s=0.18,
                    outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    client_inst = OneTimeOutageAbstractClient(cfg)
    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: client_inst)
    tc = app.test_client()

    r = tc.post(
        "/api/file/M72001/rerun",
        json={
            "step": "from_abstract",
            "async": True,
            "mock": False,
            "ignore_mismatch": True,
            "style": "khoa học",
            "extract": sample_ext,
        },
    )
    assert r.status_code == 202
    body = r.get_json()
    assert body["accepted"] is True
    job_id = body["job_id"]

    deadline = _t.monotonic() + 10.0
    final_bst = {}
    while _t.monotonic() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        if "M72001" in (bst.get("queued_rerun_outage_stems") or []):
            saw["outage_queued"] = True
            files_resp = tc.get("/api/files").get_json()
            if "M72001" in (files_resp.get("queued_rerun_outage_stems") or []):
                saw["outage_files_api"] = True
        rec = (bst.get("recent_rerun_results") or {}).get("M72001")
        if rec and rec.get("job_id") == job_id and not bst.get("all_running") and not bst.get("queued_rerun_stems"):
            final_bst = bst
            break
        _t.sleep(0.02)

    assert final_bst, "Job chạy lại từ biên soạn không hoàn tất trong thời gian chờ"
    rec_final = final_bst["recent_rerun_results"]["M72001"]
    assert rec_final["ok"] is True
    assert not rec_final.get("error")
    assert saw["outage_queued"] is True
    assert saw["outage_files_api"] is True
    assert calls == ["abstract", "abstract"]  # Chỉ chạy đúng bước abstract, không chạy thừa label/extract

    st_after = ws.load_state()
    assert st_after["status"] == "da_co_nhap"
    assert (st_after.get("abstract") or {}).get("text", "").strip()
    assert not any("Gọi Gemini tạm nghỉ" in f for f in (st_after.get("flags") or []))


def test_bug_072_async_rerun_queues_immediately_during_503_outage_allows_judge_cancel_and_unlock(
    tmp_path, monkeypatch
):
    """BUG-072 (2):
    - Khi toàn bộ model non-lite đang hạ nhiệt bão 503 trên GeminiClient (hoặc batch đang nghỉ bão 503),
      bấm 'AI: Từ Biên soạn' (async=True) PHẢI vào hàng chờ ngay (queued=True, outage_paused=True,
      outage_pause_remaining_s > 0) và bắn 0 lượt API trong lúc đang hạ nhiệt.
    - Bước 'judge' (chạy trên *-lite khỏe mạnh) KHÔNG bị chặn oan bởi bão 503 của non-lite.
    - Bấm /stop khi đang chờ bão 503 hủy ngay lập tức (was_queued=True, 0 lượt gọi API).
    - Bấm /api/rpd/unlock mở hạ nhiệt model lập tức đánh thức rerun đang chờ 300s để chạy ngay.
    """
    import shutil
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMResult, MockClient
    from tomtat.pipeline import step_inspect
    from tomtat.services import batch_service as bs
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug72U_0001"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    for stem in ("M72010", "M72011", "M72012"):
        p = inp_dir / f"{stem}.docx"
        shutil.copy(fixture, p)
        ws = FileWorkspace(cfg.work_dir, p)
        st = ws.load_state()
        u = step_inspect(ws, cfg, st)
        ext_txt = " ".join(x["text"] for x in u["docs"][0]["units"][:4])
        st["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
        st["extract"] = {"text": ext_txt, "words": len(ext_txt.split()), "selections": {"1": [1, 2, 3, 4]}}
        st["abstract"] = {"text": "Bản biên soạn ngắn gọn mẫu.", "words": 6}
        st["status"] = "da_co_nhap"
        ws.save_state(st)

    real_cli = GeminiClient(cfg, keys)
    now_t = _t.time()
    for m in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        real_cli._model_outage_until[m] = now_t + 300.0
        real_cli._model_outage_strikes[m] = 1

    mock_helper = MockClient(cfg)
    gen_calls: list[tuple[str, str]] = []

    def fake_gen_json(step, system, prompt, schema, **kwargs):
        gen_calls.append((step, str(kwargs.get("log_dir") or "")))
        return mock_helper.generate_json(step, system, prompt, schema, **kwargs)

    monkeypatch.setattr(real_cli, "generate_json", fake_gen_json)
    monkeypatch.setattr(bs, "_CACHED_CLIENT", real_cli)
    monkeypatch.setattr(bs, "_CACHED_KEYS", list(keys))

    app = create_app(cfg, mock=False)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: real_cli)
    tc = app.test_client()

    # 1. Bấm AI: Từ Biên soạn khi cả 3 non-lite đang outage 300s -> xếp hàng chờ ngay, 0 lượt gọi API!
    r1 = tc.post(
        "/api/file/M72010/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r1.status_code == 202
    d1 = r1.get_json()
    assert d1["queued"] is True
    assert d1["outage_paused"] is True
    assert d1["outage_pause_remaining_s"] >= 200
    _t.sleep(0.15)
    assert len(gen_calls) == 0

    # 2. Trong lúc M72010 đang chờ bão 503 non-lite, bấm AI: Chấm G-Eval (dùng *-lite khỏe mạnh) cho M72011 -> chạy ngay!
    r_judge = tc.post(
        "/api/file/M72011/rerun",
        json={"step": "judge", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_judge.status_code == 202
    dj = r_judge.get_json()
    assert dj["queued"] is False
    assert dj["outage_paused"] is False
    deadline = _t.monotonic() + 5.0
    while _t.monotonic() < deadline:
        bst = tc.get("/api/batch/status").get_json()
        rec_j = (bst.get("recent_rerun_results") or {}).get("M72011")
        if rec_j and rec_j.get("job_id") == dj["job_id"]:
            assert rec_j["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("Bước judge (*-lite) bị kẹt oan sau rerun đang chờ bão 503 non-lite")
    assert [s for s, _ in gen_calls] == ["judge"]

    # 3. Bấm /stop cho M72010 khi đang chờ bão 503 -> hủy ngay lập tức (was_queued=True, vẫn 0 lần gọi abstract)
    r_stop = tc.post("/api/file/M72010/stop")
    assert r_stop.status_code == 200
    assert r_stop.get_json()["was_queued"] is True
    _t.sleep(0.1)
    assert "M72010" not in tc.get("/api/batch/status").get_json()["queued_rerun_stems"]
    assert all(s != "abstract" for s, _ in gen_calls)

    # 4. Đưa M72012 vào hàng chờ bão 503 (300s), rồi gọi /api/rpd/unlock cho gemini-4-hydrogen -> thức dậy chạy ngay!
    r2 = tc.post(
        "/api/file/M72012/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r2.status_code == 202
    d2 = r2.get_json()
    assert d2["queued"] is True and d2["outage_paused"] is True

    r_unlock = tc.post("/api/rpd/unlock", json={"model": "gemini-4-hydrogen"})
    assert r_unlock.status_code == 200
    assert r_unlock.get_json()["ok"] is True

    deadline2 = _t.monotonic() + 5.0
    while _t.monotonic() < deadline2:
        bst = tc.get("/api/batch/status").get_json()
        rec2 = (bst.get("recent_rerun_results") or {}).get("M72012")
        if rec2 and rec2.get("job_id") == d2["job_id"] and not bst.get("all_running"):
            assert rec2["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("M72012 không được đánh thức sau khi người dùng mở hạ nhiệt 503 qua /api/rpd/unlock")
    assert "abstract" in [s for s, _ in gen_calls]


def test_bug_072_batch_rerun_single_probe_resume_from_extract_and_frontend_contract(tmp_path, monkeypatch):
    """BUG-072 (3):
    - Phối hợp Batch đang tạm nghỉ bão 503 + Rerun 'AI: Từ Biên soạn': rerun xếp hàng ngay (0 gọi trong lúc nghỉ),
      khi hết hạ nhiệt chỉ thăm dò đúng 1 file tại một thời điểm (không bắn song song batch + rerun), rồi hoàn tất cả 2.
    - Chạy 'AI: Từ Trích chọn' (from_extract) xong bước extract nhưng gặp bão 503 ở bước abstract -> lần tự thăm dò lại
      phải nối tiếp từ bước abstract (KHÔNG gọi lại extract làm tốn RPD).
    - Kiểm tra hợp đồng static của state.js, sidebar.js, batch.js, editor.js (hiển thị đếm ngược bão 503 cho rerun
      và giữ nguyên bất biến BUG-056 không đưa giây đếm ngược vào queuedKey).
    """
    import shutil
    import threading
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import LLMAllModelsOutageError, MockClient
    from tomtat.pipeline import step_inspect
    from tomtat.state import FileWorkspace
    from tomtat.web import create_app

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: ["AIzaBug72C_0001"])

    cfg = load_config()
    cfg["paths"] = {
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "work": str(tmp_path / "work"),
        "prompts": str(cfg.prompts_dir),
        "report": str(tmp_path / "output" / "baocao.xlsx"),
    }
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    cfg["batch_auto_retries"] = 1
    cfg["judge"]["enabled"] = False
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    for stem in ("M72020", "M72021", "M72022"):
        p = inp_dir / f"{stem}.docx"
        shutil.copy(fixture, p)
        ws = FileWorkspace(cfg.work_dir, p)
        st = ws.load_state()
        u = step_inspect(ws, cfg, st)
        ext_txt = " ".join(x["text"] for x in u["docs"][0]["units"][:4])
        st["label"] = {"value": "khoa học", "confidence": "thu_cong", "manual_edited": True}
        st["extract"] = {"text": ext_txt, "words": len(ext_txt.split()), "selections": {"1": [1, 2, 3, 4]}}
        st["status"] = "chua_xu_ly"
        ws.save_state(st)

    # 1. Batch đang tạm nghỉ bão 503 + bấm AI: Từ Biên soạn -> xếp hàng chờ ngay, thăm dò 1 file/lượt rồi hoàn tất cả 2
    lock = threading.Lock()
    in_flight_calls = {"cur": 0, "probe_peak": 0, "first_probe_done": False}
    batch_tripped = {"done": False}
    pause_entered = threading.Event()
    call_log: list[str] = []

    class CoordinatedOutageClient(MockClient):
        backoff_max = 0.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            log_dir = str(kwargs.get("log_dir") or "")
            stem_tag = "M72021" if "M72021" in log_dir else ("M72020" in log_dir and "M72020" or step)
            with lock:
                if not batch_tripped["done"]:
                    batch_tripped["done"] = True
                    raise LLMAllModelsOutageError(
                        "Batch gặp bão 503",
                        retry_after_s=0.2,
                        outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                    )
                in_flight_calls["cur"] += 1
                if not in_flight_calls["first_probe_done"]:
                    in_flight_calls["probe_peak"] = max(in_flight_calls["probe_peak"], in_flight_calls["cur"])
                call_log.append(f"{stem_tag}:{step}")
            try:
                _t.sleep(0.06)
                return super().generate_json(step, system, prompt, schema, **kwargs)
            finally:
                with lock:
                    in_flight_calls["cur"] -= 1
                    in_flight_calls["first_probe_done"] = True

    coord_client = CoordinatedOutageClient(cfg)
    app = create_app(cfg, mock=False)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda c, force_mock=False: coord_client
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: coord_client)
    tc = app.test_client()

    r_b = tc.post("/api/batch/start", json={"stems": ["M72020"], "concurrency": 2, "mock": False})
    assert r_b.status_code == 200 and r_b.get_json()["ok"] is True

    # Chờ batch đi vào trạng thái tạm nghỉ bão 503
    wait_dl = _t.monotonic() + 3.0
    while _t.monotonic() < wait_dl:
        if mgr._outage_pause_until > _t.time():
            pause_entered.set()
            break
        _t.sleep(0.01)
    assert pause_entered.is_set(), "Batch không vào trạng thái tạm nghỉ bão 503"

    # Bấm AI: Từ Biên soạn cho M72021 ngay lúc batch đang tạm nghỉ -> phải vào hàng chờ luôn
    r_rr = tc.post(
        "/api/file/M72021/rerun",
        json={"step": "from_abstract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_rr.status_code == 202
    d_rr = r_rr.get_json()
    assert d_rr["queued"] is True
    assert d_rr["outage_paused"] is True

    # Đợi cả batch lẫn rerun tự thăm dò và hoàn tất
    fin_dl = _t.monotonic() + 10.0
    while _t.monotonic() < fin_dl:
        bst = tc.get("/api/batch/status").get_json()
        rec_rr = (bst.get("recent_rerun_results") or {}).get("M72021")
        if not bst["active"] and rec_rr and rec_rr.get("job_id") == d_rr["job_id"] and not bst.get("all_running"):
            break
        _t.sleep(0.02)

    bst_end = tc.get("/api/batch/status").get_json()
    assert bst_end["active"] is False
    assert bst_end["done_count"] == 1
    assert bst_end["err_count"] == 0
    assert bst_end["recent_rerun_results"]["M72021"]["ok"] is True
    assert in_flight_calls["probe_peak"] == 1  # Thăm dò đúng 1 file tại một thời điểm!

    # 2. from_extract thành công ở extract nhưng dính 503 ở abstract -> lần tự thăm dò lại chỉ gọi abstract (không đốt lại extract)
    fe_calls: list[str] = []

    class FailFirstAbstractClient(MockClient):
        backoff_max = 0.0

        def generate_json(self, step, system, prompt, schema, **kwargs):
            fe_calls.append(step)
            if step == "abstract" and fe_calls.count("abstract") == 1:
                raise LLMAllModelsOutageError(
                    "Bão 503 ở abstract",
                    retry_after_s=0.12,
                    outage_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
                )
            return super().generate_json(step, system, prompt, schema, **kwargs)

    fe_cli = FailFirstAbstractClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: fe_cli)
    r_fe = tc.post(
        "/api/file/M72022/rerun",
        json={"step": "from_extract", "async": True, "mock": False, "ignore_mismatch": True},
    )
    assert r_fe.status_code == 202
    fe_job_id = r_fe.get_json()["job_id"]
    fe_dl = _t.monotonic() + 10.0
    while _t.monotonic() < fe_dl:
        bst = tc.get("/api/batch/status").get_json()
        rec_fe = (bst.get("recent_rerun_results") or {}).get("M72022")
        if rec_fe and rec_fe.get("job_id") == fe_job_id and not bst.get("all_running") and not bst.get("queued_rerun_stems"):
            assert rec_fe["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("from_extract không tự thăm dò lại sau bão 503 ở bước abstract")
    assert fe_calls.count("extract") == 1
    assert fe_calls.count("abstract") == 2

    # 3. Hợp đồng giao diện JS (state.js, sidebar.js, batch.js, editor.js)
    static_mod = PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules"
    state_js = (static_mod / "state.js").read_text(encoding="utf-8")
    sidebar_js = (static_mod / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (static_mod / "batch.js").read_text(encoding="utf-8")
    editor_js = (static_mod / "editor.js").read_text(encoding="utf-8")
    assert "QUEUED_OUTAGE_STEMS" in state_js and "isStemOutageQueued" in state_js and "formatPauseVi" in state_js
    assert "queued_rerun_outage_stems" in sidebar_js and "Chờ bão 503" in sidebar_js
    assert "queued_rerun_outage_stems" in batch_js and "LAST_OUTAGE_TICK_KEY" in batch_js
    assert "outage_paused" in editor_js and "Chờ bão 503" in editor_js


# ---------------------------------------------------------------------------
# BUG-073: Trích chọn bị mất mục đánh số mở đầu (`1.`, `2.`) bắt đầu từ `3.`,
#          lọt gạch đầu dòng mồ côi khi đề mục liền câu (S86170) hoặc kèm emoji (S85981)
# ---------------------------------------------------------------------------


def _make_bug_073_vaccine_doc_data(cfg: dict) -> tuple[dict, dict[str, int]]:
    """Tạo dữ liệu văn bản lịch tiêm chủng mô phỏng chính xác cấu trúc S86170 (mục đánh số liền câu + gạch đầu dòng con)."""
    from tomtat.units import build_units, compute_budget

    paras = [
        "Quá tuyệt❤️❤️",
        "📌📌Lịch tiêm phòng đầy đủ cho trẻ từ 0 - 24 tháng tuổi mà Cha Mẹ Cần Phải Ghi Nhớ",
        "Vắc-xin giúp bảo vệ sức khỏe của trẻ bằng cách ngăn ngừa các bệnh truyền nhiễm nghiêm trọng.",
        (
            "1. Giai đoạn sơ sinh - Tiêm vắc-xin phòng viêm gan B (mũi 1) trong vòng 24 giờ đầu sau sinh "
            "hoặc càng sớm càng tốt nếu con bị hoãn chưa tiêm được vắc-xin trong vòng 24 giờ sau sinh. "
            "- Tiêm vắc-xin phòng bệnh Lao trong vòng 30 ngày đầu sau sinh."
        ),
        (
            "2. Giai đoạn 1 tháng tuổi Tiêm vắc-xin phòng bệnh viêm gan B (mũi 2) nếu mẹ có mang virus viêm gan B. "
            "Nếu mẹ không mang virus viêm gan B thì tiêm lúc 2 tháng tuổi trong vắc-xin kết hợp 6 trong 1 hoặc 5 trong 1."
        ),
        (
            "3. Giai đoạn 6 tuần đến 2 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 1) "
            "và tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 1). "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 2) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 1) lúc trẻ tròn 2 tháng tuổi. "
            "Có thể sử dụng vắc-xin 6 trong 1 (Chương trình tiêm chủng dịch vụ) hoặc 5 trong 1 trong Chương trình tiêm chủng mở rộng và uống thêm bại liệt liều 1."
        ),
        (
            "4. Giai đoạn 3 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 2) - Tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 2) "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 3) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 2). "
            "Có thể sử dụng vắc-xin 6 trong 1 mũi 2 hoặc 5 trong 1 + uống vắc-xin phòng bại liệt liều 2 theo Chương trình tiêm chủng mở rộng."
        ),
        (
            "5. Giai đoạn 4 tháng tuổi - Uống vắc-xin phòng tiêu chảy do Rotavirus (liều 3 nếu dùng Rotateq) - Tiêm vắc-xin phòng viêm phổi, viêm màng não, viêm tai giữa do phế cầu (mũi 3) "
            "- Tiêm vắc-xin phòng bệnh viêm gan B (mũi 4) và phòng bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae (mũi 3). "
            "Có thể sử dụng vắc-xin 6 trong 1 mũi 3 hoặc 5 trong 1 + uống vắc-xin phòng bại liệt liều 3 theo Chương trình tiêm chủng mở rộng."
        ),
        (
            "6. Giai đoạn 5 tháng tuổi: Tiêm 1 liều vắc-xin phòng bại liệt nếu 2-3-4 tháng tuổi sử dụng vắc-xin 5 trong 1 và uống bại liệt tại Phường/xã. "
            "7. Giai đoạn 6 tháng tuổi: - Tiêm vắc-xin phòng bệnh cúm (mũi 1). "
            "Mũi 2 tiêm sau mũi 1 một tháng, sau đó tiêm nhắc lại hàng năm. "
            "- Tiêm vắc-xin phòng viêm màng não do não mô cầu B,C gồm 2 mũi cách nhau tối thiểu 6-8 tuần."
        ),
        (
            "8. Giai đoạn 9 -12 tháng tuổi Tiêm vắc-xin phòng bệnh sởi hoặc vắc-xin phòng sởi - quai bị - rubella (MMR mũi 1). "
            "Nếu mũi 1 tiêm lúc 9 đến dưới 12 tháng thì tiêm nhắc MMR sau 6 tháng và nhắc lại sau 4 năm. "
            "Khi có dịch sởi, vắc-xin MVVAC có thể tiêm từ 6 tháng tuổi để bảo vệ sớm cho trẻ. "
            "- Nếu không được tiêm vắc-xin có thành phần kháng nguyên sởi trước 1 tuổi thì 12 tháng tiêm MMR mũi 1, sau 6 tháng tiêm tăng cường và 4 năm sau nhắc mũi 2. "
            "- Vắc-xin phòng viêm não Nhật Bản Imojev có thể tiêm từ 9 tháng tuổi gồm 2 mũi cách nhau 1-2 năm. "
            "Có thể tiêm cùng ngày với vắc-xin phòng sởi hoặc tiêm cách tối thiểu 1 tháng."
        ),
        (
            "9. Giai đoạn 12 - 24 tháng tuổi - Tiêm vắc-xin phòng bệnh viêm não Nhật Bản B: chọn 1 trong 2 loại vắc-xin nếu chưa tiêm Imojev (mũi 1). "
            "- Vắc-xin Imojev tiêm mũi 1 và nhắc mũi 2 sau 1-2 năm. "
            "- Vắc-xin Jevax tiêm mũi 1, mũi 2 sau 1-2 tuần và mũi 3 sau 1 năm. "
            "Sau đó cứ 3 năm tiêm nhắc lại 1 lần ít nhất đến 15 tuổi. "
            "- Tiêm vắc-xin phòng bệnh thủy đậu (mũi 1), mũi 2 tiêm nhắc lại sau 4 năm. "
            "- Tiêm vắc-xin phòng bệnh viêm gan A (mũi 1). "
            "Mũi 2 tiêm nhắc lại sau 6 - 12 tháng. "
            "- Tiêm vắc-xin phòng bệnh viêm gan B và bạch hầu - ho gà - uốn ván - bại liệt - viêm màng não mủ do Haemophilus influenzae mũi 4 lúc 18 tháng và hoàn thành trước 24 tháng. "
            "- Tiêm vắc-xin phòng thương hàn từ tròn 24 tháng, mũi 2 nhắc lại sau 3 năm. "
            "CÁC BÀ MẸ LƯU Ý ĐỂ ĐEM CON TIÊM PHÒNG ĐÚNG LỊCH ĐÚNG ĐỘ TUỔI NHÉ."
        ),
    ]
    units = build_units(paras)
    total = sum(u["words"] for u in units)
    data = {
        "file": "S86170_test.docx",
        "kind": "S",
        "query": "",
        "docs": [{"n": 1, "row": 1, "words": total, "units": units}],
        "budget": compute_budget(total, cfg),
        "ai_extract": "",
        "ai_abstract": "",
    }
    anchors: dict[str, int] = {}
    for u in units:
        t = u["text"]
        for k in range(1, 10):
            if t.startswith(f"{k}. "):
                anchors[f"m{k}"] = u["id"]
        if t.startswith("- Tiêm vắc-xin phòng bệnh Lao"):
            anchors["lao"] = u["id"]
        if t.startswith("- Tiêm vắc-xin phòng bệnh thủy đậu"):
            anchors["thuy_dau"] = u["id"]
    return data, anchors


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


# ---------------------------------------------------------------------------
# BUG-074: Khôi phục Ghi chú gửi cho AI theo bước chạy lại (#ai-note / user_note)
#          và thêm tính năng chạy lại tùy ý chọn & khóa cứng Model AI (#sel-rerun-model)
# ---------------------------------------------------------------------------


def test_bug_074_user_note_targeted_per_step_preserves_doc_first_lcp_and_saves_version_note(tmp_path):
    """BUG-074 (1): Ghi chú cho AI chỉ gửi vào đúng bước chạy lại, đặt ở cuối prompt giữ LCP < 250 (BUG-059),
    hỗ trợ cả nhánh compress_only & bước gộp label_extract, và ghi gọn vào note của mốc version AI."""
    from docx import Document

    from tomtat.config import load_config
    from tomtat.llm import LLMResult, MockClient, get_active_model_override
    from tomtat.pipeline import process_file
    from tomtat.prompts import PromptRenderer
    from tomtat.state import FileWorkspace

    # 1) Kiểm tra cả 5 mẫu prompt giữ doc-first (LCP < 250) kể cả khi user_note giống hệt nhau
    renderer = PromptRenderer(PROJECT_ROOT / "prompts")
    shared_note = "Tập trung nêu rõ nguyên nhân và số liệu chính, viết gọn súc tích."

    def _lcp_len(a: str, b: str) -> int:
        n = min(len(a), len(b))
        i = 0
        while i < n and a[i] == b[i]:
            i += 1
        return i

    budget = {
        "total_words": 200,
        "extract_min": 20,
        "extract_max": 100,
        "extract_target_low": 40,
        "extract_target_high": 90,
        "extract_target_mid": 66,
        "target_low_pct": 20,
        "target_high_pct": 45,
        "target_mid_pct": 33,
    }
    targets = {"direction": "shorter", "short_max": 42, "short_low": 29, "short_high": 36}
    docs_a = [{"n": 1, "words": 200}]
    docs_b = [{"n": 1, "words": 200}]

    for tpl, kwargs_a, kwargs_b in [
        (
            "label.md",
            {"docs": docs_a, "source_text": "Bài viết khoa học về sinh học biển Đại Tây Dương và hệ sinh thái rạn san hô.", "learned_label_memory": "", "user_note": shared_note},
            {"docs": docs_b, "source_text": "Thông tư hành chính quy định thủ tục cấp phép xây dựng tại khu đô thị mới.", "learned_label_memory": "", "user_note": shared_note},
        ),
        (
            "label_extract.md",
            {"docs": docs_a, "budget": budget, "query": "", "units_listing": "[1] (20 từ) Nghiên cứu mới tại vùng biển sâu phát hiện ba loài tảo mới.", "learned_label_memory": "", "user_note": shared_note},
            {"docs": docs_b, "budget": budget, "query": "", "units_listing": "[1] (20 từ) Ủy ban nhân dân tỉnh ban hành kế hoạch cải cách thủ tục hành chính.", "learned_label_memory": "", "user_note": shared_note},
        ),
        (
            "extract.md",
            {"docs": docs_a, "budget": budget, "query": "", "units_listing": "[1] (18 từ) Thí nghiệm đo độ dẫn điện của vật liệu graphene ở nhiệt độ phòng.", "retry_message": "", "user_note": shared_note},
            {"docs": docs_b, "budget": budget, "query": "", "units_listing": "[1] (18 từ) Doanh thu du lịch quý ba tăng mạnh nhờ tuyến đường sắt cao tốc mới.", "retry_message": "", "user_note": shared_note},
        ),
        (
            "abstract.md",
            {"style": "khoa học", "docs": docs_a, "extract": "Đoạn trích A", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "", "compress_only": False, "compress_info": None, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "【Thí nghiệm sinh học biển ghi nhận 18,5% san hô phục hồi.】", "user_note": shared_note},
            {"style": "khoa học", "docs": docs_b, "extract": "Đoạn trích B", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "", "compress_only": False, "compress_info": None, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "【Báo cáo kinh tế quý tư ghi nhận xuất khẩu gạo tăng 12%.】", "user_note": shared_note},
        ),
        (
            "abstract.md",
            {"style": "khoa học", "docs": docs_a, "extract": "Đoạn trích A", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "Bản nháp dài về thí nghiệm vật liệu bán dẫn thế hệ mới.", "compress_only": True, "compress_info": {"prev_words": 50, "prev_pct": "83.3", "excess_words": 8, "goal_low": 26, "goal_high": 34, "cut_pct": 38, "line_count": 1, "avg_words_per_line": 50}, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "", "user_note": shared_note},
            {"style": "khoa học", "docs": docs_b, "extract": "Đoạn trích B", "extract_words": 60, "targets": targets, "ratio_limit": 0.7, "style_guide": "", "retry_errors": [], "previous_abstract": "Bản nháp dài về chính sách tín dụng xanh cho doanh nghiệp nhỏ.", "compress_only": True, "compress_info": {"prev_words": 50, "prev_pct": "83.3", "excess_words": 8, "goal_low": 26, "goal_high": 34, "cut_pct": 38, "line_count": 1, "avg_words_per_line": 50}, "learned_style_memory": "", "query": "", "source_text": "", "merged_source": "", "user_note": shared_note},
        ),
        (
            "judge.md",
            {"style": "khoa học", "style_guide": "", "docs": docs_a, "query": "", "extract": "A", "abstract": "Bản biên soạn về nghiên cứu sinh học phân tử tế bào gốc.", "abstract_words": 12, "source_text": "Gốc A", "merged_source": "【Gốc A】", "user_note": shared_note},
            {"style": "khoa học", "style_guide": "", "docs": docs_b, "query": "", "extract": "B", "abstract": "Bản biên soạn về quy hoạch hạ tầng giao thông đô thị.", "abstract_words": 12, "source_text": "Gốc B", "merged_source": "【Gốc B】", "user_note": shared_note},
        ),
    ]:
        pa = renderer.render(tpl, **kwargs_a)
        pb = renderer.render(tpl, **kwargs_b)
        assert shared_note in pa and shared_note in pb
        assert _lcp_len(pa, pb) < 250, f"{tpl} phá vỡ doc-first LCP < 250 khi có user_note"

    # 2) Kiểm tra định tuyến user_note theo bước trên pipeline thật (với judge.enabled=True & combine_label_extract=True)
    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["output"] = str(tmp_path / "output")
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    cfg["combine_label_extract"] = True
    cfg["judge"]["enabled"] = True
    cfg["judge"]["only_if_checks_ok"] = False

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    docx_path = inp_dir / "S74001.docx"
    doc = Document()
    tbl = doc.add_table(rows=8, cols=2)
    rows_content = [
        ("Query", "Nghiên cứu mới về năng lượng mặt trời cho kết quả gì?"),
        (
            "Văn bản 1",
            (
                "Nghiên cứu của Viện Vật lý công bố phương pháp chế tạo pin mặt trời perovskite đạt hiệu suất 28,4% trong phòng thí nghiệm. "
                "Nhóm tác giả đã thử nghiệm trên 120 mẫu liên tiếp trong 6 tháng để kiểm chứng độ bền nhiệt. "
                "Kết quả cho thấy lớp phủ mới giúp giảm 40% tốc độ suy giảm hiệu suất so với vật liệu cũ. "
                "Các chuyên gia đánh giá phương pháp này mở ra hướng thương mại hóa chi phí thấp cho ngành năng lượng sạch. "
                "Ngoài ra quy trình sản xuất có thể triển khai trên dây chuyền hiện hữu mà không cần đầu tư lại toàn bộ thiết bị."
            ),
        ),
        ("Tóm tắt trích chọn của AI", ""),
        ("Tóm tắt biên soạn của AI", ""),
        ("Phân loại phong cách chức năng", ""),
        ("Bản tóm tắt trích chọn đã sửa", ""),
        ("Bản tóm tắt biên soạn đã sửa", ""),
        ("Ghi chú", ""),
    ]
    for idx, (k, v) in enumerate(rows_content):
        tbl.cell(idx, 0).text = k
        tbl.cell(idx, 1).text = v
    doc.save(docx_path)

    recorded: list[tuple[str, str, str | None]] = []

    class _RecordingClient(MockClient):
        # Cố tình giữ chữ ký generate_json cũ (không có tham số model_override) để bảo chứng tương thích ngược!
        def generate_json(self, step, system, prompt, schema, *, log_dir=None, attempt=0, context=None):
            recorded.append((step, prompt, get_active_model_override()))
            return super().generate_json(step, system, prompt, schema, log_dir=log_dir, attempt=attempt, context=context)

    cli = _RecordingClient(cfg)

    # 2a) Chạy lại cả bài (all): label_extract + abstract nhận user_note & model_override; judge tự động KHÔNG nhận cả hai!
    res_all = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        restart=True,
        ignore_mismatch=True,
        user_note="Giữ con số 28,4% và 40%",
        model_override="gemini-3.8-flash",
    )
    assert not res_all.get("error")
    step_map_all = {s: (p, m) for s, p, m in recorded}
    assert "label_extract" in step_map_all and "abstract" in step_map_all and "judge" in step_map_all
    assert "Giữ con số 28,4% và 40%" in step_map_all["label_extract"][0]
    assert step_map_all["label_extract"][1] == "gemini-3.8-flash"
    assert "Giữ con số 28,4% và 40%" in step_map_all["abstract"][0]
    assert step_map_all["abstract"][1] == "gemini-3.8-flash"
    assert "Giữ con số 28,4% và 40%" not in step_map_all["judge"][0]
    assert step_map_all["judge"][1] is None  # judge tự động vẫn dùng Flash-Lite (BUG-032)

    ws = FileWorkspace(cfg.work_dir, docx_path)
    vers = ws.list_draft_versions()
    assert vers[0]["note"] == "[Model: gemini-3.8-flash] [Ghi chú AI] Giữ con số 28,4% và 40%"

    # 2b) Chạy từ Biên soạn (from_abstract): chỉ abstract nhận user_note & model_override; judge tự động không nhận
    recorded.clear()
    res_abs = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="from_abstract",
        ignore_mismatch=True,
        user_note="Điều chỉnh giọng văn ngắn gọn hơn",
        model_override="gemini-4-hydrogen",
    )
    assert not res_abs.get("error")
    step_map_abs = {s: (p, m) for s, p, m in recorded}
    assert set(step_map_abs.keys()) == {"abstract", "judge"}
    assert "Điều chỉnh giọng văn ngắn gọn hơn" in step_map_abs["abstract"][0]
    assert step_map_abs["abstract"][1] == "gemini-4-hydrogen"
    assert "Điều chỉnh giọng văn ngắn gọn hơn" not in step_map_abs["judge"][0]
    assert step_map_abs["judge"][1] is None

    # 2c) Chạy trực tiếp Chấm G-Eval (judge): judge NHẬN cả user_note lẫn model_override!
    recorded.clear()
    res_j = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="judge",
        ignore_mismatch=True,
        user_note="Kiểm tra kỹ số liệu 28,4%",
        model_override="gemini-3.6-flash",
    )
    assert not res_j.get("error")
    assert len(recorded) == 1 and recorded[0][0] == "judge"
    assert "Kiểm tra kỹ số liệu 28,4%" in recorded[0][1]
    assert recorded[0][2] == "gemini-3.6-flash"

    # 2d) Chạy bước gộp đơn label_extract: chỉ label_extract nhận user_note & model_override
    recorded.clear()
    res_le = process_file(
        docx_path,
        cfg,
        cli,
        force=True,
        only_step="label_extract",
        ignore_mismatch=True,
        user_note="Ưu tiên câu đầu và câu cuối",
        model_override="gemini-3.5-flash-lite",
    )
    assert not res_le.get("error")
    assert all(s in ("label_extract", "extract") for s, _, _ in recorded)
    assert all("Ưu tiên câu đầu và câu cuối" in p and m == "gemini-3.5-flash-lite" for _, p, m in recorded)
    assert ws.list_draft_versions()[0]["source"] == "ai:label_extract"
    assert ws.list_draft_versions()[0]["note"] == "[Model: gemini-3.5-flash-lite] [Ghi chú AI] Ưu tiên câu đầu và câu cuối"


def test_bug_074_strict_model_override_locks_model_no_fallback_and_thread_isolated(tmp_path, monkeypatch):
    """BUG-074 (2): GeminiClient với bind_model_override khóa cứng đúng model đã chọn:
    vượt model_by_step & reserve_lite_until_non_lite_exhausted, 0 fallback khi hết RPD/503/outage,
    ghi model_override vào log, và hoàn toàn cách ly giữa các luồng chạy song song."""
    import json
    import threading
    import time as _t
    from types import SimpleNamespace
    import pytest

    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMAllModelsOutageError, LLMError, bind_model_override

    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["gemini"]["backoff_base_s"] = 0.01
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["min_interval_s"] = {m: 0.0 for m in (
        "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"
    )}
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]
    cfg["gemini"]["use_streaming"] = False
    cfg["gemini"]["background_execution"] = "never"
    cfg["gemini"]["reserve_lite_until_non_lite_exhausted"] = True
    cfg["gemini"]["allow_lite_on_all_non_lite_outage"] = True
    cfg["gemini"]["model_outage_threshold"] = 1
    cfg["gemini"]["model_outage_cooldown_s"] = 180
    cfg["gemini"]["max_503_retries_per_model"] = 1

    calls: list[tuple[str, str]] = []
    fail_models: set[str] = set()
    call_lock = threading.Lock()
    barrier = threading.Barrier(2)
    use_barrier = {"on": False}

    class _FakeErr503(Exception):
        status_code = 503

    class _FakeInteractions:
        def __init__(self, key: str):
            self._key = key

        def create(self, **kwargs):
            model = kwargs["model"]
            with call_lock:
                calls.append((self._key, model))
            if use_barrier["on"]:
                try:
                    barrier.wait(timeout=3.0)
                except threading.BrokenBarrierError:
                    pass
            if model in fail_models:
                raise _FakeErr503("503 UNAVAILABLE: high demand")
            return SimpleNamespace(
                id="int_ok",
                status="completed",
                output_text=json.dumps({"ok": True, "m": model}),
                usage=SimpleNamespace(
                    total_input_tokens=10,
                    total_output_tokens=10,
                    total_thought_tokens=0,
                    total_cached_tokens=0,
                    total_tokens=20,
                ),
            )

    class _FakeGenai:
        class Client:
            def __init__(self, api_key: str, **_kw):
                self.interactions = _FakeInteractions(api_key)

    cli = GeminiClient(cfg, ["KEY_A_1234", "KEY_B_5678"])
    cli._genai = _FakeGenai
    cli._clients.clear()
    monkeypatch.setattr(cli, "sync_keys", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "sync_config", lambda *a, **kw: None)

    log_dir = tmp_path / "work" / "S74" / "logs"

    # A) Vượt model_by_step (label_extract mặc định là 3.8-flash; judge mặc định là 3.5-flash-lite)
    with bind_model_override("gemini-4-hydrogen"):
        r_le = cli.generate_json("label_extract", "sys", "prompt A", {}, log_dir=log_dir, attempt=1)
        r_j = cli.generate_json("judge", "sys", "prompt B", {}, log_dir=log_dir, attempt=1)
    assert r_le.model == "gemini-4-hydrogen"
    assert r_j.model == "gemini-4-hydrogen"
    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 2
    assert json.loads(log_files[0].read_text(encoding="utf-8")).get("model_override") == "gemini-4-hydrogen"

    # B) Vượt reserve_lite_until_non_lite_exhausted=True khi user chủ động chọn *-lite cho bước abstract
    calls.clear()
    with bind_model_override("gemini-3.5-flash-lite"):
        r_lite = cli.generate_json("abstract", "sys", "prompt C", {}, attempt=1)
    assert r_lite.model == "gemini-3.5-flash-lite"
    assert [m for _, m in calls] == ["gemini-3.5-flash-lite"]

    # C) Hết RPD trên tất cả key của model đã chọn -> 0 gọi model khác, báo lỗi rõ tên model khóa
    calls.clear()
    for k in cli._api_keys:
        cli._exhausted.add((k, "gemini-4-hydrogen"))
        cli._exhausted_meta[(k, "gemini-4-hydrogen")] = {"reason": "429_daily"}
    with bind_model_override("gemini-4-hydrogen"):
        with pytest.raises(LLMError) as exc_rpd:
            cli.generate_json("abstract", "sys", "prompt D", {}, attempt=1)
    assert calls == []
    assert "gemini-4-hydrogen" in str(exc_rpd.value)
    assert "đã khóa cứng model" in str(exc_rpd.value)
    for k in cli._api_keys:
        cli._exhausted.discard((k, "gemini-4-hydrogen"))
        cli._exhausted_meta.pop((k, "gemini-4-hydrogen"), None)

    # D) Model khóa gặp 503 -> fail-fast sau đúng 1 phát, KHÔNG fallback sang 3.6/lite dù allow_lite_on_all_non_lite_outage=True
    calls.clear()
    fail_models.add("gemini-3.8-flash")
    with bind_model_override("gemini-3.8-flash"):
        with pytest.raises(LLMAllModelsOutageError) as exc_503:
            cli.generate_json("abstract", "sys", "prompt E", {}, attempt=1)
    assert [m for _, m in calls] == ["gemini-3.8-flash"]
    assert "gemini-3.8-flash" in str(exc_503.value)
    assert "đã khóa cứng model" in str(exc_503.value)

    # D2) Gọi lại ngay khi 3.8-flash đang hạ nhiệt outage -> 0 lượt API thừa!
    calls.clear()
    with bind_model_override("gemini-3.8-flash"):
        with pytest.raises(LLMAllModelsOutageError) as exc_out:
            cli.generate_json("abstract", "sys", "prompt E2", {}, attempt=1)
    assert calls == []
    assert "gemini-3.8-flash" in str(exc_out.value)
    assert cli.get_earliest_outage_remaining_s("abstract", model_override="gemini-3.8-flash") > 0.0
    assert cli.get_earliest_outage_remaining_s("abstract", model_override="gemini-3.6-flash") == 0.0
    fail_models.clear()
    cli._model_outage_until.clear()
    cli._model_recovering.clear()

    # E) Cách ly đa luồng: 2 luồng chạy đồng thời trên cùng 1 GeminiClient
    calls.clear()
    use_barrier["on"] = True
    thread_models: dict[str, str] = {}

    def _w1():
        with bind_model_override("gemini-3.5-flash-lite"):
            thread_models["t1"] = cli.generate_json("abstract", "sys", "prompt T1", {}, attempt=1).model

    def _w2():
        thread_models["t2"] = cli.generate_json("abstract", "sys", "prompt T2", {}, attempt=1).model

    t1 = threading.Thread(target=_w1)
    t2 = threading.Thread(target=_w2)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    use_barrier["on"] = False
    assert thread_models == {"t1": "gemini-3.5-flash-lite", "t2": "gemini-4-hydrogen"}


def test_bug_074_api_rerun_note_strict_model_validation_and_outage_bypass(tmp_path, monkeypatch):
    """BUG-074 (3): API /api/file/<stem>/rerun validate model, truyền note & model_override xuống pipeline/log,
    không auto-retry vô ích khi model khóa hết RPD, và bỏ qua hàng chờ outage của model khác khi chọn model khỏe."""
    import shutil
    import time as _t
    import pytest

    from tomtat.config import load_config
    from tomtat.llm import LLMError, MockClient, get_active_model_override
    from tomtat.web import create_app

    fixture = PROJECT_ROOT / "samples" / "M54629.docx"
    assert fixture.exists()

    cfg = load_config(root=PROJECT_ROOT)
    cfg["paths"]["input"] = str(tmp_path / "input")
    cfg["paths"]["output"] = str(tmp_path / "output")
    cfg["paths"]["work"] = str(tmp_path / "work")
    cfg["paths"]["prompts"] = str(PROJECT_ROOT / "prompts")
    cfg["batch_auto_retries"] = 2
    cfg["batch_retry_cooldown_s"] = 30.0
    monkeypatch.setattr(cfg, "reload", lambda: cfg)

    inp_dir = tmp_path / "input"
    inp_dir.mkdir(parents=True, exist_ok=True)
    docx_path = inp_dir / "M74002.docx"
    shutil.copy(fixture, docx_path)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # 1) HTML & /api/files trả đầy đủ danh sách configured_models
    html_home = tc.get("/").get_data(as_text=True)
    assert 'id="sel-rerun-model"' in html_home
    assert 'value="gemini-4-hydrogen"' in html_home
    assert 'id="ai-note"' in html_home

    files_resp = tc.get("/api/files").get_json()
    assert "gemini-4-hydrogen" in (files_resp.get("configured_models") or [])
    assert "gemini-3.5-flash-lite" in (files_resp.get("configured_models") or [])

    # 2) Chặn model không hợp lệ với HTTP 400
    r_bad = tc.post(
        "/api/file/M74002/rerun",
        json={"step": "all", "model": "gemini-khong-ton-tai", "mock": True, "ignore_mismatch": True},
    )
    assert r_bad.status_code == 400
    assert r_bad.get_json().get("validation_error") is True

    # 3) Chạy lại với model khóa + ghi chú -> lưu version note & xuất model_override trong logs
    r_ok = tc.post(
        "/api/file/M74002/rerun",
        json={
            "step": "all",
            "model": "gemini-3.6-flash",
            "note": "Nhấn mạnh mốc 1/7/2026 và 30%",
            "mock": True,
            "ignore_mismatch": True,
        },
    )
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["ok"] is True
    assert d_ok["model_override"] == "gemini-3.6-flash"
    assert d_ok["state"]["abstract"]["model_used"] == "gemini-3.6-flash"
    assert d_ok["versions"][0]["note"] == "[Model: gemini-3.6-flash] [Ghi chú AI] Nhấn mạnh mốc 1/7/2026 và 30%"

    logs_resp = tc.get("/api/file/M74002/logs").get_json()
    assert any(item.get("model_override") == "gemini-3.6-flash" for item in (logs_resp.get("logs") or []))

    # 4) Khi non-lite đang bão 503 (outage pause), chạy lại async với model khỏe (3.5-flash-lite) KHÔNG bị kẹt hàng chờ outage!
    class _OutageBypassClient(MockClient):
        backoff_max = 2.0

        def get_earliest_outage_remaining_s(self, step=None, *, model_override=None):
            if model_override == "gemini-3.5-flash-lite":
                return 0.0
            return 120.0

    bypass_cli = _OutageBypassClient(cfg)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: bypass_cli)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    with mgr._slot_cv:
        mgr._outage_pause_until = _t.time() + 120.0
        mgr._outage_pause_reason = "Bão 503 non-lite"

    r_byp = tc.post(
        "/api/file/M74002/rerun",
        json={
            "step": "from_abstract",
            "model": "gemini-3.5-flash-lite",
            "note": "Chạy nhanh bằng lite",
            "async": True,
            "mock": False,
            "ignore_mismatch": True,
        },
    )
    assert r_byp.status_code == 202
    byp_data = r_byp.get_json()
    assert byp_data["outage_paused"] is False
    assert byp_data["queued"] is False
    byp_job_id = byp_data["job_id"]
    dl = _t.monotonic() + 5.0
    while _t.monotonic() < dl:
        bst = tc.get("/api/batch/status").get_json()
        rec = (bst.get("recent_rerun_results") or {}).get("M74002")
        if rec and rec.get("job_id") == byp_job_id and not bst.get("all_running"):
            assert rec["ok"] is True
            break
        _t.sleep(0.02)
    else:
        pytest.fail("Rerun khóa cứng model khỏe không hoàn tất ngay trong lúc non-lite đang outage")

    with mgr._slot_cv:
        mgr._outage_pause_until = 0.0
        mgr._outage_pause_reason = ""

    # 5) Khi model khóa hết RPD (nhưng model khác vẫn còn RPD) -> trả 400 ngay sau đúng 1 lần gọi (không ngủ retry 30s)
    strict_calls = {"n": 0}

    class _StrictExhaustedClient(MockClient):
        backoff_max = 2.0

        def _all_configured_models(self):
            return ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]

        def _has_available_key(self, model):
            return model != "gemini-4-hydrogen"

        def generate_json(self, step, system, prompt, schema, **kwargs):
            strict_calls["n"] += 1
            m = get_active_model_override()
            raise LLMError(
                f"Gọi Gemini thất bại ở bước {step}: Model bạn đã chọn ({m}) đã hết hạn mức RPD "
                "trên tất cả 1 API key — đã khóa cứng model nên không tự chuyển sang model khác."
            )

    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda c, force_mock=False: _StrictExhaustedClient(cfg))
    t0 = _t.monotonic()
    r_exh = tc.post(
        "/api/file/M74002/rerun",
        json={"step": "from_abstract", "model": "gemini-4-hydrogen", "mock": False, "ignore_mismatch": True},
    )
    elapsed = _t.monotonic() - t0
    assert r_exh.status_code == 400
    assert strict_calls["n"] == 1
    assert elapsed < 5.0
    assert "đã khóa cứng model" in (r_exh.get_json().get("error") or "")


def test_bug_074_frontend_ai_note_and_model_selector_contract():
    """BUG-074 (4): Kiểm tra hợp đồng HTML/CSS/JS và runtime Node ESM cho #sel-rerun-model, #ai-note,
    cập nhật RPD động, tự xóa ghi chú khi đổi file, giữ đúng 4 nút data-rerun (BUG-057) và badge log."""
    import re
    import shutil
    import subprocess
    import textwrap

    web_dir = PROJECT_ROOT / "src" / "tomtat" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = (web_dir / "static" / "app.css").read_text(encoding="utf-8")
    app_js = (web_dir / "static" / "app.js").read_text(encoding="utf-8")
    sidebar_js = (web_dir / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    editor_js = (web_dir / "static" / "modules" / "editor.js").read_text(encoding="utf-8")
    modals_js = (web_dir / "static" / "modules" / "modals.js").read_text(encoding="utf-8")

    # Giữ nguyên đúng 4 nút data-rerun theo BUG-057/BUG-063
    assert re.findall(r'data-rerun="([^"]+)"', html) == ["all", "from_extract", "from_abstract", "judge"]
    for el_id in ("sel-rerun-model", "btn-reset-rerun-model", "ai-note", "btn-clear-ai-note", "version-note"):
        assert f'id="{el_id}"' in html
    for cls in (".ai-rerun-panel", ".ai-rerun-controls", ".ai-model-select.is-locked", ".ai-note-input.has-note", ".log-badge-locked-model"):
        assert cls in css
    assert "syncAiRerunControlsUI" in app_js and "syncAiRerunControlsUI" in editor_js
    assert "syncRerunModelSelect" in sidebar_js
    assert "model_override" in modals_js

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

    function makeEl(id = "", tag = "div") {{
      const el = {{
        id, tagName: tag.toUpperCase(),
        value: "", textContent: "", innerHTML: "", disabled: false, title: "",
        dataset: {{}}, style: {{}}, children: [],
        get options() {{ return this.children; }},
        appendChild(c) {{ this.children.push(c); return c; }},
        addEventListener() {{}},
        setAttribute() {{}},
        removeAttribute(attr) {{ if (attr === "title") this.title = ""; }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
      }};
      Object.defineProperty(el, "innerHTML", {{
        get() {{ return this._ih || ""; }},
        set(v) {{ this._ih = v; if (v === "") this.children = []; }},
      }});
      el.classList = makeClassList();
      return el;
    }}

    const els = new Map();
    for (const id of [
      "rpd-models-list", "sel-rerun-model", "btn-reset-rerun-model", "ai-note", "btn-clear-ai-note",
      "sel-style", "txt-extract", "txt-abstract", "version-note", "empty-state", "editor-pane",
      "cur-filename", "cur-meta", "cur-status", "flags-box", "suspicious-review-banner",
      "query-box", "budget-hint", "ai-extract-ref", "ai-abstract-ref",
      "model-badge-label", "model-badge-extract", "model-badge-abstract", "model-badge-judge",
      "label-conf", "label-reason", "label-per-doc", "label-stale-prompt", "abstract-stale-prompt",
      "card-extract", "card-abstract", "judge-card", "judge-content",
      "stale-badge-extract", "stale-badge-abstract", "stale-badge-judge",
      "docs-container", "versions-list", "versions-count", "versions-count-btn",
      "cur-version-badge", "version-dirty-badge", "btn-save", "btn-rollback-prev",
      "btn-stop-file-ai", "btn-approve", "btn-manual-discard", "btn-resplit-units",
      "batch-progress", "btn-stop-batch", "btn-run-pending", "toast", "file-list", "done-list",
      "m-total", "m-ext", "m-compress", "m-abs", "m-abs-target", "m-ratio", "m-ratio-label",
      "m-edit-cov", "m-rouge2", "m-bart", "m-geval", "ext-word-inline", "abs-word-inline",
      "abs-target-inline", "issues-list", "verbatim-bar", "filter-status",
      "cnt-total", "cnt-draft", "cnt-unprocessed", "cnt-suspicious", "cnt-approved",
      "badge-pending", "done-count", "btn-clear-pending", "btn-clear-approved"
    ]) {{
      els.set(id, makeEl(id));
    }}
    els.get("sel-rerun-model").value = "auto";
    els.get("sel-style").value = "khoa học";
    els.get("txt-extract").value = "Nội dung trích chọn hợp lệ.";

    const sentRequests = [];
    globalThis.fetch = async (url, opts = {{}}) => {{
      const body = opts.body ? JSON.parse(opts.body) : null;
      sentRequests.push({{ url, body }});
      if (url.endsWith("/rerun")) {{
        return {{
          ok: true, status: 202,
          json: async () => ({{ ok: true, accepted: true, job_id: "j1", queued: false, batch_status: {{}} }}),
        }};
      }}
      if (url.endsWith("/suspicious-decision")) {{
        return {{
          ok: true, status: 200,
          json: async () => ({{
            ok: true,
            enqueued_in_batch: false,
            state: {{ stem: "S2", file: "S2.docx", status: "chua_xu_ly", status_vi: "chưa xử lý", is_suspicious: true, suspicious_decision: "valid", label: {{}}, extract: {{}}, abstract: {{}} }},
          }}),
        }};
      }}
      return {{ ok: true, status: 200, json: async () => ({{ files: [], rpd_status: [] }}) }};
    }};
    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: (tag) => makeEl("", tag),
      querySelectorAll: () => [],
      querySelector: () => null,
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderRpdStatus, syncRerunModelSelect }} = await import("{modules_dir}/sidebar.js");
    const {{ renderEditor, rerunStep, submitSuspiciousDecision, syncAiRerunControlsUI }} = await import("{modules_dir}/editor.js");
    const {{ buildLogSummaryHtml }} = await import("{modules_dir}/modals.js");

    // 1. syncRerunModelSelect cập nhật nhãn RPD sống và giữ nguyên model người dùng đang chọn
    els.get("sel-rerun-model").value = "gemini-3.6-flash";
    renderRpdStatus([
      {{ model: "gemini-4-hydrogen", used: 20, limit: 20, key_count: 1, exhausted_keys: 1, available_keys: 0 }},
      {{ model: "gemini-3.6-flash", used: 2, limit: 20, key_count: 1, exhausted_keys: 0, available_keys: 1 }},
    ]);
    assert.equal(els.get("sel-rerun-model").value, "gemini-3.6-flash");
    assert.ok(els.get("sel-rerun-model").classList.contains("is-locked"));
    assert.ok(!els.get("btn-reset-rerun-model").classList.contains("hidden"));
    const optTexts = els.get("sel-rerun-model").options.map((o) => o.textContent);
    assert.ok(optTexts.some((t) => t.includes("gemini-4-hydrogen") && t.includes("hết RPD")));
    assert.ok(optTexts.some((t) => t.includes("gemini-3.6-flash") && t.includes("còn 18/20")));

    // 2. rerunStep gửi note & model khóa trong payload và hiện tên model khóa ở toast
    store.CURRENT_STEM = "S1";
    store.CURRENT_STATE = {{ stem: "S1", file: "S1.docx", status: "da_co_nhap", status_vi: "đã có nháp", is_suspicious: false, label: {{ value: "khoa học" }}, extract: {{ text: "Nội dung trích chọn hợp lệ." }}, abstract: {{ text: "Bản biên soạn" }} }};
    store.CURRENT_UNITS = {{ docs: [], budget: {{ total_words: 100, extract_min: 10, extract_max: 50, extract_target_low: 20, extract_target_high: 45, extract_target_mid: 33 }}, query: "" }};
    els.get("ai-note").value = "Viết ngắn gọn thành 2 câu";
    syncAiRerunControlsUI();
    assert.ok(els.get("ai-note").classList.contains("has-note"));
    assert.ok(!els.get("btn-clear-ai-note").classList.contains("hidden"));
    await rerunStep("from_abstract");
    const rerunReq = sentRequests.find((r) => r.url.includes("/S1/rerun"));
    assert.ok(rerunReq);
    assert.equal(rerunReq.body.note, "Viết ngắn gọn thành 2 câu");
    assert.equal(rerunReq.body.model, "gemini-3.6-flash");
    assert.ok(els.get("toast").textContent.includes("gemini-3.6-flash"));

    // 3. Chuyển sang file khác (S2): #ai-note tự xóa trắng, #sel-rerun-model giữ nguyên
    store.RUNNING_STEMS.clear();
    store.LOCAL_RERUN_STEMS.clear();
    store.CURRENT_STEM = "S2";
    store.CURRENT_STATE = {{ stem: "S2", file: "S2.docx", status: "chua_xu_ly", status_vi: "chưa xử lý", is_suspicious: true, suspicious_decision: "", label: {{}}, extract: {{}}, abstract: {{}} }};
    renderEditor([]);
    assert.equal(els.get("ai-note").value, "");
    assert.equal(els.get("sel-rerun-model").value, "gemini-3.6-flash");

    // 4. submitSuspiciousDecision("valid") tự chạy AI nhưng KHÔNG mang theo #ai-note hay #sel-rerun-model khóa
    els.get("ai-note").value = "Ghi chú không được gửi";
    sentRequests.length = 0;
    await submitSuspiciousDecision("valid");
    const suspRerun = sentRequests.find((r) => r.url.includes("/S2/rerun"));
    assert.ok(suspRerun);
    assert.equal(suspRerun.body.note, undefined);
    assert.equal(suspRerun.body.model, undefined);

    // 5. buildLogSummaryHtml hiển thị badge chọn tay khi có model_override
    const sumHtml = buildLogSummaryHtml({{
      started_at: "2026-11-24T04:00:00", step: "abstract", attempt: 1, net_try: 1,
      model: "gemini-3.6-flash", model_override: "gemini-3.6-flash", duration_s: 3.2,
    }});
    assert.ok(sumHtml.includes("chọn tay"));
    """)

    proc = subprocess.run(
        [node_exe, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node test BUG-074 thất bại:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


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


def test_bug_076_all_non_lite_models_run_foreground_streaming_and_fail_fast_503(tmp_path, monkeypatch):
    """BUG-076:
    - config.yaml mặc định đặt background_execution='never', background_models=[], use_streaming=True
      để TẤT CẢ model non-lite (gemini-4-hydrogen, gemini-3.8-flash, gemini-3.6-flash) và *-lite
      đều chạy tiền cảnh (background=False, store=False, stream=True), tránh bị Google ngâm ~400s
      trong chế độ chạy nền trước khi trả 503.
    - Khi gemini-4-hydrogen và gemini-3.8-flash trả 503 ở tiền cảnh, hệ thống fail-fast trượt ngay
      sang gemini-3.6-flash trên luồng tiền cảnh, không gọi interactions.get/cancel/delete và
      không đánh dấu background=True trong log.
    """
    import json
    import yaml
    from types import SimpleNamespace
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    raw_cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
    g_raw = raw_cfg["gemini"]
    assert g_raw["background_execution"] == "never"
    assert g_raw["background_models"] == []
    assert g_raw["use_streaming"] is True

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["backoff_base_s"] = 0.05
    cfg["gemini"]["backoff_max_s"] = 2.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    create_calls = []
    bg_ops = []

    class _Err503(Exception):
        status_code = 503

    class _FakeFgStream:
        def __init__(self, payload: str):
            self._payload = payload

        def __iter__(self):
            yield SimpleNamespace(
                event_type="step.delta",
                delta=SimpleNamespace(type="text", text=self._payload),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(id="fg_ok", status="completed", usage=None),
            )

        def close(self):
            pass

    class _FakeFgInteractions:
        def create(self, *, stream=False, background=False, store=True, timeout=None, **kwargs):
            m = kwargs["model"]
            create_calls.append({"model": m, "background": background, "store": store, "stream": stream})
            if m in ("gemini-4-hydrogen", "gemini-3.8-flash"):
                raise _Err503(f"Error code: 503 - {m} is currently experiencing high demand")
            return _FakeFgStream('{"abstract": "Bản tóm tắt sạch.", "note": "ok"}')

        def get(self, *, id, stream=False, last_event_id=None, timeout=None):
            bg_ops.append(("get", id))
            raise AssertionError("Không được gọi interactions.get khi background_execution='never'")

        def cancel(self, *, id, timeout=None):
            bg_ops.append(("cancel", id))
            raise AssertionError("Không được gọi interactions.cancel khi background_execution='never'")

        def delete(self, *, id, timeout=None):
            bg_ops.append(("delete", id))
            raise AssertionError("Không được gọi interactions.delete khi background_execution='never'")

    client = GeminiClient(cfg, ["AIzaBug76_FGOnly_0001"])
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: SimpleNamespace(interactions=_FakeFgInteractions()))
    log_dir = tmp_path / "logs"

    res = client.generate_json(step="abstract", system="sys", prompt="prompt", schema={}, log_dir=log_dir)
    assert res.model == "gemini-3.6-flash"
    assert res.data == {"abstract": "Bản tóm tắt sạch.", "note": "ok"}
    assert [c["model"] for c in create_calls] == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]
    assert all(c["background"] is False and c["store"] is False and c["stream"] is True for c in create_calls)
    assert bg_ops == []

    # Kiểm tra các file log đều ghi nhận chạy tiền cảnh (không có background=True)
    log_files = sorted(log_dir.glob("*.json"))
    assert len(log_files) == 3
    for lf in log_files:
        rec = json.loads(lf.read_text(encoding="utf-8"))
        assert not rec.get("background"), f"Log {lf.name} không được đặt background=True"
        assert rec.get("stream") is True


def test_bug_077_sticky_cursor_advances_past_rpm_429_and_reaches_keys_7_to_11(tmp_path, monkeypatch):
    """BUG-077 (1):
    - Ở chế độ `sticky` + `max_errors_per_call=6` với 11 key: khi Key #1..#6 bị lỗi `429 RPM`
      (`limit: 5 requests per minute on Free Tier`) và dừng sớm ở lỗi thứ 6:
      1) Con trỏ `_model_cursor[model]` PHẢI tiến sang index 6 (Key #7) và lưu bền vào `quota_exhausted.json`.
      2) Thông báo lỗi KHÔNG được báo nhầm `'mọi key đều đã hết RPD'` và `_is_unrecoverable_batch_error`
         PHẢI trả `False` để batch/rerun tự thử lại được.
      3) Kể cả sau khi hết cooldown 65s và reload client từ đĩa, lượt gọi kế tiếp PHẢI đi thẳng sang
         Key #7 (không quay lại kẹt ở Key #1..#6) và bám chặt (sticky) vào Key #7 ở các lượt OK tiếp theo.
    - Tương tự khi Key #1..#6 bị `429_daily` và dừng sớm theo `max_errors_per_call=6` trong khi Key #7..#11
      vẫn còn RPD: không được báo nhầm `'mọi key đều đã hết RPD'`, và lượt kế tiếp dùng ngay Key #7.
    """
    import pytest
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient, LLMError
    from tomtat.services.batch_service import _is_unrecoverable_batch_error

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_min_interval_s", lambda m, c=None: 0.0)
    monkeypatch.setattr("tomtat.llm.gemini._COOLDOWN_S", 30.0)

    keys = [f"AIzaBug77Sticky_{i:04d}" for i in range(1, 12)]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False
    cfg["gemini"]["max_errors_per_call"] = 6
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    class _Err429(Exception):
        status_code = 429

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    tried_1: list[str] = []

    def call_rpm_first_6(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_ref, "_tls_call_key").value
        tried_1.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429(
                "Error code: 429 - {'error': {'message': 'rate_limit_exceeded: Rate limit exceeded for model "
                "gemini-4-hydrogen (limit: 5 requests per minute on Free Tier). Please retry in 31s.', 'code': '429'}}"
            )
        return '{"ok": true}', {}, "completed"

    c_ref = client
    monkeypatch.setattr(client, "_call_once", call_rpm_first_6)

    with pytest.raises(LLMError) as exc1:
        client.generate_json(step="abstract", system="sys", prompt="p1", schema={})

    err1_txt = str(exc1.value)
    assert tried_1 == keys[:6]
    assert "max_errors_per_call" in err1_txt
    assert "mọi key đều đã hết RPD" not in err1_txt
    assert "KHÔNG phải hết RPD ngày" in err1_txt
    assert _is_unrecoverable_batch_error(err1_txt) is False
    # Key #1..#6 chưa bị khóa exhausted (mới 1 strike) nhưng con trỏ đã tiến sang Key #7 (index 6)
    assert all((k, "gemini-4-hydrogen") not in client._exhausted for k in keys[:6])
    assert client._model_cursor["gemini-4-hydrogen"] == 6

    # Giả lập 6 phút sau (hết cooldown 65s) + reload client từ đĩa -> phải đi thẳng sang Key #7 và sticky tại Key #7!
    reloaded = GeminiClient(cfg, keys)
    reloaded._pair_cooldown.clear()
    reloaded._key_cooldown.clear()
    monkeypatch.setattr(reloaded, "_get_or_create_client", lambda k: object())
    tried_2: list[str] = []

    def call_after_reload(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(reloaded, "_tls_call_key").value
        tried_2.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429("Rate limit exceeded (limit: 5 requests per minute on Free Tier).")
        return '{"ok": "from_key_7"}', {}, "completed"

    monkeypatch.setattr(reloaded, "_call_once", call_after_reload)
    r2 = reloaded.generate_json(step="abstract", system="sys", prompt="p2", schema={})
    r3 = reloaded.generate_json(step="abstract", system="sys", prompt="p3", schema={})
    assert r2.model == "gemini-4-hydrogen" and r2.data == {"ok": "from_key_7"}
    assert r3.model == "gemini-4-hydrogen"
    assert tried_2 == [keys[6], keys[6]]  # đi thẳng sang Key #7 và bám chặt Key #7!

    # Kiểm tra nhánh 429_daily đụng max_errors_per_call=6 khi vẫn còn Key #7..#11 khả dụng:
    # không báo nhầm "mọi key đều đã hết RPD" và lượt sau đi ngay sang Key #7.
    cfg_daily = load_config()
    cfg_daily["paths"] = {"work": str(tmp_path / "work_daily")}
    cfg_daily["gemini"]["key_selection_strategy"] = "sticky"
    cfg_daily["gemini"]["hop_key_on_transient"] = False
    cfg_daily["gemini"]["max_errors_per_call"] = 6
    cfg_daily["gemini"]["backoff_base_s"] = 0.0
    cfg_daily["gemini"]["backoff_max_s"] = 0.0
    cfg_daily["gemini"]["global_min_dispatch_interval_s"] = 0.0
    cfg_daily["gemini"]["dispatch_jitter_s"] = [0.0, 0.0]

    c_daily = GeminiClient(cfg_daily, keys)
    monkeypatch.setattr(c_daily, "_get_or_create_client", lambda k: object())
    tried_daily: list[str] = []

    def call_daily_first_6(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c_daily, "_tls_call_key").value
        tried_daily.append(cur_k)
        if cur_k in keys[:6]:
            raise _Err429("Rate limit exceeded for model gemini-4-hydrogen (limit: 20 requests per day on Free Tier).")
        return '{"ok": "key7_daily"}', {}, "completed"

    monkeypatch.setattr(c_daily, "_call_once", call_daily_first_6)
    with pytest.raises(LLMError) as exc_d:
        c_daily.generate_json(step="abstract", system="sys", prompt="pd1", schema={})
    assert "mọi key đều đã hết RPD" not in str(exc_d.value)
    assert _is_unrecoverable_batch_error(str(exc_d.value)) is False
    assert c_daily._model_cursor["gemini-4-hydrogen"] == 6

    tried_daily.clear()
    res_d2 = c_daily.generate_json(step="abstract", system="sys", prompt="pd2", schema={})
    assert res_d2.data == {"ok": "key7_daily"}
    assert tried_daily == [keys[6]]


def test_bug_077_sticky_skips_active_429_cooldown_while_preserving_min_interval_pacing(tmp_path, monkeypatch):
    """BUG-077 (2):
    - Ở chế độ `sticky`:
      1) Key khỏe chỉ đang chờ `min_interval_s` (không bị phạt cooldown 429) VẪN được bám chặt (không nhảy sang Key #2).
      2) Key đang bị phạt cooldown 429 (`_pair_cooldown > now`) PHẢI bị bỏ qua sang key khỏe kế tiếp (wait_s == 0)
         kể cả khi `_model_cursor` đang trỏ vào key đang cooldown.
      3) Khi TẤT CẢ key còn lại đều đang cooldown 429, chọn key hết cooldown sớm nhất.
      4) Lỗi 503 với `hop_key_on_transient=False` tuyệt đối KHÔNG đẩy con trỏ sticky sang key khác.
    """
    import time as _t
    from tomtat.config import load_config
    from tomtat.llm import GeminiClient

    monkeypatch.setattr("tomtat.llm._get_quota_cycle_date", lambda: "2026-11-24")
    keys = ["AIzaBug77Pace_0001", "AIzaBug77Pace_0002", "AIzaBug77Pace_0003"]
    monkeypatch.setattr("tomtat.config.get_api_keys", lambda root=None: keys)

    cfg = load_config()
    cfg["paths"] = {"work": str(tmp_path / "work")}
    cfg["gemini"]["key_selection_strategy"] = "sticky"
    cfg["gemini"]["hop_key_on_transient"] = False
    cfg["gemini"]["min_interval_s"] = {"gemini-4-hydrogen": 15.0}
    cfg["gemini"]["rpm_limits"] = {"gemini-4-hydrogen": 5}
    cfg["gemini"]["backoff_base_s"] = 0.0
    cfg["gemini"]["backoff_max_s"] = 0.0
    cfg["gemini"]["global_min_dispatch_interval_s"] = 0.0

    client = GeminiClient(cfg, keys)
    monkeypatch.setattr(client, "_get_or_create_client", lambda k: object())
    H = "gemini-4-hydrogen"

    # 1. Key #1 khỏe chỉ đang chờ min_interval_s -> lượt 2 vẫn sticky trên Key #1 (wait ~15s)
    k1, _, w1, _ = client._acquire_paced_key_client_with_ts(H)
    k2, _, w2, _ = client._acquire_paced_key_client_with_ts(H)
    assert k1 == keys[0] and w1 == 0.0
    assert k2 == keys[0] and w2 >= 14.0

    # 2. Đặt Key #1 vào cooldown 429 (65s) và giữ cursor=0 -> sticky phải bỏ qua Key #1 sang Key #2 ngay (0s wait)
    with client._key_lock:
        client._model_cursor[H] = 0
        client._set_cooldown(keys[0], 65.0, model=H, reason="rpm")
    k_skip, _, w_skip, _ = client._acquire_paced_key_client_with_ts(H)
    assert k_skip == keys[1]
    assert w_skip == 0.0
    assert client._model_cursor[H] == 1

    # 3. Khi cả 3 key đều đang cooldown 429 -> chọn key hết cooldown sớm nhất (Key #3 với 20s)
    now_t = _t.time()
    with client._key_lock:
        client._model_cursor[H] = 0
        client._pair_cooldown[(keys[0], H)] = now_t + 60.0
        client._pair_cooldown[(keys[1], H)] = now_t + 45.0
        client._pair_cooldown[(keys[2], H)] = now_t + 20.0
    k_earliest, _, w_earliest, _ = client._acquire_paced_key_client_with_ts(H)
    assert k_earliest == keys[2]
    assert 15.0 <= w_earliest <= 25.0

    # 4. Gặp 503 với hop_key_on_transient=False: con trỏ sticky PHẢI giữ nguyên tại Key #1
    cfg2 = load_config()
    cfg2["paths"] = {"work": str(tmp_path / "work_503")}
    cfg2["gemini"]["key_selection_strategy"] = "sticky"
    cfg2["gemini"]["hop_key_on_transient"] = False
    cfg2["gemini"]["min_interval_s"] = 0.0
    cfg2["gemini"]["rpm_limits"] = {}
    cfg2["gemini"]["backoff_base_s"] = 0.0
    cfg2["gemini"]["backoff_max_s"] = 0.0
    cfg2["gemini"]["global_min_dispatch_interval_s"] = 0.0
    monkeypatch.setattr("tomtat.llm.base.get_model_rpm_per_key", lambda m, c=None: 10_000)
    monkeypatch.setattr("tomtat.llm.gemini.get_model_rpm_per_key", lambda m, c=None: 10_000)

    c503 = GeminiClient(cfg2, keys)
    monkeypatch.setattr(c503, "_get_or_create_client", lambda k: object())

    class _Err503(Exception):
        status_code = 503

    seen_503: list[tuple[str, str]] = []

    def call_503_h(model_name, step, system, prompt, schema, client_obj=None, *, client=None):
        cur_k = getattr(c503, "_tls_call_key").value
        seen_503.append((model_name, cur_k))
        if model_name == H:
            raise _Err503("503 high demand")
        return '{"ok": true}', {}, "completed"

    monkeypatch.setattr(c503, "_call_once", call_503_h)
    r503 = c503.generate_json(step="abstract", system="sys", prompt="p503", schema={})
    assert r503.model == "gemini-3.8-flash"
    assert {k for _, k in seen_503} == {keys[0]}
    assert c503._model_cursor[H] == 0


# ═══════════════════════════════════════════════════════════════════════════════
# BUG-083: Đổi phong cách chức năng không được đánh dấu stale oan bước extract
#          (vì label và extract hoàn toàn độc lập); chỉ đánh dấu abstract & judge
# ═══════════════════════════════════════════════════════════════════════════════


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


# ---------------------------------------------------------------------------
# BUG-084: Chuyển file bị delay (~200-250ms) và bấm Duyệt mất ~6-7 giây do
#          evaluate_learned_suspicious() tokenize & chạy TF-IDF toàn bộ corpus
#          từ đầu ở mọi lần gọi (/api/files × N file, /api/file/<stem> × 3 lần)
# ---------------------------------------------------------------------------

def test_bug_084_learned_suspicious_indexed_exact_equivalence_and_cache_invalidation(tmp_path, monkeypatch):
    """BUG-084 (1):
    - Chỉ mục TF-IDF dựng sẵn trong `evaluate_learned_suspicious` phải cho kết quả toán học
      trùng khớp hoàn toàn với bản tính toàn bộ `_compute_tfidf_cosine_batch` trên cả bài sạch,
      bài trùng mẫu hủy, bài trùng bài hợp lệ (margin), và trường hợp `exclude_stem` nằm trong corpus.
    - `evaluate_suspicious_rules` cache theo digest nội dung, không bị nhiễm khi sửa dict trả về
      và tự tính lại ngay khi nội dung `units` thay đổi.
    - Ghi cập nhật `learned_memory.json` (duyệt bài / phản hồi nghi hủy / reset hiệu chỉnh) phải
      vô hiệu hóa cache chỉ mục ngay lập tức (kể cả trong cùng 1 tick thời gian tệp).
    """
    from tomtat.checks import suspicious as susp_mod
    from tomtat import memory as mem_mod

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    def _mk_units(stem: str, text: str) -> dict:
        w = len(text.split())
        return {
            "file": f"{stem}.docx",
            "docs": [{"n": 1, "words": w, "units": [{"id": 1, "words": w, "text": text}]}],
            "budget": {"total_words": w},
        }

    # Tạo 120 bài đã duyệt + 3 bài valid + 2 bài invalid trong learned_memory.json
    approved_hist = []
    for i in range(120):
        txt = (
            f"Báo cáo kinh tế xã hội số {i} phân tích tăng trưởng xuất khẩu nông sản, công nghiệp chế biến, "
            f"hạ tầng giao thông vùng đồng bằng sông Cửu Long và kế hoạch chuyển đổi số năm {2020 + (i % 7)}. "
            f"Các chuyên gia nhận định chính sách tín dụng xanh sẽ thúc đẩy doanh nghiệp mở rộng sản xuất bền vững."
        )
        u_i = _mk_units(f"APP{i:03d}", txt)
        approved_hist.append({
            "stem": f"APP{i:03d}",
            "n_docs": 1,
            "human_approved": "báo chí - công luận",
            "snippet": txt,
            "features": mem_mod.extract_document_features(u_i),
        })

    spam_1 = (
        "Xả kho siêu khuyến mãi giảm giá sốc cuối tuần cho khách hàng đặt mua combo mỹ phẩm dưỡng trắng da cao cấp. "
        "Inbox ngay số điện thoại để nhận mã freeship toàn quốc và quà tặng kèm đơn hàng trong hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu phát hiện hàng giả hàng nhái, số lượng ưu đãi rất có hạn."
    )
    spam_2 = (
        "Siêu khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da chính hãng. "
        "Nhắn tin inbox số điện thoại để nhận ngay mã freeship toàn quốc cùng quà tặng hấp dẫn hôm nay. "
        "Hoàn tiền gấp đôi nếu hàng nhái, số lượng ưu đãi có hạn dành riêng cho khách chốt đơn sớm."
    )
    valid_special = (
        "Chính phủ ban hành nghị quyết mới về phát triển hạ tầng năng lượng tái tạo điện gió ngoài khơi "
        "và lưới truyền tải điện quốc gia giai đoạn 2026 đến 2035 nhằm đảm bảo an ninh năng lượng."
    )

    susp_hist = [
        {
            "stem": "INV001",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": mem_mod.extract_document_features(_mk_units("INV001", spam_1)),
            "snippet": spam_1,
        },
        {
            "stem": "INV002",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": mem_mod.extract_document_features(_mk_units("INV002", spam_2)),
            "snippet": spam_2,
        },
        {
            "stem": "VAL001",
            "decision": "valid",
            "source": "auto_flagged",
            "user_reason": "",
            "triggered_rules": ["url_dump"],
            "features": mem_mod.extract_document_features(_mk_units("VAL001", valid_special)),
            "snippet": valid_special,
        },
    ]

    mem_data = mem_mod._default_memory()
    mem_data["approved_history"] = approved_hist
    mem_data["suspicious_history"] = susp_hist
    mem_data["suspicious_rule_stats"] = mem_mod.recompute_suspicious_rule_stats(susp_hist)
    with mem_mod._MEMORY_LOCK:
        mem_mod._save_memory_unlocked(work_dir, mem_data)

    # Hàm tham chiếu tính trực tiếp toàn bộ corpus bằng _compute_tfidf_cosine_batch
    def _ref_eval(units_data: dict, excl: str) -> dict:
        m = mem_mod.load_memory(work_dir)
        cal_dis = bool(m.get("suspicious_calibration_disabled", False))
        rstats = m.get("suspicious_rule_stats") or {}
        supp = set() if cal_dis else {
            rid for rid, info in rstats.items()
            if isinstance(info, dict) and info.get("suppressed") and rid not in mem_mod.HARD_SUSPICIOUS_RULES
        }
        sh = list(m.get("suspicious_history") or [])
        ah = list(m.get("approved_history") or [])
        invs = [h for h in sh if isinstance(h, dict) and h.get("decision") == "invalid" and str(h.get("stem") or "") != excl and h.get("snippet")]
        if not invs:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        q_txt = mem_mod._full_text_from_units(units_data, max_chars=1200)
        q_toks = mem_mod._tokenize_vi(q_txt)
        if len(q_toks) < 6:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        q_feat = mem_mod.extract_document_features(units_data)
        vals, seen_v = [], set()
        for h in sh:
            if not isinstance(h, dict) or h.get("decision") != "valid":
                continue
            sn = str(h.get("stem") or "")
            if not sn or sn == excl or sn in seen_v or not h.get("snippet"):
                continue
            seen_v.add(sn)
            vals.append(h)
        for h in ah[:300]:
            if not isinstance(h, dict):
                continue
            sn = str(h.get("stem") or "")
            if not sn or sn == excl or sn in seen_v or not h.get("snippet"):
                continue
            seen_v.add(sn)
            vals.append(h)
        sims = mem_mod._compute_tfidf_cosine_batch(q_toks, [mem_mod._tokenize_vi(it.get("snippet")) for it in (invs + vals)])
        n_inv = len(invs)
        inv_m = []
        for it, ts in zip(invs, sims[:n_inv]):
            if ts < mem_mod.LEARNED_SUSP_MIN_TEXT_SIM:
                continue
            ss = mem_mod._structural_similarity(q_feat, it.get("features"))
            inv_m.append((0.75 * ts + 0.25 * ss, ts, it))
        if not inv_m:
            return {"suppressed_rules": supp, "learned_reasons": [], "best_invalid_match": None}
        v_sc = []
        for it, ts in zip(vals, sims[n_inv:]):
            if ts <= 0.0:
                continue
            ss = mem_mod._structural_similarity(q_feat, it.get("features"))
            v_sc.append(0.75 * ts + 0.25 * ss)
        bv = max(v_sc, default=0.0)
        inv_m.sort(key=lambda x: (-x[0], -x[1]))
        tc_v, tt_v, ti = inv_m[0]
        trig, ms = False, tc_v
        if tc_v >= mem_mod.LEARNED_SUSP_SINGLE_THRESHOLD and tc_v >= bv + mem_mod.LEARNED_SUSP_VALID_MARGIN:
            trig = True
        elif len(inv_m) >= 2:
            sc_v = inv_m[1][0]
            avg2 = (tc_v + sc_v) / 2.0
            if sc_v >= mem_mod.LEARNED_SUSP_CLUSTER_SECOND_MIN and avg2 >= mem_mod.LEARNED_SUSP_CLUSTER_AVG_THRESHOLD and avg2 >= bv + mem_mod.LEARNED_SUSP_VALID_MARGIN:
                trig, ms = True, avg2
        reasons, bm = [], None
        if trig:
            rs = str(ti.get("stem") or "")
            rr = str(ti.get("user_reason") or "").strip()
            suf = f", lý do trước đó: {rr}" if rr else ""
            reasons.append(f"[Học từ bài đã hủy] Nội dung & cấu trúc rất giống bài đã hủy `{rs}` (độ tương đồng {int(round(ms*100))}%{suf}).")
            bm = {"ref_stem": rs, "score": round(ms, 3), "text_sim": round(tt_v, 3), "best_valid_sim": round(bv, 3), "user_reason": rr}
        return {"suppressed_rules": supp, "learned_reasons": reasons, "best_invalid_match": bm}

    spam_new = (
        "Khuyến mãi xả kho giảm giá sốc cuối tuần khi đặt mua combo mỹ phẩm dưỡng trắng da cao cấp chính hãng. "
        "Inbox ngay số điện thoại nhận mã freeship toàn quốc và quà tặng kèm đơn hàng hôm nay. "
        "Cam kết hoàn tiền gấp đôi nếu hàng giả, số lượng ưu đãi có hạn cho khách đặt mua sớm."
    )
    clean_new = (
        "Bệnh viện tuyến trung ương triển khai kỹ thuật phẫu thuật nội soi ít xâm lấn giúp bệnh nhân hồi phục "
        "nhanh chóng, giảm thời gian nằm viện và tiết kiệm chi phí điều trị đáng kể cho người dân."
    )

    test_cases = [
        ("NEW_CLEAN", _mk_units("NEW_CLEAN", clean_new)),
        ("NEW_SPAM", _mk_units("NEW_SPAM", spam_new)),
        ("APP010", _mk_units("APP010", approved_hist[10]["snippet"])),
        ("INV001", _mk_units("INV001", spam_1)),
        ("VAL001", _mk_units("VAL001", valid_special)),
    ]
    for stem, u_case in test_cases:
        got = mem_mod.evaluate_learned_suspicious(work_dir, u_case, exclude_stem=stem)
        exp = _ref_eval(u_case, stem)
        assert got == exp, f"Lệch kết quả với stem={stem}: got={got} != exp={exp}"

    assert mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")["learned_reasons"]
    assert not mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_CLEAN", clean_new), exclude_stem="NEW_CLEAN")["learned_reasons"]

    # Cache hit: gọi lại không chạy lại _tokenize_vi
    orig_tok = mem_mod._tokenize_vi
    tok_calls = []
    monkeypatch.setattr(mem_mod, "_tokenize_vi", lambda txt: (tok_calls.append(txt), orig_tok(txt))[1])
    _ = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_CLEAN", clean_new), exclude_stem="NEW_CLEAN")
    _ = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")
    assert len(tok_calls) == 0, f"Cache hit không được chạy lại _tokenize_vi, nhưng đã chạy {len(tok_calls)} lần"

    # Kiểm tra vô hiệu hóa cache ngay khi xóa mẫu invalid khỏi bộ nhớ
    monkeypatch.setattr(mem_mod, "_tokenize_vi", orig_tok)
    mem_mod.delete_suspicious_history_item(work_dir, "INV001")
    mem_mod.delete_suspicious_history_item(work_dir, "INV002")
    after_del = mem_mod.evaluate_learned_suspicious(work_dir, _mk_units("NEW_SPAM", spam_new), exclude_stem="NEW_SPAM")
    assert after_del["learned_reasons"] == []

    # Kiểm tra cache evaluate_suspicious_rules theo content digest và chống đột biến
    uncached_calls = []
    orig_uncached = susp_mod._evaluate_suspicious_rules_uncached
    monkeypatch.setattr(
        susp_mod,
        "_evaluate_suspicious_rules_uncached",
        lambda d: (uncached_calls.append(1), orig_uncached(d))[1],
    )
    u_mut = _mk_units("MUT01", "Đoạn quá ngắn chỉ năm từ.")
    hits_1 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert len(hits_1) == 1 and hits_1[0]["rule_id"] == "too_short"
    hits_1[0]["rule_id"] = "corrupted_by_caller"
    hits_2 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert hits_2[0]["rule_id"] == "too_short", "Đột biến kết quả trả về không được làm hỏng cache"
    assert len(uncached_calls) == 1, "Lần gọi thứ 2 với nội dung không đổi phải trúng cache"
    # Đổi nội dung in-place -> digest đổi -> bắt buộc tính lại
    u_mut["docs"][0]["units"][0]["text"] = clean_new
    u_mut["docs"][0]["units"][0]["words"] = len(clean_new.split())
    hits_3 = susp_mod.evaluate_suspicious_rules(u_mut)
    assert hits_3 == []
    assert len(uncached_calls) == 2


def test_bug_084_fast_file_switch_files_list_and_approve_with_large_memory(tmp_path, make_docx, monkeypatch):
    """BUG-084 (2):
    Với 50 file trong input/ + 180 bài duyệt và 2 bài hủy trong learned_memory.json:
    - GET /api/files (warm) và ngay sau POST /approve phải phản hồi nhanh (< 600ms, không quét lại
      toàn bộ 180 snippet corpus trên mỗi file).
    - GET /api/file/<stem> không gọi trùng sync_suspicious_state qua inspect_file và phản hồi < 150ms.
    """
    import time as _time
    from tomtat import memory as mem_mod
    from tomtat.services.file_service import FileService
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
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)

    # Tạo 50 file .docx có nháp đạt chuẩn sẵn để chuyển file và duyệt thử
    base_sents = [
        "Ngành công nghệ thông tin Việt Nam ghi nhận mức tăng trưởng ổn định trong năm nay nhờ nhu cầu chuyển đổi số mạnh mẽ từ doanh nghiệp vừa và nhỏ.",
        "Nhiều đơn vị đã đầu tư xây dựng hạ tầng dữ liệu tập trung nhằm nâng cao hiệu quả vận hành và phục vụ khách hàng tốt hơn.",
        "Các chương trình đào tạo nhân lực kỹ thuật số tại trường đại học được mở rộng để đáp ứng yêu cầu thực tiễn của thị trường lao động.",
        "Chuyên gia dự báo doanh thu xuất khẩu phần mềm và dịch vụ công nghệ sẽ tiếp tục duy trì đà tăng tích cực trong các quý tới.",
        "Bên cạnh đó, việc chuẩn hóa an toàn thông tin và bảo vệ dữ liệu cá nhân được xem là nền tảng quan trọng để phát triển bền vững.",
    ]
    base_text = " ".join(base_sents)
    sample_extract = " ".join(base_sents[:2])
    sample_abstract = "Công nghệ thông tin Việt Nam tăng trưởng ổn định nhờ chuyển đổi số và đầu tư hạ tầng dữ liệu."

    svc = FileService(cfg)
    for i in range(1, 51):
        stem = f"S84{i:03d}"
        p = tmp_path / "input" / f"{stem}.docx"
        txt_i = f"Bản tin số {i}. {base_text}"
        make_docx(p, ["", txt_i, "AI ext", "AI abs"])
        ws, st, units = svc.inspect_file(p)
        st["status"] = "da_co_nhap"
        st["label"] = {"value": "báo chí - công luận", "confidence": "cao", "model_used": "mock"}
        st["extract"] = {"text": sample_extract, "words": len(sample_extract.split()), "selections": {"1": [2, 3]}, "model_used": "mock"}
        st["abstract"] = {"text": sample_abstract, "words": len(sample_abstract.split()), "model_used": "mock"}
        ws.save_state(st)

    # Nạp 180 bài đã duyệt + 2 bài hủy vào learned_memory.json
    mem_data = mem_mod._default_memory()
    for i in range(180):
        snip = (
            f"Tin tức thị trường số {i} ghi nhận xu hướng tiêu dùng xanh, tối ưu chuỗi cung ứng "
            f"và cải tiến quy trình sản xuất công nghiệp sạch tại nhiều khu công nghiệp trọng điểm."
        )
        mem_data["approved_history"].append({
            "stem": f"HIST{i:03d}",
            "n_docs": 1,
            "human_approved": "báo chí - công luận",
            "snippet": snip,
            "features": {"total_words": 40, "n_docs": 1, "n_units": 2},
        })
    mem_data["suspicious_history"] = [
        {
            "stem": "BAD01",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Quảng cáo / Spam",
            "triggered_rules": [],
            "features": {"total_words": 45, "n_docs": 1, "n_units": 3},
            "snippet": "Xả kho siêu khuyến mãi giảm giá sốc combo mỹ phẩm trắng da inbox số điện thoại freeship hoàn tiền gấp đôi.",
        },
        {
            "stem": "BAD02",
            "decision": "invalid",
            "source": "manual",
            "user_reason": "Rác",
            "triggered_rules": [],
            "features": {"total_words": 45, "n_docs": 1, "n_units": 3},
            "snippet": "Nhận voucher giảm giá cực sốc mua một tặng một toàn bộ sản phẩm đặt hàng ngay hôm nay miễn phí giao hàng.",
        },
    ]
    mem_data["total_approved_learned"] = 180
    with mem_mod._MEMORY_LOCK:
        mem_mod._save_memory_unlocked(cfg.work_dir, mem_data)

    app = create_app(cfg, mock=True)
    tc = app.test_client()

    # Làm ấm cache lần đầu
    r0 = tc.get("/api/files")
    assert r0.status_code == 200
    assert len(r0.get_json()["files"]) == 50

    # Đếm số lần gọi _tokenize_vi trong lúc chạy warm /api/files và /api/file/<stem>
    orig_tok = mem_mod._tokenize_vi
    tok_calls = []
    monkeypatch.setattr(mem_mod, "_tokenize_vi", lambda txt: (tok_calls.append(txt), orig_tok(txt))[1])

    t0 = _time.perf_counter()
    r_list = tc.get("/api/files")
    dt_list = _time.perf_counter() - t0
    assert r_list.status_code == 200
    assert len(tok_calls) == 0, f"Warm GET /api/files không được chạy lại _tokenize_vi, nhưng chạy {len(tok_calls)} lần"
    assert dt_list < 0.6, f"Warm GET /api/files quá chậm ({dt_list:.3f}s)"

    # Chuyển giữa 5 file liên tiếp phải rất nhanh và không chạy lại _tokenize_vi
    for idx in range(1, 6):
        t0 = _time.perf_counter()
        r_det = tc.get(f"/api/file/S84{idx:03d}")
        dt_det = _time.perf_counter() - t0
        assert r_det.status_code == 200
        assert dt_det < 0.25, f"GET /api/file/S84{idx:03d} quá chậm ({dt_det:.3f}s)"
    assert len(tok_calls) == 0

    # Duyệt 1 file -> cập nhật learned_memory.json -> tải lại /api/files + mở file tiếp theo
    # Chỉ được phép tokenize tối đa số ít snippet mới (<= 3), tuyệt đối không tokenize lại 180 bài cũ!
    t_app = _time.perf_counter()
    r_app = tc.post(
        "/api/file/S84001/approve",
        json={
            "style": "báo chí - công luận",
            "extract": sample_extract,
            "abstract": sample_abstract,
            "confirm_warnings": True,
            "allow_overwrite_content": True,
        },
    )
    assert r_app.status_code == 200 and r_app.get_json()["ok"] is True
    r_list_after = tc.get("/api/files")
    assert r_list_after.status_code == 200
    r_next = tc.get("/api/file/S84002")
    assert r_next.status_code == 200
    dt_approve_flow = _time.perf_counter() - t_app

    assert len(tok_calls) <= 3, (
        f"Sau khi duyệt bài, chỉ nên tokenize snippet mới vừa ghi; nhưng đã gọi _tokenize_vi {len(tok_calls)} lần"
    )
    assert dt_approve_flow < 1.5, f"Toàn luồng Duyệt + tải danh sách + chuyển file tiếp quá chậm ({dt_approve_flow:.3f}s)"


def test_bug_084_frontend_approve_parallel_switch_and_no_redundant_current_reload():
    """BUG-084 (3):
    Khi bấm Duyệt & Ghi .docx trên frontend:
    - Chống bấm đúp khi đang gửi request (`_approvingInFlight`).
    - Gọi `loadFileList(true, { skipCurrentSync: true })` và `selectFile(nextStem)` SONG SONG
      (không tải lại `/api/file/<approvedStem>` rồi mới chuyển sang file tiếp theo).
    - Giữ đúng highlight `.active` trên `nextStem` kể cả khi `/api/files` trả về sau `/api/file/<nextStem>`.
    """
    import shutil
    import subprocess
    import textwrap

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = textwrap.dedent(f"""
    import assert from "node:assert/strict";

    function makeClassList(el) {{
      const set = new Set();
      return {{
        add: (...cs) => cs.forEach((c) => set.add(c)),
        remove: (...cs) => cs.forEach((c) => set.delete(c)),
        toggle: (c, force) => {{
          if (force === undefined) {{
            if (set.has(c)) {{ set.delete(c); return false; }}
            set.add(c); return true;
          }}
          if (force) set.add(c); else set.delete(c);
          return Boolean(force);
        }},
        contains: (c) => set.has(c),
        _syncFromStr: (s) => {{
          set.clear();
          String(s || "").split(/\\s+/).filter(Boolean).forEach((c) => set.add(c));
        }},
      }};
    }}

    function makeEl(id = "") {{
      let _innerHTML = "";
      let _className = "";
      const el = {{
        id,
        dataset: {{}},
        style: {{}},
        children: [],
        value: "",
        textContent: "",
        disabled: false,
        scrollTop: 0,
        scrollLeft: 0,
        classList: null,
        get className() {{ return _className; }},
        set className(v) {{ _className = String(v || ""); el.classList._syncFromStr(_className); }},
        get innerHTML() {{ return _innerHTML; }},
        set innerHTML(v) {{
          _innerHTML = String(v || "");
          if (_innerHTML === "") el.children = [];
        }},
        appendChild(child) {{
          if (child && child.__isFrag) {{
            for (const c of child.children) el.children.push(c);
          }} else {{
            el.children.push(child);
          }}
          return child;
        }},
        addEventListener() {{}},
        setAttribute() {{}},
        removeAttribute() {{}},
        scrollIntoView() {{}},
        querySelector(sel) {{
          if (sel === ".btn-del-item") return makeEl();
          if (sel === "input") return makeEl();
          return null;
        }},
        querySelectorAll(sel) {{
          if (sel === ".file-item[data-stem]") {{
            return el.children.filter((c) => c.dataset && c.dataset.stem);
          }}
          return [];
        }},
      }};
      el.classList = makeClassList(el);
      return el;
    }}

    const els = new Map();
    for (const id of [
      "file-list", "done-list", "filter-status", "cnt-total", "cnt-draft", "cnt-unprocessed",
      "cnt-suspicious", "cnt-suspicious-wrap", "cnt-approved", "badge-pending", "done-count",
      "cnt-unprocessed-wrap", "btn-clear-pending", "btn-clear-approved", "empty-state", "editor-pane",
      "cur-filename", "cur-meta", "cur-status", "flags-box", "suspicious-review-banner", "btn-manual-discard",
      "label-stale-prompt", "abstract-stale-prompt", "card-extract", "card-abstract", "stale-badge-extract",
      "stale-badge-abstract", "stale-badge-judge", "query-box", "budget-hint", "ai-extract-ref",
      "ai-abstract-ref", "model-badge-label", "model-badge-extract", "model-badge-abstract", "model-badge-judge",
      "sel-style", "label-conf", "label-reason", "label-per-doc", "txt-extract", "txt-abstract",
      "version-note", "ai-note", "btn-clear-ai-note", "sel-rerun-model", "btn-reset-rerun-model",
      "docs-container", "m-total", "m-ext", "ext-word-inline", "m-compress",
      "m-abs", "abs-word-inline", "m-abs-target", "abs-target-inline", "m-ratio-label", "m-ratio",
      "m-edit-cov", "m-rouge2", "m-bart", "m-geval", "verbatim-bar", "issues-list", "btn-approve",
      "judge-card", "judge-content", "versions-list", "cur-version-badge", "version-dirty-badge",
      "versions-count", "versions-count-btn", "btn-save", "btn-rollback-prev", "btn-stop-file-ai",
      "batch-progress", "btn-stop-batch", "btn-run-pending", "btn-memory-modal", "mode-badge", "toast",
      "rpd-models-list", "sel-concurrency"
    ]) {{
      els.set(id, makeEl(id));
    }}

    globalThis.document = {{
      getElementById: (id) => els.get(id) || null,
      createElement: () => makeEl(),
      createDocumentFragment: () => ({{ __isFrag: true, children: [], appendChild(c) {{ this.children.push(c); return c; }} }}),
      querySelector: (sel) => {{
        if (sel === "#file-list .file-item.active") {{
          return els.get("file-list").children.find((c) => c.classList.contains("active")) || null;
        }}
        return null;
      }},
      querySelectorAll: () => [],
      activeElement: null,
    }};
    globalThis.window = {{ confirm: () => true }};

    const requests = [];
    let releaseFilesList = null;
    const filesListPending = new Promise((resolve) => {{ releaseFilesList = resolve; }});
    let nextFileRequestedBeforeFilesListFinished = false;
    let filesListResolved = false;

    globalThis.fetch = async (url) => {{
      const u = String(url);
      requests.push(u);
      if (u === "/api/file/S84002/approve") {{
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            ok: true,
            fill: {{ output: "output/S84002.docx" }},
            state: {{
              stem: "S84002", file: "S84002.docx", status: "da_xuat", status_vi: "đã xuất",
              updated_at: "2026-11-26T04:00:01", current_version: 2,
              label: {{ value: "báo chí - công luận" }}, extract: {{ text: "e", words: 1, selections: {{}} }},
              abstract: {{ text: "a", words: 1 }}, checks: {{ n_errors: 0, n_warnings: 0, metrics: {{}}, issues: [] }},
              flags: [], stale_steps: [],
            }},
            versions: [],
          }}),
        }};
      }}
      if (u === "/api/files") {{
        await filesListPending;
        filesListResolved = true;
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            files: [
              {{ file: "S84002.docx", status: "da_xuat", status_vi: "đã xuất", label: "báo chí - công luận", updated_at: "2026-11-26T04:00:01", n_errors: 0, n_warnings: 0 }},
              {{ file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", updated_at: "2026-11-26T03:00:00", n_errors: 0, n_warnings: 0 }},
            ],
            llm_provider: "openai_compat",
            provider_info: {{ base_url: "http://127.0.0.1:4981/openai/v1", primary_model: "gemini-pro" }},
            rpd_status: [],
            running_stems: [],
          }}),
        }};
      }}
      if (u === "/api/file/S84001") {{
        if (!filesListResolved) nextFileRequestedBeforeFilesListFinished = true;
        // Nhả /api/files sau khi /api/file/S84001 đã được yêu cầu song song
        releaseFilesList();
        return {{
          ok: true,
          status: 200,
          json: async () => ({{
            state: {{
              stem: "S84001", file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp",
              updated_at: "2026-11-26T03:00:00", current_version: 1,
              label: {{ value: "báo chí - công luận" }}, extract: {{ text: "e1", words: 1, selections: {{}} }},
              abstract: {{ text: "a1", words: 1 }}, checks: {{ n_errors: 0, n_warnings: 0, metrics: {{}}, issues: [] }},
              flags: [], stale_steps: [],
            }},
            units: {{
              query: "q",
              budget: {{ total_words: 100, extract_min: 10, extract_max: 50, extract_target_low: 20, extract_target_high: 40, extract_target_mid: 30 }},
              docs: [{{ n: 1, words: 100, units: [{{ id: 1, words: 10, text: "Câu 1." }}] }}],
              ai_extract: "", ai_abstract: "",
            }},
            versions: [],
          }}),
        }};
      }}
      throw new Error("Unexpected URL: " + u);
    }};

    const {{ store }} = await import("{modules_dir}/state.js");
    const {{ renderFileList }} = await import("{modules_dir}/sidebar.js");
    const {{ approveAndExport }} = await import("{modules_dir}/editor.js");

    store.SORT_ORDER = "desc";
    store.FILES = [
      {{ file: "S84002.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", n_errors: 0, n_warnings: 0 }},
      {{ file: "S84001.docx", status: "da_co_nhap", status_vi: "đã có nháp", label: "báo chí - công luận", n_errors: 0, n_warnings: 0 }},
    ];
    store.CURRENT_STEM = "S84002";
    store.CURRENT_STATE = {{ stem: "S84002", status: "da_co_nhap", checks: {{ n_errors: 0 }} }};
    els.get("sel-style").value = "báo chí - công luận";
    els.get("txt-extract").value = "e";
    els.get("txt-abstract").value = "a";
    renderFileList();

    // Gọi đồng thời 2 lần để kiểm tra chống bấm đúp
    await Promise.all([approveAndExport(false), approveAndExport(false)]);

    assert.equal(requests.filter((u) => u.endsWith("/approve")).length, 1, "Chống bấm đúp chỉ được gửi 1 request /approve");
    assert.equal(requests.includes("/api/file/S84002"), false, "Không được gọi lại GET /api/file/S84002 sau khi duyệt");
    assert.equal(nextFileRequestedBeforeFilesListFinished, true, "Phải gọi GET /api/file/S84001 song song với GET /api/files");
    assert.equal(store.CURRENT_STEM, "S84001");
    const activeLi = els.get("file-list").children.find((c) => c.dataset.stem === "S84001");
    assert.ok(activeLi && activeLi.classList.contains("active"), "File kế tiếp S84001 phải được đánh dấu .active");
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


# =====================================================================
# BUG-086: Chọn 1 luồng trên Web UI khi max_workers >= 2 vẫn hiện "1/2 luồng"
# =====================================================================

def test_bug_086_single_rerun_concurrency_reflected_in_status_files_and_auto_reset(tmp_path, monkeypatch):
    """BUG-086 (Backend):
    1) Khi max_workers=2 nhưng chạy lại đơn lẻ với concurrency=1, /api/file/<stem>/rerun,
       /api/batch/status, /api/files và /api/file/<stem>/logs PHẢI trả allowed_workers == 1
       (kể cả suốt thời gian bài kế tiếp đang chờ và lên chạy), và chỉ reset về 2 khi rảnh hẳn.
    2) Nếu đang chạy bài 1 với concurrency=1 rồi người dùng đổi về concurrency='auto' để chạy bài 2
       (không có batch), bài 2 được mở lên 2/2 luồng ngay; nhưng nếu đang có batch concurrency=1
       thì batch cap vẫn thắng tuyệt đối (allowed_workers == 1).
    """
    import threading
    import time as _time
    from pathlib import Path
    import tomtat.pipeline as pl_mod
    import tomtat.services.batch_service as bs
    from tomtat.config import load_config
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
    cfg["llm"] = {"provider": "openai_compat"}
    cfg["openai_compat"]["max_workers"] = 2
    cfg["workers"] = 2
    cfg["max_workers"] = 2
    monkeypatch.setattr(cfg, "reload", lambda: None)

    sample_bytes = (cfg.root / "samples" / "M54629.docx").read_bytes()
    (tmp_path / "input").mkdir(parents=True, exist_ok=True)
    for s in ("S1", "S2", "B1", "B2"):
        (tmp_path / "input" / f"{s}.docx").write_bytes(sample_bytes)
        ws = FileWorkspace(tmp_path / "work", tmp_path / "input" / f"{s}.docx")
        ws.save_state({
            "file": f"{s}.docx",
            "stem": s,
            "status": "da_co_nhap",
            "label": {"value": "báo chí - công luận", "confidence": "cao"},
            "extract": {"text": "Câu trích mẫu hợp lệ.", "words": 5, "selections": {"1": [1]}},
            "abstract": {"text": "Tóm tắt mẫu.", "words": 3},
        })

    entered: dict[str, threading.Event] = {}
    gates: dict[str, threading.Event] = {}
    for s in ("S1", "S2", "B1", "B2"):
        entered[s] = threading.Event()
        gates[s] = threading.Event()

    def fake_proc(docx_path, cfg_, client, **kw):
        stem = Path(docx_path).stem
        if stem in entered:
            entered[stem].set()
        if stem in gates:
            gates[stem].wait(timeout=5.0)
        ws = FileWorkspace(cfg_.work_dir, docx_path)
        st = ws.load_state()
        st["status"] = "da_co_nhap"
        ws.save_state(st)
        return {"skipped": False, "state": st}

    monkeypatch.setattr(bs, "process_file", fake_proc)
    monkeypatch.setattr(pl_mod, "process_file", fake_proc)
    monkeypatch.setattr("tomtat.web.routes.process.make_client", lambda _c, force_mock=False: object())

    app = create_app(cfg, mock=True)
    mgr = app.config["TOMTAT_BATCH_MGR"]
    mgr._client_factory = lambda _c, force_mock=False: object()
    tc = app.test_client()

    # 1. Chạy đơn lẻ S1 với concurrency=1 -> mọi endpoint đều báo allowed_workers == 1
    r1 = tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True})
    assert r1.status_code == 202
    d1 = r1.get_json()
    assert d1["queued"] is False
    assert d1["allowed_workers"] == 1
    assert d1["batch_status"]["allowed_workers"] == 1
    assert entered["S1"].wait(timeout=3.0)

    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1
    assert tc.get("/api/files").get_json()["allowed_workers"] == 1
    assert tc.get("/api/file/S1/logs").get_json()["allowed_workers"] == 1

    # 2. Bấm thêm S2 với concurrency=1 -> S2 vào hàng chờ, mẫu số vẫn là 1
    r2 = tc.post("/api/file/S2/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True})
    assert r2.status_code == 202
    d2 = r2.get_json()
    assert d2["queued"] is True and d2["queue_position"] == 1
    assert d2["allowed_workers"] == 1
    assert d2["batch_status"]["allowed_workers"] == 1

    # Thả S1 -> S2 lên chạy -> status() vẫn giữ allowed_workers == 1
    gates["S1"].set()
    assert entered["S2"].wait(timeout=3.0)
    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1

    # Thả S2 -> hết rerun -> status() khôi phục allowed_workers == 2
    gates["S2"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)
    assert st["allowed_workers"] == 2

    # 3. S1 chạy với concurrency=1, người dùng chủ động đổi dropdown về "auto" và bấm S2 -> mở lên 2/2
    for s in ("S1", "S2"):
        entered[s].clear()
        gates[s].clear()
    assert tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": 1, "mock": True}).get_json()["allowed_workers"] == 1
    assert entered["S1"].wait(timeout=3.0)
    r2_auto = tc.post("/api/file/S2/rerun", json={"step": "from_abstract", "async": True, "concurrency": "auto", "mock": True}).get_json()
    assert r2_auto["queued"] is False
    assert r2_auto["allowed_workers"] == 2
    assert r2_auto["batch_status"]["allowed_workers"] == 2
    assert entered["S2"].wait(timeout=3.0)
    gates["S1"].set()
    gates["S2"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)

    # 4. Batch đang chạy với concurrency=1 -> rerun gửi concurrency="auto" vẫn phải bị khóa 1/1
    for s in ("B1", "B2", "S1"):
        entered[s].clear()
        gates[s].clear()
    gates["B2"].set()
    gates["S1"].set()
    rb = tc.post("/api/batch/start", json={"stems": ["B1", "B2"], "concurrency": 1, "mock": True}).get_json()
    assert rb["ok"] is True
    assert entered["B1"].wait(timeout=3.0)
    rs1 = tc.post("/api/file/S1/rerun", json={"step": "from_abstract", "async": True, "concurrency": "auto", "mock": True}).get_json()
    assert rs1["queued"] is True
    assert rs1["allowed_workers"] == 1
    assert tc.get("/api/batch/status").get_json()["allowed_workers"] == 1
    gates["B1"].set()
    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        st = tc.get("/api/batch/status").get_json()
        if not st["active"] and not st["all_running"] and not st["queued_rerun_stems"]:
            break
        _time.sleep(0.02)


def test_bug_086_frontend_concurrency_dropdown_and_pool_scaling_preserve_allowed_workers():
    """BUG-086 (Frontend):
    1) syncPoolScalingUI(..., { preserveAllowedWorkers: true }) không được ghi đè store.ALLOWED_WORKERS
       của lượt đang chạy (vd 1 luồng) bằng recommended_workers (2).
    2) getEffectiveAllowedWorkers() và syncRunningProgressBar() hiển thị đúng 1/1 luồng khi người dùng
       chọn '1' ở #sel-concurrency dù max_workers=2; đổi dropdown cập nhật ngay; nhưng khi BATCH_ACTIVE=true
       thì bám cứng số luồng thực của batch đang chạy.
    3) app.js gắn sự kiện change cho #sel-concurrency và editor.js dùng getEffectiveAllowedWorkers().
    """
    import shutil
    import subprocess

    sidebar_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "sidebar.js").read_text(encoding="utf-8")
    batch_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "batch.js").read_text(encoding="utf-8")
    editor_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "editor.js").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert "export function getEffectiveAllowedWorkers" in sidebar_js
    assert "preserveAllowedWorkers" in sidebar_js
    assert "preserveAllowedWorkers" in batch_js
    assert "getEffectiveAllowedWorkers" in editor_js
    assert 'sel-concurrency' in app_js and "syncRunningProgressBar" in app_js

    node_exe = shutil.which("node")
    if not node_exe:
        return

    modules_dir = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules").as_uri()
    script = f"""
import assert from "node:assert/strict";

const elements = new Map();
function makeEl(id, extra = {{}}) {{
  const cls = new Set();
  const el = {{
    id,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    options: [],
    classList: {{
      add: (...cs) => cs.forEach((c) => cls.add(c)),
      remove: (...cs) => cs.forEach((c) => cls.delete(c)),
      toggle: (c, f) => (f ? cls.add(c) : cls.delete(c)),
      contains: (c) => cls.has(c),
    }},
    querySelector: () => null,
    appendChild: (o) => el.options.push(o),
    ...extra,
  }};
  elements.set(id, el);
  return el;
}}

const box = makeEl("batch-progress");
makeEl("btn-stop-batch");
makeEl("btn-run-pending");
const sel = makeEl("sel-concurrency", {{ value: "1" }});

globalThis.document = {{
  getElementById: (id) => elements.get(id) || null,
  createElement: (tag) => ({{ tagName: tag.toUpperCase(), value: "", textContent: "" }}),
}};

const {{ store }} = await import("{modules_dir}/state.js");
const {{ getEffectiveAllowedWorkers, syncPoolScalingUI, syncRunningProgressBar }} = await import("{modules_dir}/sidebar.js");

// 1. syncPoolScalingUI với preserveAllowedWorkers=true giữ nguyên store.ALLOWED_WORKERS=1
store.ALLOWED_WORKERS = 1;
syncPoolScalingUI({{ provider: "openai_compat", recommended_workers: 2, max_workers: 2, concurrency_options: [1, 2] }}, {{ preserveAllowedWorkers: true }});
assert.equal(store.ALLOWED_WORKERS, 1);
assert.equal(store.MAX_WORKERS, 2);

// 2. Chạy đơn lẻ (BATCH_ACTIVE=false), dropdown='1', kể cả store.ALLOWED_WORKERS=2 -> vẫn hiển thị 1/1 luồng
store.BATCH_ACTIVE = false;
store.ALLOWED_WORKERS = 2;
store.RUNNING_STEMS = new Set(["S99964"]);
store.RUNNING_STEPS = {{ S99964: "abstract" }};
sel.value = "1";
assert.equal(getEffectiveAllowedWorkers(), 1);
syncRunningProgressBar();
assert.ok(box.textContent.includes("(1/1 luồng)"), `Expected 1/1 luồng, got: ${{box.textContent}}`);

// 3. Đổi dropdown sang "auto" -> bám store.ALLOWED_WORKERS (2) -> hiển thị 1/2 luồng
sel.value = "auto";
assert.equal(getEffectiveAllowedWorkers(), 2);
syncRunningProgressBar();
assert.ok(box.textContent.includes("(1/2 luồng)"), `Expected 1/2 luồng, got: ${{box.textContent}}`);

// 4. Đang chạy batch (BATCH_ACTIVE=true) với 1 luồng -> dropdown='2' không làm lệch số luồng thực của batch
store.BATCH_ACTIVE = true;
store.ALLOWED_WORKERS = 1;
sel.value = "2";
assert.equal(getEffectiveAllowedWorkers(), 1);
"""
    proc = subprocess.run([node_exe, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node BUG-086 check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


# =====================================================================
# BUG-087: Quy tắc bắt buộc xử lý văn bản phản động, xuyên tạc, chống phá chế độ
# =====================================================================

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
        "skill_ref/tom-tat-bien-soan/references/phong-cach.md",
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

    # 2. Style guides khác dễ gặp nội dung chống phá (báo chí, sinh hoạt) và judge/distill_rules/skill_ref SKILL.md
    for rel in (
        "prompts/styles/bao-chi.md",
        "prompts/styles/sinh-hoat.md",
        "prompts/judge.md",
        "skill_ref/tom-tat-bien-soan/SKILL.md",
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


# ---------------------------------------------------------------------------
# BUG-095: Bản trích chọn chọn các đơn vị nhảy cóc trong cùng 1 đoạn không dấu
#          câu hoặc sau dấu chấm không viết hoa (như S98259 sau khi tách bằng ✂)
#          bị báo lỗi giả `not_verbatim` & rỗng `matched_units` khi ghép 1 dòng
# ---------------------------------------------------------------------------


def _build_bug_095_single_para_data(cfg: dict) -> dict:
    """Tạo dữ liệu 1 đoạn (`para=1`) gồm 10 đơn vị không dấu câu / sau chấm chữ thường như S98259."""
    from tomtat.units import compute_budget, split_unit_in_data

    pieces = [
        "dưới thời trước Việt Nam có rất nhiều chương trình truyền hình đặc sắc luôn thu hút khán giả",
        "các sản phẩm công nghệ thông tin mới được tạo ra cùng nhiều trò chơi giải trí quen thuộc",
        "những Nhà Văn hóa của 63tinh thành là nền móng dưới thời kỳ hiện đại hóa đất nước",
        "khu vực miền Bắc có nhiều công trình hạ tầng giao thông mới được triển khai đồng bộ",
        "tóm lại là đất nước Việt Nam có được cuộc sống bình thường như hôm nay nhờ nhiều yếu tố lịch sử .",
        "nói tóm lại là giai đoạn sau dựa trên những nền tảng kinh tế xã hội đã có để chọn lọc phát triển",
        "sau mười năm chấn chỉnh bộ máy nhà nước đã lập lại kỷ cương pháp luật vững chắc hơn.",
        "phần bình luận cá nhân dài dòng kể lại nhiều chi tiết phụ bên lề không thật sự cần thiết",
        "trong suy nghĩ của tác giả mỗi giai đoạn phát triển đều có ưu điểm và hạn chế cần đánh giá khách quan.",
        "nói tóm lại là đất nước Việt Nam có nhiều nhân tài với thế mạnh quản lý riêng biệt .",
    ]
    full_text = " ".join(pieces)
    total_w = len(full_text.split())
    data = {
        "file": "S98259_sim.docx",
        "kind": "S",
        "query": "",
        "docs": [
            {
                "n": 1,
                "row": 1,
                "words": total_w,
                "units": [{"id": 1, "para": 1, "text": full_text, "words": total_w}],
            }
        ],
        "ai_extract": "",
        "ai_abstract": "",
        "budget": compute_budget(total_w, cfg),
    }
    # Mô phỏng đúng thao tác người dùng tách thủ công bằng ✂ (mọi đơn vị giữ nguyên para=1)
    cur_uid = 1
    for part in pieces[:-1]:
        data, (_, next_uid) = split_unit_in_data(data, 1, cur_uid, len(part), cfg)
        cur_uid = next_uid
    return data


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


# ---------------------------------------------------------------------------
# BUG-096: Nguyên tắc trích chọn linh hoạt phần ý chính trong câu (không nhất
#          thiết chọn cả câu nếu có phần phụ; chọn trọn câu khi hợp lý)
# ---------------------------------------------------------------------------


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

    step_label_and_extract(ws, data, _PartialExtractClient(), renderer, cfg, st)
    assert st["extract"]["text"] == ext_txt
    assert st["extract"]["excerpts"]["1"]["1"] == ["Chính phủ công bố kế hoạch tăng trưởng kinh tế 8% năm 2025"]
    chk_le = run_checks(data, "báo chí - công luận", st["extract"]["text"], "", cfg)
    assert not any(i.code in ("not_verbatim", "out_of_order", "mid_cut") for i in chk_le.issues)
    assert [u["id"] for u in chk_le.matched_units] == [1, 3, 4]

    st2 = ws.default_state()
    step_extract(ws, data, _PartialExtractClient(), renderer, cfg, st2)
    assert st2["extract"]["text"] == ext_txt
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
    editor_js = (PROJECT_ROOT / "src" / "tomtat" / "web" / "static" / "modules" / "editor.js").read_text(encoding="utf-8")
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


# ---------------------------------------------------------------------------
# BUG-105: Đồng bộ thư mục work/gemini-web-proxy khi cập nhật từ GitHub
#          (để trống GEMINI_COOKIES trong proxy*.env, bảo toàn tuyệt đối cookie cũ)
# ---------------------------------------------------------------------------

def test_bug_105_updater_syncs_gemini_web_proxy_with_empty_cookies_and_preserves_user_cookies(
    tmp_path: Path,
    monkeypatch,
):
    """BUG-105:
    1. Cập nhật ZIP qua `run_update_detailed()` tạo đầy đủ `work/gemini-web-proxy/` từ
       `tools/gemini-web-proxy/`, buộc `GEMINI_COOKIES=` để trống trong mọi `proxy*.env`
       (kể cả khi file nguồn lỡ chứa cookie), vẫn bảo vệ nguyên vẹn `PROTECTED_ENTRIES`
       và mọi file khác trong `work/`.
    2. Cập nhật lần sau (cả ZIP lẫn Git) cập nhật mã nguồn/script/extension và dọn file mã cũ,
       nhưng tuyệt đối KHÔNG ghi đè `work/gemini-web-proxy/proxy*.env` đã có cookie người dùng
       và KHÔNG đụng thư mục `cookies*`.
    3. Chuyển tiếp từ bản updater cũ (chỉ giải nén `tools/gemini-web-proxy/`, bỏ qua `work/`):
       khi `create_app(cfg)` khởi động, `sync_gemini_web_proxy` tự động tạo `work/gemini-web-proxy/`
       ngay lập tức; đồng thời không ghi đè `work/gemini-web-proxy/src/` nếu máy local đang có
       repo `src/.git`."""
    import io
    import shutil
    import subprocess
    import zipfile
    from tomtat.config import load_config
    from tomtat.updater import (
        PROTECTED_ENTRIES,
        run_update_detailed,
        sanitize_proxy_env_text,
        sync_gemini_web_proxy,
    )
    from tomtat.web import create_app

    # 1. Kiểm tra sanitize_proxy_env_text làm sạch mọi khóa cookie, giữ nguyên cấu hình khác & CRLF
    dirty_env = (
        "GEMINI_COOKIES=SID=secret; __Secure-1PSID=tok1; __Secure-1PSIDTS=tok2\r\n"
        "GEMINI_SECURE_1PSID=tok1\r\n"
        "GEMINI_SECURE_1PSIDTS=tok2\r\n"
        "GEMINI_REFRESH_INTERVAL=1440\r\n"
        "RATE_LIMIT_MAX_REQUESTS=60\r\n"
    )
    cleaned_env = sanitize_proxy_env_text(dirty_env)
    assert "secret" not in cleaned_env and "tok1" not in cleaned_env and "tok2" not in cleaned_env
    assert "GEMINI_COOKIES=\r\n" in cleaned_env
    assert "GEMINI_SECURE_1PSID=\r\n" in cleaned_env
    assert "GEMINI_REFRESH_INTERVAL=1440\r\n" in cleaned_env
    assert "RATE_LIMIT_MAX_REQUESTS=60\r\n" in cleaned_env

    # 2. ZIP update lần 1 trên máy người dùng mới (chưa có work/gemini-web-proxy/)
    zip_ws = tmp_path / "zip_user"
    zip_ws.mkdir()
    (zip_ws / ".github_repo_url").write_text("https://github.com/Bowfm/TomTatBienSoan.git", encoding="utf-8")
    (zip_ws / "work").mkdir()
    (zip_ws / "work" / "user_state.json").write_text('{"keep": true}', encoding="utf-8")

    def _make_zip(comment: bytes, files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.comment = comment
            for rel, content in files.items():
                zf.writestr(f"TomTatBienSoan-main/{rel}", content)
        return buf.getvalue()

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    z1 = _make_zip(
        b"1111111111111111111111111111111111111111",
        {
            "README.md": "v1\n",
            "work/user_state.json": '{"OVERWRITTEN": true}',
            "tools/gemini-web-proxy/start_proxy.bat": "@echo off\r\necho v1\r\n",
            "tools/gemini-web-proxy/khoi_dong_all.bat": "@echo off\r\necho all v1\r\n",
            "tools/gemini-web-proxy/proxy.env": "GEMINI_COOKIES=LEAKED_SHOULD_STRIP\nGEMINI_REFRESH_INTERVAL=1440\n",
            "tools/gemini-web-proxy/proxy2.env": "GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=1440\n",
            "tools/gemini-web-proxy/cookie-sync-extension/manifest.json": '{"version":"1.0.1"}\n',
            "tools/gemini-web-proxy/src/main.go": "package main // v1\n",
            "tools/gemini-web-proxy/src/old.go": "package main // old\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z1))
    d1 = run_update_detailed(zip_ws)
    assert d1["ok"] is True
    assert PROTECTED_ENTRIES == {"input", "output", "work", ".venv", ".env", "api_keys.txt"}
    assert (zip_ws / "work" / "user_state.json").read_text(encoding="utf-8") == '{"keep": true}'

    pdir = zip_ws / "work" / "gemini-web-proxy"
    assert pdir.is_dir()
    assert (pdir / "start_proxy.bat").read_text(encoding="utf-8") == "@echo off\necho v1\n" or "echo v1" in (pdir / "start_proxy.bat").read_text(encoding="utf-8")
    assert (pdir / "src" / "main.go").read_text(encoding="utf-8") == "package main // v1\n"
    assert (pdir / "src" / "old.go").exists()
    p1_txt = (pdir / "proxy.env").read_text(encoding="utf-8")
    assert "LEAKED_SHOULD_STRIP" not in p1_txt
    assert "GEMINI_COOKIES=\n" in p1_txt and "GEMINI_REFRESH_INTERVAL=1440" in p1_txt
    assert "GEMINI_COOKIES=\n" in (pdir / "proxy2.env").read_text(encoding="utf-8")

    # 3. Người dùng điền cookie thật vào proxy.env + có thư mục cookies/ -> cập nhật lần 2 PHẢI giữ nguyên 100%
    user_cookie_env = "GEMINI_COOKIES=SID=my_real_sid; __Secure-1PSID=my_psid\nGEMINI_REFRESH_INTERVAL=1440\n"
    (pdir / "proxy.env").write_text(user_cookie_env, encoding="utf-8")
    (pdir / "cookies").mkdir()
    (pdir / "cookies" / "pushed-session.json").write_text('{"live": true}', encoding="utf-8")

    z2 = _make_zip(
        b"2222222222222222222222222222222222222222",
        {
            "README.md": "v2\n",
            "tools/gemini-web-proxy/start_proxy.bat": "@echo off\r\necho v2\r\n",
            "tools/gemini-web-proxy/khoi_dong_all.bat": "@echo off\r\necho all v2\r\n",
            "tools/gemini-web-proxy/proxy.env": "GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=9999\n",
            "tools/gemini-web-proxy/proxy2.env": "GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=9999\n",
            "tools/gemini-web-proxy/proxy3.env": "GEMINI_COOKIES=\nGEMINI_REFRESH_INTERVAL=1440\n",
            "tools/gemini-web-proxy/cookie-sync-extension/manifest.json": '{"version":"1.0.2"}\n',
            "tools/gemini-web-proxy/src/main.go": "package main // v2\n",
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30, context=None: FakeResp(z2))
    d2 = run_update_detailed(zip_ws)
    assert d2["ok"] is True
    assert "echo v2" in (pdir / "start_proxy.bat").read_text(encoding="utf-8")
    assert (pdir / "src" / "main.go").read_text(encoding="utf-8") == "package main // v2\n"
    assert not (pdir / "src" / "old.go").exists()  # dọn file mã nguồn cũ
    assert (pdir / "proxy.env").read_text(encoding="utf-8") == user_cookie_env  # bảo toàn cookie người dùng
    assert (pdir / "cookies" / "pushed-session.json").read_text(encoding="utf-8") == '{"live": true}'
    assert (pdir / "proxy3.env").exists() and "GEMINI_COOKIES=\n" in (pdir / "proxy3.env").read_text(encoding="utf-8")

    # 4. Chuyển tiếp từ bản updater cũ: chỉ mới có tools/gemini-web-proxy/, chưa có work/gemini-web-proxy/
    #    -> create_app(cfg) tự động đồng bộ ngay khi server khởi động lại (exit 42)
    old_ws = tmp_path / "old_updater_transition"
    old_ws.mkdir()
    shutil.copy2(PROJECT_ROOT / "config.yaml", old_ws / "config.yaml")
    (old_ws / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    (old_ws / "tools" / "gemini-web-proxy" / "start_proxy.bat").write_text("@echo off\r\n", encoding="utf-8")
    (old_ws / "tools" / "gemini-web-proxy" / "proxy.env").write_text("GEMINI_COOKIES=\nAPP_ENV=production\n", encoding="utf-8")
    (old_ws / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")

    cfg_old = load_config(root=old_ws)
    create_app(cfg_old, mock=True)
    assert (old_ws / "work" / "gemini-web-proxy" / "proxy.env").read_text(encoding="utf-8") == "GEMINI_COOKIES=\nAPP_ENV=production\n"
    assert (old_ws / "work" / "gemini-web-proxy" / "src" / "Dockerfile").exists()

    # 5. Nếu máy phát triển có work/gemini-web-proxy/src/.git -> không ghi đè code trong src/
    (old_ws / "work" / "gemini-web-proxy" / "src" / ".git").mkdir()
    (old_ws / "work" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM local-dev-edit\n", encoding="utf-8")
    (old_ws / "tools" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM remote-overwrite\n", encoding="utf-8")
    sync_gemini_web_proxy(old_ws, force_update_code=True)
    assert (old_ws / "work" / "gemini-web-proxy" / "src" / "Dockerfile").read_text(encoding="utf-8") == "FROM local-dev-edit\n"

    # 6. Git pull update path: đồng bộ work/gemini-web-proxy và giữ nguyên proxy.env đã điền cookie
    bare = tmp_path / "bare_proxy.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed_proxy"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-B", "main"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Seed"], cwd=str(seed), check=True)
    subprocess.run(["git", "config", "user.email", "seed@example.com"], cwd=str(seed), check=True)
    (seed / "README.md").write_text("v1\n", encoding="utf-8")
    (seed / ".github_repo_url").write_text(f"{bare}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    git_user = tmp_path / "git_user"
    subprocess.run(["git", "clone", "-b", "main", str(bare), str(git_user)], check=True, capture_output=True)

    # Push bản mới có tools/gemini-web-proxy/ lên bare remote
    (seed / "tools" / "gemini-web-proxy" / "src").mkdir(parents=True)
    (seed / "tools" / "gemini-web-proxy" / "proxy.env").write_text("GEMINI_COOKIES=\nAPP_ENV=production\n", encoding="utf-8")
    (seed / "tools" / "gemini-web-proxy" / "src" / "app.go").write_text("package main // git-v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True)
    subprocess.run(["git", "commit", "-m", "add proxy"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

    remote_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(seed), capture_output=True, text=True, check=True
    ).stdout.strip()
    monkeypatch.setattr("tomtat.updater.get_remote_commit", lambda _r=None: remote_head)
    g1 = run_update_detailed(git_user)
    assert g1["ok"] is True and g1["method"] == "git"
    assert (git_user / "work" / "gemini-web-proxy" / "proxy.env").read_text(encoding="utf-8") == "GEMINI_COOKIES=\nAPP_ENV=production\n"
    assert (git_user / "work" / "gemini-web-proxy" / "src" / "app.go").read_text(encoding="utf-8") == "package main // git-v1\n"


def test_bug_105_push_helper_sanitizes_and_blocks_cookie_leaks_and_repo_template_contract(tmp_path: Path):
    """BUG-105:
    1. `push_helper.sync_proxy_template` đồng bộ `work/gemini-web-proxy` -> `tools/gemini-web-proxy`,
       xóa sạch cookie trong mọi `proxy*.env`, bỏ qua `cookies*`, `pushed-session.json` và `src/.git`.
    2. `push_helper.check_staged` PHẢI chặn mọi file `proxy*.env` đang stage có chứa giá trị
       cookie hoặc token Google, cũng như mọi file trong `tools/gemini-web-proxy/cookies*` / `src/.git`.
    3. Hợp đồng tĩnh trên kho thật: `tools/gemini-web-proxy/` đầy đủ mã nguồn/script/extension/4 file
       `proxy*.env` đều để trống `GEMINI_COOKIES=`, không có `cookies*`/`src/.git`; và kiểm tra thực thi
       subroutine kiểm tra cookie trong `start_proxy.bat` (trống -> skip, có cookie -> chạy)."""
    import importlib.util
    import subprocess

    helper_path = PROJECT_ROOT / ".agents" / "push_helper.py"
    spec = importlib.util.spec_from_file_location("push_helper_bug105", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    # 1. Mô phỏng sync_proxy_template & check_staged trên repo tạm
    repo = tmp_path / "repo"
    (repo / "work" / "gemini-web-proxy" / "src" / ".git").mkdir(parents=True)
    (repo / "work" / "gemini-web-proxy" / "cookies").mkdir(parents=True)
    (repo / "work" / "gemini-web-proxy" / "cookies2").mkdir(parents=True)
    (repo / "work" / "gemini-web-proxy" / "cookie-sync-extension").mkdir(parents=True)

    (repo / "work" / "gemini-web-proxy" / "proxy.env").write_text(
        "GEMINI_COOKIES=SID=abc; __Secure-1PSID=supersecret1; __Secure-1PSIDTS=supersecret2\n"
        "GEMINI_REFRESH_INTERVAL=1440\n",
        encoding="utf-8",
    )
    (repo / "work" / "gemini-web-proxy" / "proxy2.env").write_text(
        "GEMINI_COOKIES=SID=xyz; SAPISID=secret3\nGEMINI_REFRESH_INTERVAL=1440\n",
        encoding="utf-8",
    )
    (repo / "work" / "gemini-web-proxy" / "cookies" / "pushed-session.json").write_text('{"c":"secret"}', encoding="utf-8")
    (repo / "work" / "gemini-web-proxy" / "cookies2" / "cache.txt").write_text("secret", encoding="utf-8")
    (repo / "work" / "gemini-web-proxy" / "src" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / "work" / "gemini-web-proxy" / "src" / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    (repo / "work" / "gemini-web-proxy" / "cookie-sync-extension" / "manifest.json").write_text("{}\n", encoding="utf-8")

    sync_res = helper.sync_proxy_template(repo)
    assert sync_res["synced"] is True
    assert sync_res["sanitized_envs"] == ["proxy.env", "proxy2.env"]
    tpl = repo / "tools" / "gemini-web-proxy"
    assert (tpl / "src" / "Dockerfile").exists()
    assert not (tpl / "src" / ".git").exists()
    assert not (tpl / "cookies").exists()
    assert not (tpl / "cookies2").exists()
    for fname in ("proxy.env", "proxy2.env"):
        txt = (tpl / fname).read_text(encoding="utf-8")
        assert helper.find_proxy_env_cookie_leaks(txt) == []
        assert "GEMINI_COOKIES=\n" in txt
        assert "secret" not in txt

    # 2. Kiểm tra check_staged cho phép bản sạch và CHẶN bản lộ cookie / cookies* / src/.git
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "tools/gemini-web-proxy"], cwd=str(repo), check=True)
    ok_clean, bad_clean = helper.check_staged(repo)
    assert ok_clean is True and bad_clean == []

    # Cố tình chèn cookie vào tools/gemini-web-proxy/proxy.env và stage -> PHẢI CHẶN
    (tpl / "proxy.env").write_text("GEMINI_COOKIES=SID=real; __Secure-1PSID=leaked\n", encoding="utf-8")
    subprocess.run(["git", "add", "tools/gemini-web-proxy/proxy.env"], cwd=str(repo), check=True)
    ok_leak, bad_leak = helper.check_staged(repo)
    assert ok_leak is False
    assert any(p == "tools/gemini-web-proxy/proxy.env" for p, _ in bad_leak)

    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/cookies/abc.txt") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/cookies4/pushed-session.json") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/src/.git/HEAD") is not None
    assert helper.is_forbidden_staged_path("tools/gemini-web-proxy/proxy.env") is None

    # 3. Hợp đồng tĩnh của thư mục khuôn mẫu tools/gemini-web-proxy/ thật trên repo
    real_tpl = PROJECT_ROOT / "tools" / "gemini-web-proxy"
    assert real_tpl.is_dir()
    for req in (
        "start_proxy.bat",
        "khoi_dong_all.bat",
        "proxy.env",
        "proxy2.env",
        "proxy3.env",
        "proxy4.env",
        "cookie-sync-extension/manifest.json",
        "cookie-sync-extension/background.js",
        "src/Dockerfile",
    ):
        assert (real_tpl / req).exists(), f"Thiếu {req} trong tools/gemini-web-proxy"
    assert not (real_tpl / "src" / ".git").exists()
    for child in real_tpl.iterdir():
        assert not child.name.lower().startswith("cookies"), f"Không được đưa {child.name} vào tools/gemini-web-proxy"
    for env_f in sorted(real_tpl.glob("proxy*.env")):
        txt = env_f.read_text(encoding="utf-8")
        assert helper.find_proxy_env_cookie_leaks(txt) == [], f"{env_f.name} bị lộ cookie!"
        assert any(line.strip() == "GEMINI_COOKIES=" for line in txt.splitlines())

    # 4. Hợp đồng script đẩy/cập nhật/đóng gói/cài đặt
    assert "sync-proxy-template" in (PROJECT_ROOT / "day_cap_nhat.bat").read_text(encoding="ascii")
    assert "tools" in (PROJECT_ROOT / "day_cap_nhat.bat").read_text(encoding="ascii")
    assert "tools\\gemini-web-proxy" in (PROJECT_ROOT / "cap_nhat.bat").read_text(encoding="utf-8")
    assert "tools\\gemini-web-proxy" in (PROJECT_ROOT / "dong_goi_chia_se.bat").read_text(encoding="utf-8")
    assert "sync_gemini_web_proxy" in (PROJECT_ROOT / "setup.bat").read_text(encoding="utf-8")

    # 5. Kiểm tra thực thi logic :env_has_cookie_or_session của start_proxy.bat trên cmd.exe
    #    (bỏ qua proxy*.env rỗng và nhận diện đúng chuỗi cookie 3KB có ký tự đặc biệt)
    for bat_name in ("start_proxy.bat", "khoi_dong_all.bat"):
        raw_bat = (real_tpl / bat_name).read_bytes()
        assert raw_bat.count(b"\n") == raw_bat.count(b"\r\n"), f"{bat_name} phải dùng CRLF cho cmd.exe"
    start_bat_txt = (real_tpl / "start_proxy.bat").read_text(encoding="utf-8")
    marker = "\n:env_has_cookie_or_session"
    assert marker in start_bat_txt
    sub_code = start_bat_txt[start_bat_txt.index(marker) + 1 :]
    harness = tmp_path / "test_cookie_chk.bat"
    harness.write_bytes(
        (
            "@echo off\r\ncall :env_has_cookie_or_session \"%~1\" \"%~2\"\r\nexit /b %errorlevel%\r\n"
            + sub_code.replace("\r\n", "\n").replace("\n", "\r\n")
        ).encode("ascii")
    )
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("GEMINI_COOKIES=\r\nAPP_ENV=production\r\n", encoding="utf-8")
    filled_env = tmp_path / "filled.env"
    filled_env.write_text(
        "GEMINI_COOKIES=SID=abc; __Secure-1PSID=" + ("A" * 2900) + "; X=\"a&b|c\"\r\nAPP_ENV=production\r\n",
        encoding="utf-8",
    )
    no_cdir = tmp_path / "no_cookies"
    with_cdir = tmp_path / "with_cookies"
    with_cdir.mkdir()
    (with_cdir / "pushed-session.json").write_text("{}", encoding="utf-8")

    rc_empty = subprocess.run(["cmd.exe", "/c", str(harness), str(empty_env), str(no_cdir)], capture_output=True).returncode
    rc_filled = subprocess.run(["cmd.exe", "/c", str(harness), str(filled_env), str(no_cdir)], capture_output=True).returncode
    rc_session = subprocess.run(["cmd.exe", "/c", str(harness), str(empty_env), str(with_cdir)], capture_output=True).returncode
    assert rc_empty == 1, "proxy*.env có GEMINI_COOKIES= rỗng phải bị bỏ qua (errorlevel 1)"
    assert rc_filled == 0, "proxy*.env có cookie 3KB phải được nhận diện (errorlevel 0)"
    assert rc_session == 0, "proxy*.env rỗng nhưng có pushed-session.json phải được nhận diện (errorlevel 0)"
















