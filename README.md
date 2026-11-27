# Công cụ tự động hóa dự án gán nhãn "Tóm tắt – Biên soạn" văn bản tiếng Việt (`tomtat`)

Công cụ chạy cục bộ trên Windows giúp tự động hóa quy trình hoàn thiện các file `.docx` của dự án gán nhãn **Tóm tắt – Biên soạn** văn bản tiếng Việt. Hỗ trợ **2 chế độ AI** (**Google AI Studio Free Tier** qua pool `api_keys.txt` và **Gemini Web Proxy** đa tài khoản chuẩn OpenAI-compatible), kèm **giao diện Web Review** (`127.0.0.1:8765`), **CLI** (`tomtat.bat`) và **chế độ Agent Batch không tốn API** (`scripts/agent_batch.py`).

---

## 1. Cài đặt nhanh trong 3 bước (Windows 10/11)

### Bước 1: Chuẩn bị Python 3.11+
Mở **Command Prompt (cmd)** và kiểm tra `python --version`.
- Nếu máy chưa có Python, `setup.bat` có thể tự động cài qua `winget`, hoặc tải trực tiếp bản 64-bit tại https://www.python.org/downloads/windows/ (**nhớ tick `Add python.exe to PATH`**).

### Bước 2: Chạy `setup.bat` và nạp khóa API (hoặc thiết lập Proxy Web)
1. Nhấp đúp chuột vào `setup.bat`. Script tự tạo môi trường ảo `.venv`, cài thư viện trong `requirements.txt`, đồng bộ khuôn mẫu `work\gemini-web-proxy\` (nếu chưa có) và mở `api_keys.txt`.
2. **Cách A — Google AI Studio (mặc định, Free Tier 0 đồng):**
   - Tạo API key tại https://aistudio.google.com/apikey (khuyến nghị 1–3 key từ các project độc lập; hỗ trợ thêm nhiều key hơn khi cần).
   - Dán mỗi key trên 1 dòng vào `api_keys.txt` (`AIzaSy...`, hỗ trợ ghi chú `# ...` cuối dòng), bấm `Ctrl + S` rồi đóng Notepad. (`api_keys.txt` luôn được ưu tiên hơn biến môi trường `.env`.)
3. **Cách B — Gemini Web Proxy (đa tài khoản Docker, không giới hạn RPD Free Tier):**
   - Xem hướng dẫn chi tiết tại [docs/GEMINI_WEB_PROXY.md](docs/GEMINI_WEB_PROXY.md) và file mẫu `config.local.gemini-web.example.yaml`.
   - Có thể cấu hình và chuyển đổi trực tiếp ngay trên thanh Provider trong giao diện Web (lưu vào `config.local.yaml`, không bị ghi đè khi cập nhật mã nguồn).

### Bước 3: Khởi động và làm việc
- Nhấp đúp `khoi_dong.bat` → trình duyệt tự mở **http://127.0.0.1:8765**.
- Khi kết thúc ca làm việc, nhấp đúp `tat_server.bat` để tắt máy chủ sạch sẽ.
- Khi có bản mới trên GitHub, nhấp đúp `cap_nhat.bat` (hoặc bấm nút **Cập nhật** ngay trên giao diện Web; dữ liệu trong `input/`, `output/`, `work/`, `api_keys.txt`, `.env`, `config.local.yaml` luôn được bảo vệ tuyệt đối).

---

## 2. Cấu trúc thư mục dự án

