# Kiến trúc Dự án `TomTatBienSoan`

Tài liệu này mô tả kiến trúc thực tế hiện tại của `TomTatBienSoan` sau đợt tái cấu trúc mô-đun hóa toàn diện (backend Python, frontend ES modules/CSS, khuôn mẫu Proxy dùng chung và bộ kiểm thử hồi quy theo miền).

---

## 1. Tổng quan & Quy mô Mã nguồn

- **Mục tiêu:** Tự động hóa quy trình gán nhãn **Tóm tắt – Biên soạn** văn bản tiếng Việt trên file `.docx` (đơn văn bản `S*` và đa văn bản `M*`), kết hợp Web UI review thời gian thực, CLI, và quy trình Agent Batch Zero-API.
- **Tech Stack:**
  - **Backend:** Python 3.11+ (`google-genai` SDK Interactions API, `requests` cho OpenAI-compatible Proxy, Flask + SSE, `python-docx`, `openpyxl`, `Jinja2`, `PyYAML`).
  - **Frontend:** Vanilla ES Modules (`type="module"`), CSS phân tách theo tầng, không cần bundler.
  - **Proxy (tùy chọn):** Go proxy `gemini-web-to-api` đóng gói trong Docker đặt gọn tại một thư mục duy nhất `tools/gemini-web-proxy/` (`src/`, `cookie-sync-extension/`, `start_proxy.bat`, `khoi_dong_all.bat`, `proxy.env.example`; dữ liệu cá nhân `proxy*.env` & `cookies*/` được `.gitignore` và `updater.py` bảo vệ tuyệt đối).
- **Quy mô sau tái cấu trúc:**
  - **Backend Python (`src/tomtat/`):** 65 file (31.016 LOC) — không còn file "god-object" trộn nhiều tầng trách nhiệm.
  - **Frontend (`src/tomtat/web/static/`):** 22 file JS ES modules (6.787 LOC), 5 file CSS (2.056 LOC), 1 template `index.html` (425 LOC).
  - **Kiểm thử (`tests/`):** 19 file (27.089 LOC), **282 test tự động** (gồm bộ hồi quy chia theo 6 miền trong `tests/regressions/`).

---

## 2. Sơ đồ Phân tầng & Phụ thuộc

```mermaid
graph TD
    subgraph "Presentation Layer"
        CLI["cli.py (680 LOC)"]
        APP["web/app.py (110 LOC)"]
        ROUTES["web/routes/<br/>files, process, review, system, archive, eval_opt, _helpers"]
        FE["web/static/<br/>app.js + modules/{editor/, modals/, ...}<br/>app.css + styles/{base,layout,editor,modals}.css"]
        SCRIPTS["scripts/agent_batch.py"]
    end

    subgraph "Service Layer (src/tomtat/services/)"
        FS["file_service.py<br/>CRUD, save, approve, export"]
        BS["batch_service.py<br/>BatchManager, SSE, auto-retry"]
        CS["client_service.py<br/>Client cache & RPD admin"]
        LS["log_service.py<br/>Log formatting & healing"]
        PS["provider_service.py<br/>Provider config & live status"]
        RS["rerun_service.py<br/>Step/full rerun orchestration"]
    end

    subgraph "Domain Layer"
        PIPE["pipeline/<br/>orchestrator, steps, stale"]
        CHK["checks/<br/>core, extract_checks, abstract_checks,<br/>scoring, suspicious, feedback"]
        MEM["memory/<br/>store, retrieval, suspicious_learning, backfill"]
        EVAL["eval_opt/<br/>corpus, features, calibrator, risk_model, guidance"]
        UNITS["units/<br/>core, structure, trimming"]
        TEXT["textutil/<br/>core, hygiene"]
    end

    subgraph "Infrastructure & Integration"
        LLM_BASE["llm/<br/>base, quota, quota_logs, mock"]
        LLM_GEM["llm/gemini/<br/>client, pool, stream, quota_sync, outage"]
        LLM_OAI["llm/openai_compat/<br/>client, pool, json_repair, probe"]
        STATE["state.py & models.py"]
        DOCX["docx_io.py"]
        PROMPTS["prompts.py + prompts/*.md"]
        CFG["config.py + config.yaml"]
        UPD["updater.py + proxy_sync.py"]
        RPT["report.py"]
    end

    FE --> ROUTES
    APP --> ROUTES
    APP --> UPD
    CLI --> FS
    CLI --> CS
    CLI --> BS
    ROUTES --> FS
    ROUTES --> BS
    ROUTES --> CS
    ROUTES --> LS
    ROUTES --> PS
    ROUTES --> RS
    SCRIPTS --> UNITS
    SCRIPTS --> CHK
    SCRIPTS --> STATE

    BS --> FS
    BS --> CS
    RS --> FS
    RS --> BS
    RS --> PIPE
    PS --> CS
    PS --> LLM_OAI
    FS --> PIPE
    FS --> STATE
    FS --> DOCX
    FS --> CHK
    FS --> MEM
    FS --> LS
    FS --> RPT

    PIPE --> LLM_BASE
    PIPE --> PROMPTS
    PIPE --> CHK
    PIPE --> STATE
    PIPE --> UNITS
    PIPE --> MEM
    PIPE --> EVAL
    CHK --> EVAL
    UNITS --> EVAL
    FS --> EVAL
    ROUTES --> EVAL

    LLM_GEM --> LLM_BASE
    LLM_OAI --> LLM_BASE
    LLM_BASE --> CFG
    CHK --> TEXT
    CHK --> UNITS
    UNITS --> DOCX
    UNITS --> TEXT
    MEM --> TEXT
    MEM --> UNITS
```

