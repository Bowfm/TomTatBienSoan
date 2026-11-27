# TomTatBienSoan — Công cụ tự động hóa "Tóm tắt – Biên soạn" văn bản tiếng Việt (`.docx`)

Công cụ chạy cục bộ trên **Windows 10/11** giúp tự động hóa quy trình gán nhãn, trích chọn và biên soạn tóm tắt các file `.docx` tiếng Việt (đơn văn bản `S*` và đa văn bản `M*`).

- **Giao diện Web duyệt trực quan:** `http://127.0.0.1:8765` (xem song song bản gốc – trích chọn – biên soạn, kiểm tra cơ học thời gian thực, lịch sử phiên bản, xuất `.docx` & tải ZIP theo ngày).
- **2 chế độ AI chuyển đổi 1-click:**
  1. **🔑 Google AI Studio (Free Tier — 0 đồng, khuyên dùng khi mới bắt đầu):** chỉ cần dán API Key vào `api_keys.txt`.
  2. **🔌 Gemini Web Proxy (Docker — 1–4 tài khoản song song):** tận dụng hạn mức tài khoản Gemini Web / Google AI Pro, không giới hạn RPD Free Tier (tất cả nằm gọn trong duy nhất `tools\gemini-web-proxy\`).
- **Hỗ trợ thêm:** Dòng lệnh CLI (`tomtat.bat`) và chế độ Agent Batch không tốn API (`scripts/agent_batch.py`).

---

## 1. Hướng dẫn cài đặt từ GitHub (4 bước cho người mới)

### Yêu cầu tối thiểu
- **Hệ điều hành:** Windows 10 hoặc Windows 11 (64-bit).
- **Python 3.11+:** Nếu chưa có, `setup.bat` có thể tự động cài Python 3.12 qua `winget` (hoặc mở trang tải chính thức).
- **Docker Desktop *(tùy chọn)*:** Chỉ cần cài nếu bạn chọn **Chế độ B (Gemini Web Proxy)**. Nếu dùng **Chế độ A (Google AI Studio Free Tier)** thì **không cần Docker**.

### Bước 1 — Tải dự án về máy
Chọn **1 trong 2 cách**:
- **Cách 1 (Đơn giản nhất — không cần Git):**
  1. Trên trang GitHub này, bấm nút xanh **`<> Code`** → chọn **`Download ZIP`**.
  2. Chuột phải vào file `.zip` vừa tải → chọn **`Extract All...`** (Giải nén tất cả) ra một thư mục ngắn gọn không dấu, ví dụ: `D:\TomTatBienSoan`.
  > [!IMPORTANT]
  > **Bắt buộc giải nén xong mới chạy `setup.bat`.** Không nhấp đúp chạy trực tiếp bên trong file `.zip`.
- **Cách 2 (Dùng Git):**
  ```bat
  git clone https://github.com/Bowfm/TomTatBienSoan.git
  cd TomTatBienSoan
  ```

### Bước 2 — Chạy cài đặt tự động (chỉ làm 1 lần đầu)
1. Mở thư mục `TomTatBienSoan`, nhấp đúp vào **`setup.bat`**.
   - *(Nếu Windows SmartScreen hiện cảnh báo màu xanh "Windows protected your PC", bấm **More info** → **Run anyway**.)*
2. `setup.bat` sẽ tự động:
   - Tìm (hoặc tự cài qua `winget`) Python 3.11+.
   - Tạo môi trường ảo `.venv` và cài toàn bộ thư viện trong `requirements.txt`.
   - Tạo các thư mục làm việc (`input\`, `output\`, `work\`), tệp `api_keys.txt` và tệp cấu hình mẫu `tools\gemini-web-proxy\proxy.env`.
3. Ở cuối `setup.bat`, chọn chế độ AI bạn muốn dùng ngay (`[1]` AI Studio, `[2]` Gemini Web Proxy, hoặc `[3]` Bỏ qua để cấu hình sau trên Web).

### Bước 3 — Nạp khóa AI & Khởi động

#### Cách A — Dùng Google AI Studio (Nhanh nhất, miễn phí 0 đồng)
1. Truy cập https://aistudio.google.com/apikey → đăng nhập Google → bấm **Create API key** (khuyến nghị tạo 1–3 key từ các project độc lập; hỗ trợ thêm nhiều key).
2. Mở file **`api_keys.txt`** ở thư mục gốc, dán mỗi key trên 1 dòng (bắt đầu bằng `AIzaSy...`, có thể ghi chú `# ...` cuối dòng) rồi bấm `Ctrl + S`.
3. Nhấp đúp **`khoi_dong.bat`** → trình duyệt tự mở **`http://127.0.0.1:8765`**.

#### Cách B — Dùng Gemini Web Proxy (Docker, 1–4 tài khoản song song)
1. Cài [Docker Desktop for Windows](https://www.docker.com/products/docker-desktop/) và mở sẵn.
2. Copy file `config.local.gemini-web.example.yaml` thành `config.local.yaml` (hoặc cấu hình trực tiếp bằng nút **`⚙️ Cấu hình Proxy`** trên giao diện Web; nếu đã chọn `[2]` trong `setup.bat` thì bước này đã tự làm sẵn).
3. Mở **`tools\gemini-web-proxy\proxy.env`**, dán Cookie từ `gemini.google.com` vào sau `GEMINI_COOKIES=` (xem hướng dẫn chi tiết từng bước & cách cài tiện ích tự đồng bộ cookie cho 1–4 tài khoản tại **[docs/GEMINI_WEB_PROXY.md](docs/GEMINI_WEB_PROXY.md)**).
4. Nhấp đúp **`tools\gemini-web-proxy\khoi_dong_all.bat`** → script tự build/chạy Docker Proxy và mở luôn giao diện Web **`http://127.0.0.1:8765`**.

### Bước 4 — Sử dụng hằng ngày & Cập nhật
- **Nạp bài cần làm:** Chép các file `.docx` vào thư mục `input\` hoặc kéo thả trực tiếp lên giao diện Web (`+ Thêm file .docx`).
- **Chạy AI & duyệt:** Bấm chạy hàng loạt (hoặc từng file), soát trích chọn/biên soạn và bấm **Duyệt & Ghi .docx** → thành phẩm lưu tại `output\`.
- **Tắt server khi nghỉ:** Nhấp đúp **`tat_server.bat`**.
- **Cập nhật phiên bản mới từ GitHub:** Nhấp đúp **`cap_nhat.bat`** hoặc bấm nút **Cập nhật** ngay trên thanh công cụ Web.
  - Mọi dữ liệu cá nhân (`input\`, `output\`, `work\`, `api_keys.txt`, `.env`, `config.local.yaml`, `tools\gemini-web-proxy\proxy*.env` và `tools\gemini-web-proxy\cookies*\`) đều được **bảo vệ tuyệt đối**, không bị ghi đè khi cập nhật.

---

## 2. Khắc phục nhanh sự cố khi cài đặt

| Sự cố | Cách xử lý |
| :--- | :--- |
| `setup.bat` báo **"CHUA GIAI NEN FILE ZIP"** | Đóng cửa sổ, chuột phải vào file `.zip` chọn **Extract All...**, sau đó mở thư mục vừa giải nén rồi mới chạy `setup.bat`. |
| Windows SmartScreen chặn chạy `.bat` | Bấm **More info** (Thông tin thêm) → **Run anyway** (Vẫn chạy). |
| Máy chưa cài Python hoặc không nhận `python` | Chạy `setup.bat` để tự cài Python 3.12 qua `winget`; nếu cài thủ công từ python.org, nhớ tick **`Add python.exe to PATH`**, rồi mở lại `setup.bat`. |
| Giao diện Web báo chưa có API key | Mở `api_keys.txt`, kiểm tra key bắt đầu bằng `AIzaSy...` (không bọc dấu ngoặc kép, không dư ký tự lạ), lưu lại và tải lại trang. |
| Lỗi Docker / Cookie hết hạn ở chế độ Proxy | Xem mục **Xử lý các lỗi thường gặp** tại [docs/GEMINI_WEB_PROXY.md](docs/GEMINI_WEB_PROXY.md). |

---

## 3. Cấu trúc thư mục dự án

```text
TomTatBienSoan\
├─ setup.bat                            # Cài đặt tự động (.venv, thư viện, chọn chế độ AI)
├─ khoi_dong.bat                        # Khởi động giao diện Web Review (http://127.0.0.1:8765)
├─ tat_server.bat                       # Tắt máy chủ Web Review
├─ cap_nhat.bat                         # Cập nhật phiên bản mới từ GitHub (bảo vệ 100% dữ liệu)
├─ tomtat.bat                           # Lối tắt dòng lệnh CLI
├─ day_cap_nhat.bat                     # (Dành cho tác giả) Kiểm tra guard/test và đẩy lên GitHub
├─ dong_goi_chia_se.bat                 # Đóng gói bản chia sẻ ZIP sạch (không kèm key/cookie/dữ liệu)
├─ config.yaml                          # Cấu hình mặc định (provider, fallback chain, ngưỡng kiểm tra...)
├─ config.local.yaml                    # (Tùy chọn, gitignored) Ghi đè cấu hình cá nhân trên từng máy
├─ config.local.gemini-web.example.yaml # Mẫu cấu hình chế độ Gemini Web Proxy đa tài khoản
├─ api_keys.txt / api_keys.example.txt  # Danh sách Gemini API keys (api_keys.txt luôn ưu tiên hơn .env)
├─ requirements.txt                     # Thư viện Python
├─ input\                               # File .docx đầu vào
├─ output\                              # File .docx đã duyệt & file ZIP tải theo ngày
├─ work\                                # Dữ liệu làm việc theo từng file (state, units, drafts, logs, learned_memory.json)
├─ tools\gemini-web-proxy\              # Thư mục DUY NHẤT cho Gemini Web Proxy (src/, extension, start_proxy.bat, khoi_dong_all.bat, proxy.env.example; proxy*.env & cookies*/ cục bộ được gitignore/updater bảo vệ)
├─ prompts\                             # Mẫu prompt Jinja2 (system, label, extract, label_extract, abstract, judge, distill_rules, styles/)
├─ scripts\                             # Công cụ xử lý bổ trợ (agent_batch.py — chạy hàng loạt Zero-API bằng Agent)
├─ src\tomtat\                          # Mã nguồn chính (llm/, pipeline/, checks/, units/, textutil/, memory/, services/, web/)
├─ tests\                               # Bộ test tự động & tests/regressions/ chia theo miền chức năng
├─ docs\                                # Kiến trúc (ARCHITECTURE.md), sổ lỗi (KNOWN_BUGS.md), hướng dẫn Proxy (GEMINI_WEB_PROXY.md) & tài liệu nghiệp vụ
└─ samples\                             # File mẫu M54629.docx
```

---

## 4. Tính năng nổi bật trên giao diện Web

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

## 5. Dòng lệnh (CLI) & Chế độ Zero-API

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
Dành cho quy trình xử lý hàng loạt trực tiếp bằng Agent (xem [.agents/skills/tomtat-batch/SKILL.md](.agents/skills/tomtat-batch/SKILL.md)):
```bat
.venv\Scripts\python.exe scripts\agent_batch.py status
.venv\Scripts\python.exe scripts\agent_batch.py list-pending
```

---

## 6. Kiểm thử & Bảo vệ chống tái diễn lỗi

Mọi thay đổi mã nguồn nên kiểm chứng bằng bộ Regression Guard và toàn bộ test suite (chi tiết bất biến xem tại [docs/KNOWN_BUGS.md](docs/KNOWN_BUGS.md) và [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

```bat
.venv\Scripts\python.exe .agents\verify_guard.py
.venv\Scripts\pytest.exe -q
```