```text
D:\TomTatBienSoan\
├─ config.yaml                        # Cấu hình mặc định (provider, fallback chain, ngưỡng kiểm tra...)
├─ config.local.yaml                  # (Tùy chọn, gitignored) Ghi đè cấu hình cá nhân trên từng máy
├─ config.local.gemini-web.example.yaml # Mẫu cấu hình chế độ Gemini Web Proxy đa tài khoản
├─ api_keys.txt / api_keys.example.txt # Danh sách Gemini API keys (api_keys.txt được .gitignore bảo vệ)
├─ requirements.txt                   # Thư viện Python
├─ setup.bat                          # Cài đặt môi trường .venv và chuẩn bị file cấu hình
├─ khoi_dong.bat                      # Khởi động máy chủ Web Review (127.0.0.1:8765)
├─ tat_server.bat                     # Tắt máy chủ Web Review
├─ cap_nhat.bat                       # Cập nhật mã nguồn & prompt từ GitHub
├─ day_cap_nhat.bat                   # Đồng bộ khuôn mẫu proxy sạch, kiểm tra guard và đẩy lên GitHub
├─ dong_goi_chia_se.bat               # Đóng gói bản chia sẻ ZIP (không kèm dữ liệu cá nhân/cookie/keys)
├─ tomtat.bat                         # Lối tắt dòng lệnh CLI
├─ input\                             # File .docx đầu vào
├─ output\                            # File .docx đã duyệt & file ZIP tải theo ngày
├─ work\                              # Dữ liệu làm việc theo từng file (state, units, drafts, logs, learned_memory.json, gemini-web-proxy)
├─ prompts\                           # Mẫu prompt Jinja2 (system, label, extract, label_extract, abstract, judge, distill_rules, styles/)
├─ scripts\                           # Công cụ xử lý bổ trợ (agent_batch.py — chạy hàng loạt Zero-API bằng Agent)
├─ tools\gemini-web-proxy\            # Khuôn mẫu sạch cho Gemini Web Proxy (mã Go, extension đồng bộ cookie, proxy*.env để trống cookie)
├─ src\tomtat\                        # Mã nguồn chính (llm/, pipeline/, checks/, units/, textutil/, memory/, services/, web/)
├─ tests\                             # Bộ test tự động & tests/regressions/ chia theo miền chức năng
├─ docs\                              # Tài liệu kiến trúc (ARCHITECTURE.md), sổ lỗi (KNOWN_BUGS.md), hướng dẫn Proxy & tài liệu nghiệp vụ (.docx)
└─ samples\                           # File mẫu M54629.docx
```

---

## 3. Tính năng nổi bật trên giao diện Web

### Chạy AI & Điều phối luồng an toàn
- **Nạp file & sắp xếp linh hoạt:** Kéo thả hoặc bấm `+ Thêm file .docx`; đảo chiều danh sách `🔻 Cuối lên đầu` / `🔺 Đầu lên trước`; chạy cuốn chiếu tự động hoặc theo danh sách đang lọc.
- **Google AI Studio Free Tier (mặc định):**
  - Chuỗi model bậc thang 5 cấp: `gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` (bước gộp `label_extract` mặc định ưu tiên `3.8-flash → 3.6-flash` để giữ trọn 20 RPD Hydrogen cho `abstract`; `judge`/`distill_rules` dùng `*-lite` 500 RPD/key).
  - Chiến lược bám key (`sticky`), giãn nhịp RPM theo từng `(key, model)`, SSE streaming tiền cảnh, cầu dao bão `503` (trượt nhanh sau 1 lần 503 + hạ nhiệt leo thang `3p → 6p → 12p → 15p`), cầu dao Anti-Sweep, reset chu kỳ theo `00:00 Pacific Time` (`15:00` giờ VN) và trần cứng `max_workers: 3` (mặc định `workers: 2`).
  - Hộp thoại **Theo dõi & Quản lý RPD** hỗ trợ xem chi tiết theo từng `(key, model)`, tự khóa/mở khóa thủ công (`manual_locked_keys.json`) và test từng ô.
- **Gemini Web Proxy đa tài khoản (`openai_compat`):**
  - Hỗ trợ chạy song song nhiều tài khoản độc lập (`:4981`–`:4984`, tới `min(endpoint_count, 8)` luồng với cô lập `in_flight <= 1`/tài khoản), hiển thị trực tiếp tài khoản nào đang xử lý file nào trên thanh trạng thái, sidebar và Nhật ký AI.
  - Hỗ trợ kiểm tra hạ cấp model (`strict_model`), kiểm tra pha suy luận (`require_reasoning`), mức Thinking riêng theo model (`reasoning_effort_by_model`), chế độ tự chạy bù nhiều vòng cho tới khi tất cả file có nháp (`retry_until_draft`) và tùy chọn giữ nguyên model chính khi gặp lỗi tạm thời (`fallback_on_transient_errors: false`).