---

## 3. Luồng Xử lý AI (Pipeline)

```mermaid
sequenceDiagram
    participant U as Web UI / CLI
    participant S as Services (Batch/File/Rerun)
    participant P as pipeline/ (orchestrator + steps)
    participant L as llm/ (Gemini hoặc OpenAICompat)
    participant C as checks/ (25+ rules)
    participant M as memory/ (TF-IDF + Rules)

    U->>S: Chạy hàng loạt hoặc chạy lại 1 file
    S->>P: process_file(docx_path)
    P->>P: step_inspect → đọc .docx, tách units, kiểm nghi hủy
    alt File nghi hủy & chưa duyệt Hợp lệ
        P-->>S: Dừng an toàn (chờ người duyệt xác nhận)
    else File hợp lệ
        P->>M: Truy xuất bài mẫu gần nhất + Sổ tay quy tắc
        alt combine_label_extract = true (mặc định)
            P->>L: step_label_and_extract (1 lượt gọi)
        else Tách rời
            P->>L: step_label → step_extract
        end
        P->>C: Kiểm trích chọn (nguyên văn, excerpts, đề mục, 10–50%)
        P->>L: _generate_abstract_loop (tối đa max_attempts + nén khẩn cấp)
        P->>C: Kiểm biên soạn (B/T <= 70%, số liệu, ký tự lạ, viết tắt, thoát chuỗi...)
        opt judge.enabled = true & checks OK (hoặc gọi thủ công)
            P->>L: step_judge (G-Eval bằng Flash-Lite)
        end
        P->>P: finalize_status & lưu state.json + drafts/vNNN.json
        P-->>S: Kết quả + tiến độ SSE
    end
```

---

## 4. Bản đồ Package & Trách nhiệm Chi tiết

### 4.1. Tầng LLM (`src/tomtat/llm/`)
Tất cả symbol công khai được re-export qua `tomtat.llm`, `tomtat.llm.base`, `tomtat.llm.gemini` và `tomtat.llm.openai_compat` để giữ tương thích hoàn toàn.

