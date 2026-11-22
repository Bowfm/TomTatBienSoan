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