### Biên soạn, Kiểm tra cơ học & Tự học
- **Kiểm tra cơ học thời gian thực (25+ quy tắc):** Trích chọn nguyên văn (hỗ trợ cả trích lọc phần/vế ý chính trong câu `excerpts`, giữ đề mục đánh số, kiểm tra tỉ lệ nén `10%–50%`), quy tắc cứng `B/T <= 70%`, cấm ký tự ngoại lai/từ tiếng Anh lọt/từ viết tắt phi chuẩn/chuỗi thoát `\n`/`&#10;`, biên soạn đa văn bản tách đoạn độc lập, và quy tắc 3 nhóm cho quan điểm nhạy cảm/gây tranh cãi (giữ nguyên quan điểm đấu tranh phù hợp chủ trương của Đảng; trình bày trung lập, thận trọng với cáo buộc chưa kiểm chứng/tin giả và quan điểm nhạy cảm hướng về đối tượng không phải Việt Nam; chỉ trình bày phê phán ở ngôi thứ ba cho nội dung độc hại, xuyên tạc nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam).
- **Nhận diện & chặn tự động file nghi hủy (`⚠️ Nghi hủy`):** Chặn chạy AI tự động cho tới khi người dùng xem và bấm `Hợp lệ` hoặc `⛔ Không hợp lệ (Hủy bài)`; hỗ trợ đánh dấu hủy thủ công và tự học hiệu chỉnh offline.
- **Chỉnh sửa trực quan & Lịch sử phiên bản:** Tick/bỏ tick câu trích chọn, nút `✂` tách câu thủ công, `↻ Tách lại câu` giữ nguyên nháp, 4 nút chạy lại AI 1-click kèm ghi chú gửi AI (`#ai-note`) và chọn đích danh model, lịch sử phiên bản (`drafts/vNNN.json`) có rollback.
- **Bộ nhớ tự học tích lũy (`work/learned_memory.json`):** Tự truy xuất bài đã duyệt giống nhất (TF-IDF) làm ví dụ và đúc kết Sổ tay quy tắc bằng Flash-Lite (0 RPD model chính).
- **Xuất thành phẩm:** Bấm **Duyệt & Ghi .docx**, tải gọn theo ngày bằng `⬇ Tải ZIP hôm nay`.

---

## 4. Dòng lệnh (CLI) & Chế độ Zero-API

### Lệnh CLI (`tomtat.bat`)
```bat
tomtat.bat process --workers 2              REM Chạy toàn bộ file trong input\ (trần Free Tier <= 3)
tomtat.bat process input\M54629.docx        REM Chạy riêng 1 file
tomtat.bat status                           REM Xem trạng thái toàn bộ file
tomtat.bat rpd                              REM Xem bảng RPD & trạng thái API keys
tomtat.bat export --all-approved            REM Xuất toàn bộ file đã duyệt ra output\
tomtat.bat report                           REM Xuất báo cáo Excel/CSV (chỉ tạo khi gọi thủ công)
```

### Chế độ Agent Batch không dùng API (`scripts/agent_batch.py`)
Dành cho quy trình xử lý hàng loạt trực tiếp bằng Agent (xem `.agents/skills/tomtat-batch/SKILL.md`):
```bat
.venv\Scripts\python.exe scripts\agent_batch.py status
.venv\Scripts\python.exe scripts\agent_batch.py list-pending
```

---

## 5. Kiểm thử & Bảo vệ chống tái diễn lỗi

Mọi thay đổi mã nguồn nên kiểm chứng bằng bộ Regression Guard và toàn bộ test suite (chi tiết bất biến xem tại [docs/KNOWN_BUGS.md](docs/KNOWN_BUGS.md) và [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

```bat
.venv\Scripts\python.exe .agents\verify_guard.py
.venv\Scripts\pytest.exe -q
```