| Module | LOC | Trách nhiệm chính |
| :--- | ---: | :--- |
| `llm/base.py` | 575 | `BaseClient`, `LLMResult`, `LLMError`, `LLMAuthError`, `LLMCancelledError`, `LLMAntiSweepError`, context vars (`bind_log_context`, `bind_cancel_event`, `bind_model_override`), provider summary. |
| `llm/quota.py` | 1.865 | Chu kỳ reset `00:00 PT` (`15:00 VN`), đọc/ghi bền vững `quota_exhausted.json`, `disabled_keys.json`, `manual_locked_keys.json`, `get_rpd_status`, `get_key_rpd_details`, `lock/unlock_quota_on_disk`. |
| `llm/quota_logs.py` | 897 | Phân loại log RPD, cache đọc log theo chu kỳ (`_get_cached_cycle_log_records`), tự phục hồi lỗi RPM vùng tạm thời (`_heal_regional_rpm_exhausted_items`). |
| `llm/gemini/client.py` | 2.190 | `GeminiClient` điều phối vòng lặp `generate_json`, fallback chuỗi 5 model, retry/failover, khóa cứng `*-lite` khi non-lite còn RPD. |
| `llm/gemini/stream.py` | 1.532 | Gọi `google-genai` Interactions API (SSE streaming tiền cảnh `store=False`, tùy chọn chạy nền), nối dòng, đọc thought/text và chuẩn hóa lỗi mạng/SDK. |
| `llm/gemini/quota_sync.py` | 1.727 | Đồng bộ nóng khóa thủ công/khóa vĩnh viễn, cộng RPD cục bộ (`stop_at_local_ok_rpd`), cách ly `429_zero_quota`, cầu dao Anti-Sweep, `probe_key_model`. |
| `llm/gemini/pool.py` | 871 | Chiến lược chọn key (`sticky` / `round_robin`), đặt chỗ pacing RPM `(key, model)` dưới `_key_lock`, giãn nhịp cổng toàn cục & QPS backoff. |
| `llm/gemini/outage.py` | 602 | Mạch ngắt bão `503` (1 lỗi → hạ nhiệt leo thang `3p→6p→12p→15p`), nửa mở (`half-open probe lease`), và định tuyến bước nhẹ khi model chính chậm. |
| `llm/openai_compat/client.py` | 1.024 | `OpenAICompatClient.generate_json`, hỗ trợ `reasoning_effort_by_model`, phát hiện hạ cấp/thiếu Thinking/canned refusal, `fallback_on_transient_errors`. |
| `llm/openai_compat/json_repair.py` | 781 | Trích xuất & phục hồi JSON từ Proxy Web (bao gồm tiền tố cắt cụt `BUG-103`, dấu phẩy thừa, ngoặc kép chưa escape, nhận diện từ chối mẫu). |
| `llm/openai_compat/pool.py` | 596 | Pool đa tài khoản Proxy (`_ProxyEndpointState`), lập lịch đa model song song (`_acquire_endpoint_for_models`, `in_flight <= 1`/tài khoản), cooldown 429/timeout và cách ly theo model. |
| `llm/openai_compat/probe.py` | 286 | Kiểm tra sức khỏe endpoint Proxy (`probe_openai_compat`), dọn danh sách model hiển thị (`hidden_models`), chuẩn hóa URL. |
| `llm/mock.py` | 199 | `MockClient` chạy pipeline offline để kiểm thử không cần API key. |

### 4.2. Tầng Nghiệp vụ Miền (Domain Layer)

