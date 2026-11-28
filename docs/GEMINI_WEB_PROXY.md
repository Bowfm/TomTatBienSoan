# Hướng dẫn dùng TomTatBienSoan với Gemini Web Proxy (`tools/gemini-web-proxy/`)

`TomTatBienSoan` hỗ trợ chạy song song 2 nguồn AI và chuyển đổi trực tiếp không cần khởi động lại:
- **🔑 AI Studio (`gemini`) — Mặc định**: gọi Google Gemini API chính thức qua `api_keys.txt`.
- **🔌 Proxy Web (`openai_compat`)**: gọi máy chủ chuẩn OpenAI (`/v1/chat/completions`) đi kèm ngay trong thư mục duy nhất **`tools/gemini-web-proxy/`** (dựa trên [`ntthanh2603/gemini-web-to-api`](https://github.com/ntthanh2603/gemini-web-to-api) đã được vá sẵn watchdog Thinking, chống khách ẩn danh, tự xoay cookie và miễn trừ rate-limit `/admin/cookies`).

> [!WARNING]
> **Lưu ý an toàn khi dùng Gemini Web Proxy:**
> - **Không chia sẻ hoặc commit `GEMINI_COOKIES`** (chứa phiên đăng nhập Google trực tiếp). Trong repo này, `tools/gemini-web-proxy/proxy*.env` và `tools/gemini-web-proxy/cookies*/` đã được `.gitignore`, `updater.py` và `push_helper.py` **bảo vệ tuyệt đối** (không bị đẩy lên GitHub và không bị ghi đè khi bấm Cập nhật).
> - Khuyến nghị giữ `GEMINI_TEMPORARY=true` (chế độ chat ẩn danh) và `RATE_LIMIT_ENABLED=true` như mặc định trong `proxy.env.example`.
> - Giữ tỉ lệ an toàn **1 luồng / 1 tài khoản** với `min_interval_s: 12.0`–`15.0` để tránh Google Web gắn cờ truy cập tự động / CAPTCHA.

---

## Bước 1 — Khởi chạy Proxy trong `tools/gemini-web-proxy/`

### Cách 1 (Khuyên dùng — 1 click bằng script đi kèm)
1. Cài và mở [Docker Desktop for Windows](https://www.docker.com/products/docker-desktop/).
2. Mở [gemini.google.com](https://gemini.google.com) bằng tài khoản Gemini Web / Google AI Pro.
3. Lấy giá trị `Cookie` header:
   - Bấm `F12` → tab **Network**, tải lại trang và chọn 1 request `batchexecute?rpcids=otAQ7b` (hoặc `StreamGenerate`).
   - Copy toàn bộ giá trị ở dòng **`Cookie:`** trong **Request Headers**. *(Nếu URL chứa `/u/2/`, thêm dòng `GEMINI_AUTH_USER=2` vào `proxy.env`.)*
4. Mở **`tools\gemini-web-proxy\proxy.env`** *(tự động tạo sẵn từ `proxy.env.example` khi chạy `setup.bat` hoặc `start_proxy.bat`)*, dán chuỗi Cookie vừa copy vào ngay sau `GEMINI_COOKIES=` rồi lưu lại (`Ctrl + S`).
5. Nhấp đúp:
   - **`tools\gemini-web-proxy\start_proxy.bat`** để chỉ khởi động Docker Proxy (lần đầu sẽ tự build image `gemini-web-to-api:10m` từ `tools\gemini-web-proxy\src\`), **hoặc**
   - **`tools\gemini-web-proxy\khoi_dong_all.bat`** để khởi động trọn gói **Docker Desktop + Proxy + Giao diện Web (`http://127.0.0.1:8765`)**.

Kiểm tra nhanh danh sách model tài khoản của bạn đang có:
```bat
curl http://127.0.0.1:4981/openai/v1/models
```

### Cách 2 (Chạy thủ công Docker không dùng script)
Nếu muốn tự chạy một container độc lập từ image upstream:
```bash
docker run -d -p 127.0.0.1:4981:4981 \
  --env-file tools/gemini-web-proxy/proxy.env \
  -v ./tools/gemini-web-proxy/cookies:/home/appuser/.cookies \
  --name gemini-web-to-api \
  --restart unless-stopped \
  ghcr.io/ntthanh2603/gemini-web-to-api:latest
```

---

## Bước 2 — Chuyển sang chế độ Proxy trong `TomTatBienSoan`

### Cách 1: Chuyển ngay trên giao diện Web (khuyên dùng)
1. Mở giao diện duyệt (`khoi_dong.bat` hoặc `tools\gemini-web-proxy\khoi_dong_all.bat`).
2. Trên thanh trên cùng, bấm nút **`🔌 Proxy Web`** (cạnh `🔑 AI Studio`).
3. Bấm **`⚙️ Cấu hình Proxy`**:
   - Hệ thống tự gọi `GET /openai/v1/models` để kiểm tra kết nối và hiển thị danh sách **model khả dụng** của tài khoản dưới dạng nút bấm nhanh (vd. `gemini-deeper-analysis`, `gemini-everyday-help`, `gemini-auto`).
   - Bấm chọn model bạn muốn, bật **`Strict model`** (`strict_model: true`) và **`🧠 Bắt buộc có Thinking`** (`require_reasoning: true`) nếu dùng model suy luận sâu.
   - Bấm **`💾 Lưu cấu hình`** — hệ thống tự ghi vào `config.local.yaml` (không đụng `config.yaml`, không bị ghi đè khi cập nhật mã nguồn).
4. Khi muốn quay lại Google AI Studio, chỉ cần bấm **`🔑 AI Studio`**.

### Cách 2: Chỉnh file `config.local.yaml` hoặc chạy CLI
Copy file mẫu `config.local.gemini-web.example.yaml` thành `config.local.yaml` ở thư mục gốc dự án và sửa `model` theo tên thực tế.

Hoặc chạy thử tạm 1 file bằng CLI mà không sửa cấu hình:
```powershell
.venv\Scripts\python.exe -m tomtat process input\S12345.docx --provider openai_compat --workers 1
```

---

## Bước 3 — Chạy song song 2–4 tài khoản (2–4 luồng)

> [!NOTE]
> Toàn bộ mã nguồn proxy, script khởi động và extension đồng bộ cookie nằm gọn trong **một thư mục duy nhất `tools/gemini-web-proxy/`**. Khi bấm **Cập nhật** trên Web UI hoặc chạy `cap_nhat.bat`, mã nguồn và script trong `tools/gemini-web-proxy/` tự động cập nhật lên bản mới nhất, trong khi các file `proxy*.env` đã điền cookie và thư mục `cookies*/` của bạn được bảo toàn 100%, không bao giờ bị ghi đè hay xóa.

Mỗi container `gemini-web-to-api` quản lý 1 phiên Google (`GEMINI_COOKIES`), nên để chạy song song nhiều tài khoản:
1. Trong thư mục **`tools\gemini-web-proxy\`**:
   - Tài khoản #1: điền cookie vào `proxy.env`.
   - Tài khoản #2–#4: copy `proxy.env.example` thành **`proxy2.env`**, **`proxy3.env`**, **`proxy4.env`** và điền cookie của từng tài khoản (mỗi tài khoản nên đăng nhập ở **1 Chrome Profile riêng** để tránh xung đột xoay vòng `__Secure-1PSIDTS`). Các file chưa tạo hoặc để trống `GEMINI_COOKIES=` sẽ tự động được `start_proxy.bat` bỏ qua gọn.
2. Chạy **`tools\gemini-web-proxy\start_proxy.bat`** (hoặc **`khoi_dong_all.bat`**): script tự khởi chạy độc lập từng container tương ứng:
   - Tài khoản #1 (`proxy.env`): `gemini-web-to-api` tại `http://127.0.0.1:4981/openai/v1` (mount `cookies/`)
   - Tài khoản #2 (`proxy2.env`): `gemini-web-to-api-2` tại `http://127.0.0.1:4982/openai/v1` (mount `cookies2/`)
   - Tài khoản #3 (`proxy3.env`): `gemini-web-to-api-3` tại `http://127.0.0.1:4983/openai/v1` (mount `cookies3/`)
   - Tài khoản #4 (`proxy4.env`): `gemini-web-to-api-4` tại `http://127.0.0.1:4984/openai/v1` (mount `cookies4/`)
3. Trong `config.local.yaml` (hoặc mở **`⚙️ Cấu hình Proxy`** trên Web UI và dán mỗi URL trên 1 dòng), khai báo `base_urls` và đặt `max_workers` bằng số tài khoản (tỷ lệ an toàn **1 luồng / 1 tài khoản**, giãn nhịp `min_interval_s: 12.0`–`15.0` độc lập cho từng tài khoản kèm lệch pha toàn cục `~3.3–4.0s` khi chạy chung 1 IP; trần Free Tier `max_workers: 3` của Google AI Studio trong `config.yaml` vẫn được bảo toàn riêng):
   ```yaml
   openai_compat:
     base_url: http://127.0.0.1:4981/openai/v1
     base_urls:
       - http://127.0.0.1:4981/openai/v1
       - http://127.0.0.1:4982/openai/v1
       - http://127.0.0.1:4983/openai/v1
       - http://127.0.0.1:4984/openai/v1
     max_workers: 4
     min_interval_s: 12.0
   ```
4. Khi chạy hàng loạt, `TomTatBienSoan` đảm bảo mỗi tài khoản chỉ chạy tối đa 1 request tại cùng thời điểm (`in_flight <= 1`); nếu 1 tài khoản hết hạn cookie, rớt kết nối, bị hạ cấp model (`strict_model`) hoặc mất Thinking (`require_reasoning`), hệ thống tự cách ly tài khoản đó (hoặc chỉ cách ly riêng model chính bị lỗi) và chuyển mượt sang tài khoản/model dự phòng còn khỏe. Khi một số tài khoản chuyển sang chế độ **dự phòng** (vd. TK #3, #4 chạy `gemini-everyday-help` mức `high`) trong khi TK #1, #2 đang bận chạy model chính, bộ lập lịch đa model (`BUG-104`) tự phân phối các luồng còn lại vào tài khoản dự phòng đang rảnh (ưu tiên model chính mỗi khi rảnh lại) để **giữ trọn 4/4 luồng song song**.
5. Bật **`🔁 Tự chạy lại file lỗi đến khi tất cả có nháp`** (`retry_until_draft: true`) kết hợp **`fallback_on_transient_errors: false`** (`BUG-106`) trong `config.local.yaml` để các lỗi tạm thời (HTTP 504 treo stream, timeout, 502 rỗng...) tự chạy bù bằng đúng model chính ở vòng sau thay vì tụt sớm sang `fallback_models` (`fallback_models` vẫn tự kích hoạt ngay khi tài khoản thực sự bị hạ cấp, mất Thinking hoặc không hỗ trợ model).
6. **Khóa tạm tài khoản & hẹn giờ mở khóa (`BUG-110`)**: Khi một tài khoản chạm usage limit trên Google Web, bấm trực tiếp vào thẻ **`TK#1 :4981` .. `TK#4 :4984`** trên thanh trên cùng (hoặc vào mục **Trạng thái tài khoản Proxy** trong **`⚙️ Cấu hình Proxy`**) để khóa tạm tài khoản đó (chọn **Khóa tới khi tự mở** hoặc **Hẹn giờ tự động mở khóa** theo đúng mốc giờ Google Web báo, kèm nút nhanh `+1h`/`+3h`/`+5h`/`+12h`/`+24h` và ghi chú). Việc khóa chỉ áp dụng ở tầng `TomTatBienSoan` (giữ Docker & extension đồng bộ cookie chạy nền bình thường), thao tác được ngay cả khi batch đang chạy (tài khoản đang chạy dở sẽ hoàn tất nốt lượt đó rồi ngưng, số luồng tự co/giãn theo số tài khoản mở; nếu khóa hết tất cả nhưng có ít nhất 1 tài khoản hẹn giờ thì batch tự tạm nghỉ đếm ngược và tự chạy tiếp đúng giờ mở). Trạng thái khóa lưu bền vững tại `work/proxy_locked_accounts.json`.

---

## Xử lý các lỗi thường gặp

- **`Không kết nối được tới máy chủ OpenAI-compatible`**: kiểm tra Docker Desktop và container `gemini-web-to-api` có đang chạy tại cổng `4981` không (chạy lại `tools\gemini-web-proxy\start_proxy.bat`).
- **`Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi (HTTP 503)`**: copy lại `Cookie` header mới từ `gemini.google.com` và cập nhật `proxy.env` (hoặc cài tiện ích tự đồng bộ bên dưới để đẩy cookie mới qua `POST /admin/cookies` không cần khởi động lại container).
- **`Model yêu cầu '...' bị Google Web hạ cấp âm thầm sang '...'`**: xảy ra khi bật `strict_model: true` và tài khoản đã chạm hạn mức tạm thời của model Pro trên Gemini Web. Bạn có thể đợi hạn mức hồi, cấu hình `fallback_models` + `reasoning_effort_by_model`, chuyển tạm về **`🔑 AI Studio`**, hoặc tắt `Strict model`.
- **`Proxy trả về 0 ký tự suy luận (Thiếu Thinking)` / file chạy bất thường chỉ 4–10 giây**: xảy ra khi Google Web vẫn giữ nguyên tên model nhưng tự tắt pha suy luận (hoặc hết phiên đăng nhập âm thầm rơi về khách ẩn danh). Bật **`🧠 Bắt buộc có Thinking (require_reasoning)`** trong **`⚙️ Cấu hình Proxy`** để chặn lưu kết quả mất Thinking.
- **`Model '...' không được proxy hỗ trợ (HTTP 400)`**: mở **`⚙️ Cấu hình Proxy`** → bấm **`🔄 Kiểm tra lại`** và chọn đúng tên model trong danh sách proxy trả về (vd. `gemini-auto`).
- **`context deadline exceeded` / `gemini stream stalled` (`bytes=224`) / `BardErrorInfo 1155: Too many requests`**:
  - Gói `bytes=224` là gói mở đầu (`186B`) + 1 gói heartbeat (`38B`, `[{"37":[0]}]`) ở mốc `60s` khi cụm model chuyên biệt trên Google Web đang bị nghẽn hoặc giới hạn `1155`.
  - Thông số khuyến nghị đã điền sẵn trong `tools/gemini-web-proxy/proxy.env.example` (`BUG-103`): `GEMINI_MAX_RETRIES=2`, `GEMINI_REQUEST_TIMEOUT_MINUTES=0`, `GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=70`, `GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=240`, `GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=60`; tương ứng đặt `openai_compat.timeout_s: 0` trong `config.local.yaml`. Nếu cụm `gemini-deeper-analysis` nghẽn kéo dài, có thể chuyển sang `gemini-auto` + `reasoning_effort: high`.
- **`Gemini Web từ chối trả lời` (canned refusal)**: giữ bật **`send_system_as_user: true`** trong `config.local.yaml` (`BUG-099`, bỏ tiền tố giả `System:`/`User:` và giữ thứ tự doc-first).
- **Khắc phục triệt để hết hạn cookie ~2 giờ trên Chrome (Tự động đồng bộ qua `/admin/cookies`)**:
  - Giữ `GEMINI_COOKIE_API_KEY` và `GEMINI_REFRESH_INTERVAL=1440` như trong `proxy.env.example`.
  - Mở `chrome://extensions` trên từng Chrome Profile → bật **Chế độ dành cho nhà phát triển (Developer mode)** → bấm **Tải tiện ích đã giải nén (Load unpacked)** → chọn thư mục **`tools\gemini-web-proxy\cookie-sync-extension`**.
  - Extension tự khớp đúng tài khoản theo mã băm SHA-256 của `__Secure-1PSID` (`:4981`–`:4984`), tự kích hoạt DBSC của Chrome mỗi 15 phút và tự đẩy cookie mới sang `/admin/cookies` khi Chrome xoay phiên (không cần copy tay hay khởi động lại Docker). Hoặc dùng cookie đăng nhập từ **Firefox** (không bị DBSC của Chrome).
- **Tự trượt model dự phòng kèm nâng mức Thinking riêng (`reasoning_effort_by_model`, `BUG-094`)**: Có thể đặt model chính `gemini-deeper-analysis` ở `medium` và `fallback_models: [gemini-everyday-help]` kèm `reasoning_effort_by_model.gemini-everyday-help` ở `high` kết hợp `require_reasoning: true` + `strict_model: true`.