| Package / Module | Files | LOC | Trách nhiệm chính |
| :--- | ---: | ---: | :--- |
| `pipeline/` (`orchestrator`, `steps`, `stale`) | 4 | 2.106 | Điều phối `Pipeline` & `process_file`, 5 bước xử lý (`step_inspect`, `step_label`, `step_extract`, `step_label_and_extract`, `step_abstract`, `step_judge`), đồ thị `STALE_DEPENDENTS`. |
| `checks/` (`core`, `extract_checks`, `abstract_checks`, `scoring`, `suspicious`, `feedback`) | 7 | 1.687 | 25+ quy tắc kiểm tra cơ học: `_UnitMatcherIndex` kiểm nguyên văn + `excerpts`, kiểm độ dài `B/T <= 70%`, số liệu/ngoại lai/viết tắt/thoát chuỗi, ước lượng ROUGE-2/BARTScore/G-Eval, phát hiện file nghi hủy. |
| `memory/` (`store`, `retrieval`, `suspicious_learning`, `backfill`) | 5 | 1.727 | Lưu trữ `learned_memory.json`, cache chỉ mục TF-IDF truy xuất bài mẫu gần nhất (ưu tiên `verified_pass`, cấm `verified_fail`), tự học/hiệu chỉnh luật nghi hủy offline, backfill từ bài đã duyệt. |
| `eval_opt/` (`corpus`, `features`, `calibrator`, `risk_model`, `guidance`) | 6 | ~3.000 | Kho dữ liệu chấm điểm `work/eval_corpus.sqlite` (nhập trực tiếp `.docx` + Excel `ĐƠN`/`ĐA`/`LỖI`), trích xuất ~35 đặc trưng offline (0 API), hiệu chỉnh ngân sách Empirical Bayes (`work/eval_calibration.json`), bộ dự báo rủi ro L2 Logistic Regression (5-fold CV) cho ROUGE-2 / G-Eval / BARTScore, hướng dẫn 3 bước (`extract`, `abstract`, `judge`), cặp đối chiếu Đạt vs Trượt và Selective Risk Gate / Smart Auto-Judge. |
| `units/` (`core`, `structure`, `trimming`) | 4 | 1.531 | Phân rã văn bản thành `units`, `units_content_digest` duy nhất toàn dự án, xử lý `excerpts` & ghép bản trích chọn, giữ đề mục đánh số, cắt tỉa cục bộ khi > 50%. |
| `textutil/` (`core`, `hygiene`) | 3 | 1.136 | Chuẩn hóa NFC, đếm từ, tách câu (`TextConfig`), làm sạch/phát hiện chuỗi thoát (`\n`, `&#10;`, `<br>`), ký tự ngoại lai, từ tiếng Anh lọt, từ viết tắt phi chuẩn. |
| `state.py`, `models.py`, `docx_io.py`, `prompts.py` | 4 | 1.070 | `FileWorkspace` & lịch sử phiên bản `drafts/vNNN.json`, `TypedDict` mô hình dữ liệu, đọc/ghi `.docx` theo mẫu bảng 3 hàng, render prompt Jinja2 + JSON schemas. |

### 4.3. Tầng Dịch vụ, Trình bày & Tiện ích Hạ tầng

| Package / Module | Files | LOC | Trách nhiệm chính |
| :--- | ---: | ---: | :--- |
| `services/` (`batch_service`, `file_service`, `rerun_service`, `provider_service`, `client_service`, `log_service`) | 7 | 4.457 | Toàn bộ nghiệp vụ dùng chung cho Web và CLI: hàng đợi song song `BatchManager` + SSE + `retry_until_draft`, vòng đời file, chạy lại từng bước có xếp hàng, cấu hình/kiểm tra Provider, quản lý cache client & RPD, chuẩn hóa & dọn log treo. |
| `web/` (`app.py`, `routes/{files,process,review,system,archive,eval_opt,_helpers}.py`) | 10 | ~1.700 | Lớp HTTP mỏng (Blueprint) xác thực input và ủy quyền xuống `services/` và `eval_opt/`. |
| `web/static/modules/` (`editor/`, `modals/` gồm `archive.js` & `eval_opt.js`, `batch`, `sidebar`, `provider`, `state`, `utils`) + `app.js` | 24 | ~8.200 | SPA ES Modules chia theo miền (`editor.js` và `modals.js` là barrel mỏng), gồm huy hiệu `🎯 Dự báo Đạt`, bộ lọc rủi ro cao và bảng quản lý Kho Batch / Tối ưu Đạt. |
| `web/static/styles/` (`base`, `layout`, `editor`, `modals`) + `app.css` | 5 | 2.056 | Giao diện tách 4 stylesheet theo phạm vi, nạp tập trung qua `@import` trong `app.css`. |
| `updater.py` & `proxy_sync.py` | 2 | ~1.060 | Cập nhật OTA từ GitHub (Git/ZIP, bảo vệ `PROTECTED_ENTRIES` cùng `tools/gemini-web-proxy/{proxy*.env,cookies*/}`) và quản lý thư mục Proxy đơn nhất `tools/gemini-web-proxy/` (tự tạo `proxy.env` từ `proxy.env.example`, di trú 1 lần cookie cũ từ `work/gemini-web-proxy/`, kiểm tra chống lộ cookie dùng chung cho `updater.py`, `web/app.py`, `.agents/push_helper.py` và `.agents/verify_guard.py`). |
| `config.py`, `cli.py`, `report.py` | 3 | 1.508 | Tải/hợp nhất `config.yaml` + `config.local.yaml` + `api_keys.txt`, lệnh CLI `tomtat`, xuất báo cáo Excel/CSV theo yêu cầu. |

---

## 5. Kiến trúc Kiểm thử & Regression Guard

Để tránh lặp lại các lỗi đã khắc phục, dự án vận hành quy trình khóa lỗi 3 lớp (xem chi tiết tại [AGENTS.md](../AGENTS.md) và [docs/KNOWN_BUGS.md](KNOWN_BUGS.md)):

1. **Guard tĩnh nhanh (`.agents/verify_guard.py`):** Kiểm tra cú pháp Python toàn bộ `src/tomtat/`, `scripts/`, `.agents/`, kiểm tra ES module `import`/`export` (kể cả barrel re-export) & cú pháp JS qua Node.js, kiểm tra CSS `@import`, xác thực `config.yaml`, đối chiếu ID/script/style trong `index.html`, và chặn tuyệt đối rò rỉ cookie hoặc file rác upstream trong `tools/gemini-web-proxy/`.
2. **Unit & Integration tests (`tests/test_*.py`):** Bao phủ `textutil`, `docx_io`, `checks`, `llm`, `openai_compat`, `pipeline`, `services`, `agent_batch`, `archive_service`, và `eval_opt` (4 giai đoạn Eval-Driven Pass-Rate Optimizer).
3. **Bộ Regression Tests chia theo 6 miền (`tests/regressions/`):** 224 test gắn trực tiếp với từng mục `BUG-001` → `BUG-106`:
   - `test_llm_gemini.py` (80 tests)
   - `test_services_web.py` (51 tests)
   - `test_pipeline_checks.py` (36 tests)
   - `test_llm_openai_compat.py` (26 tests)
   - `test_updater_scripts.py` (16 tests)
   - `test_memory_suspicious.py` (11 tests)
   - `_helpers.py` (fixture & helper dùng chung, kèm `tests/helpers.py::read_frontend_source` để kiểm tra hợp đồng toàn bộ submodule JS/CSS).

---

## 6. Các Bất Biến Kiến Trúc Cốt Lõi

- **An toàn dữ liệu người dùng:** `input/`, `output/`, `work/`, `.venv/`, `.env`, `api_keys.txt`, `config.local.yaml`, `tools/gemini-web-proxy/proxy*.env` và `tools/gemini-web-proxy/cookies*/` nằm ngoài kiểm soát Git và được `PROTECTED_ENTRIES` + `is_protected_update_path` bảo vệ tuyệt đối khi cập nhật.
- **Tương thích monkeypatch & API nội bộ:** Các package tách mới (`llm/`, `llm/gemini/`, `llm/openai_compat/`, `textutil/`, `units/`, `memory/`, `pipeline/`, `services/`) đều re-export đầy đủ symbol tại `__init__.py` và đọc động các hook cần thiết từ package gốc (`_g()` trong `llm/gemini/`, `_cache_holder()` trong `services/client_service.py`, `sys.modules[__package__].process_file` trong `pipeline/orchestrator.py`).
- **Tách bạch hai chế độ Provider:** Google AI Studio Free Tier luôn giữ trần cứng `max_workers: 3`, `sticky`, `15:00 VN` reset, khóa ngay `429 RPD ngày` ở lần đầu (`BUG-066`); Multi-Account Proxy mở rộng theo số endpoint thực tế tối đa `MAX_PROXY_WORKERS = 8` với cô lập `in_flight <= 1`/tài khoản (`BUG-100`, `BUG-104`).
- **Chuẩn nghiệp vụ gán nhãn:** `B/T <= 70%` tuyệt đối; trích chọn nguyên văn hỗ trợ `excerpts` (`BUG-096`); quy tắc 4 bước cho nội dung phản động/xuyên tạc (`BUG-087`); chặn tự động file `nghi hủy` tới khi người duyệt xác nhận (`BUG-047`).
