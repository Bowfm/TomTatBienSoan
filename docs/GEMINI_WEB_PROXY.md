# Hướng dẫn dùng TomTatBienSoan với `gemini-web-to-api` (Proxy chuẩn OpenAI)

`TomTatBienSoan` hỗ trợ chạy song song 2 nguồn AI và chuyển đổi trực tiếp không cần khởi động lại:
- **🔑 AI Studio (`gemini`) — Mặc định**: gọi Google Gemini API chính thức qua `api_keys.txt`.
- **🔌 Proxy Web (`openai_compat`)**: gọi máy chủ chuẩn OpenAI (`/v1/chat/completions`), tương thích trực tiếp với [`ntthanh2603/gemini-web-to-api`](https://github.com/ntthanh2603/gemini-web-to-api) (tận dụng hạn mức tài khoản Gemini Web / Google AI Pro) hoặc các dịch vụ OpenAI-compatible khác.

> [!WARNING]
> **Lưu ý an toàn khi dùng `gemini-web-to-api`**:
> - Không chia sẻ hoặc commit `GEMINI_COOKIES` (chứa phiên đăng nhập Google trực tiếp).
> - Khuyến nghị bật `GEMINI_TEMPORARY=true` (chế độ chat ẩn danh) và `RATE_LIMIT_ENABLED=true` trên container/server `gemini-web-to-api`.
> - Trong `TomTatBienSoan`, giữ `max_workers: 1` và `min_interval_s: 12.0` (~5 req/phút) để tránh Google Web gắn cờ truy cập tự động / CAPTCHA.

---

## Bước 1 — Chạy `gemini-web-to-api` cục bộ

### Cách A: Docker (nhanh nhất)
1. Mở [gemini.google.com](https://gemini.google.com) bằng tài khoản Gemini Web / Google AI Pro.
2. Bấm `F12` → tab **Network**, tải lại trang và chọn 1 request `batchexecute?rpcids=otAQ7b`.
3. Copy toàn bộ giá trị header `Cookie` của request đó. Nếu URL chứa `/u/2/`, ghi nhận `GEMINI_AUTH_USER=2` (bỏ trống nếu không có `/u/<số>/`).
4. Chạy container với bộ cờ an toàn:

```bash
docker run -d -p 4981:4981 \
  -e GEMINI_COOKIES="DÁN_TOÀN_BỘ_COOKIE_HEADER_VÀO_ĐÂY" \
  -e GEMINI_AUTH_USER="" \
  -e GEMINI_REFRESH_INTERVAL=1440 \
  -e GEMINI_MAX_RETRIES=2 \
  -e GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=120 \
  -e GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=45 \
  -e GEMINI_TEMPORARY=true \
  -e APP_ENV=production \
  -e RATE_LIMIT_ENABLED=true \
  -e RATE_LIMIT_WINDOW_MS=60000 \
  -e RATE_LIMIT_MAX_REQUESTS=6 \
  -v ./cookies:/home/appuser/.cookies \
  --name gemini-web-to-api \
  --restart unless-stopped \
  ghcr.io/ntthanh2603/gemini-web-to-api:latest
```

### Cách B: Chạy trực tiếp bằng Go
Clone `https://github.com/ntthanh2603/gemini-web-to-api`, cấu hình `.env` tương tự trên và chạy `go run cmd/server/main.go`.

Kiểm tra nhanh danh sách model tài khoản của bạn đang có:
```bash
curl http://127.0.0.1:4981/openai/v1/models
```

---

## Bước 2 — Chuyển sang chế độ Proxy trong `TomTatBienSoan`

### Cách 1: Chuyển ngay trên giao diện Web (khuyên dùng)
1. Mở giao diện duyệt (`khoi_dong.bat` hoặc `tomtat review`).
2. Trên thanh trên cùng, bấm nút **`🔌 Proxy Web`** (cạnh `🔑 AI Studio`).
3. Bấm **`⚙️ Cấu hình Proxy`**:
   - Hệ thống tự gọi `GET /openai/v1/models` để kiểm tra kết nối và hiển thị danh sách **model khả dụng** của tài khoản Google AI Pro dưới dạng nút bấm nhanh (vd. `gemini-4-neon`, `gemini-3.1-pro`, `gemini-pro`, `gemini-auto`).
   - Bấm chọn đúng model mạnh bạn muốn khóa cứng, giữ bật **`Strict model`** (`strict_model: true`) để từ chối phản hồi nếu Google Web tự hạ cấp xuống Flash/Lite.
   - Bấm **`💾 Lưu cấu hình`** — hệ thống tự ghi vào `config.local.yaml` (không đụng `config.yaml`, không bị ghi đè khi cập nhật mã nguồn).
4. Khi muốn quay lại Google AI Studio, chỉ cần bấm **`🔑 AI Studio`**.

### Cách 2: Chỉnh file `config.local.yaml` hoặc chạy CLI
Copy file mẫu `config.local.gemini-web.example.yaml` thành `config.local.yaml` ở thư mục gốc dự án và sửa `model` theo tên thực tế.

Hoặc chạy thử tạm 1 file bằng CLI mà không sửa cấu hình:
```powershell
.venv\Scripts\python.exe -m tomtat process input\S12345.docx --provider openai_compat --workers 1
```

---

## Chạy song song 2–4 tài khoản (2–4 luồng)

> [!NOTE]
> Khi cập nhật công cụ từ GitHub (nút **Cập nhật** trên Web UI, `cap_nhat.bat`) hoặc cài mới qua `setup.bat`, hệ thống tự động tạo và cập nhật thư mục `work/gemini-web-proxy/` (mã nguồn proxy đã vá, `start_proxy.bat`, `khoi_dong_all.bat`, tiện ích `cookie-sync-extension/` và 4 file mẫu `proxy.env`..`proxy4.env` để trống `GEMINI_COOKIES=`). Ở các lần cập nhật tiếp theo, các file `proxy*.env` bạn đã điền cookie và thư mục `cookies*/` được bảo toàn 100%, không bao giờ bị ghi đè.

Mỗi container `gemini-web-to-api` chỉ quản lý 1 phiên Google (`GEMINI_COOKIES`), nên để chạy song song nhiều tài khoản:
1. Trong thư mục `work/gemini-web-proxy/`, điền cookie tài khoản chính vào dòng `GEMINI_COOKIES=` của `proxy.env`; nếu chạy thêm tài khoản 2–4, điền tiếp vào `proxy2.env`, `proxy3.env`, `proxy4.env` (các file để trống `GEMINI_COOKIES=` sẽ tự động được `start_proxy.bat` bỏ qua gọn; mỗi tài khoản nên lấy từ **Profile Chrome riêng** để tránh xung đột xoay vòng `__Secure-1PSIDTS`).
2. Chạy `work\gemini-web-proxy\start_proxy.bat`: script tự động khởi chạy độc lập từng container tương ứng:
   - Tài khoản #1: `gemini-web-to-api` tại `http://127.0.0.1:4981/openai/v1` (mount `cookies/`)
   - Tài khoản #2 (nếu có `proxy2.env`): `gemini-web-to-api-2` tại `http://127.0.0.1:4982/openai/v1` (mount `cookies2/`)
   - Tài khoản #3 (nếu có `proxy3.env`): `gemini-web-to-api-3` tại `http://127.0.0.1:4983/openai/v1` (mount `cookies3/`)
   - Tài khoản #4 (nếu có `proxy4.env`): `gemini-web-to-api-4` tại `http://127.0.0.1:4984/openai/v1` (mount `cookies4/`)
3. Trong `config.local.yaml` (hoặc mở **`⚙️ Cấu hình Proxy`** trên Web UI và dán mỗi URL trên 1 dòng), khai báo `base_urls` và nâng `max_workers` bằng số tài khoản (tỷ lệ an toàn **1 luồng / 1 tài khoản**, giãn nhịp `min_interval_s: 12.0`–`15.0` độc lập cho từng tài khoản kèm lệch pha toàn cục `~3.3–4.0s` khi chạy chung 1 IP; trần Free Tier `max_workers: 3` của Google AI Studio trong `config.yaml` vẫn được bảo toàn riêng):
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
4. Khi chạy hàng loạt, `TomTatBienSoan` đảm bảo mỗi tài khoản chỉ chạy tối đa 1 request tại cùng thời điểm (`in_flight <= 1`); nếu 1 tài khoản bị hết hạn cookie, rớt kết nối, bị hạ cấp model (`strict_model`) hoặc mất Thinking (`require_reasoning`), hệ thống tự cách ly tài khoản đó (hoặc chỉ cách ly riêng model chính bị lỗi) và chuyển mượt sang tài khoản/model dự phòng còn khỏe. Đặc biệt, khi một số tài khoản chuyển sang chế độ **dự phòng** (ví dụ TK #3, #4 bị hạ cấp `gemini-deeper-analysis` nhưng vẫn khỏe ở `gemini-everyday-help` mức `high`) trong khi các tài khoản model chính (`#1`, `#2`) đang bận chạy, bộ lập lịch đa model (`BUG-104`) tự động phân phối ngay các luồng còn lại vào tài khoản dự phòng đang rảnh (ưu tiên tài khoản model chính mỗi khi rảnh lại) để **giữ trọn 4/4 luồng song song**, không bị tụt xuống 2 luồng. Chỉ dừng batch khi tất cả tài khoản đều không còn model nào khả dụng.
5. Bật **`🔁 Tự chạy lại file lỗi đến khi tất cả có nháp`** (`retry_until_draft: true` trong `config.local.yaml` hoặc trong **`⚙️ Cấu hình Proxy`**) để mọi file gặp lỗi tạm thời (treo stream, timeout, phản hồi rỗng, lỗi JSON...) tự động chạy bù nhiều vòng (kế thừa bước `label_extract` đã xong, nghỉ giãn nhịp thích ứng `15s–60s` nếu cả vòng chưa có bài nào xong) cho tới khi toàn bộ file hợp lệ đều đã sinh xong bản nháp (không tự chạy lại các file đã có bản nháp nhưng còn lỗi cơ học để bạn tự xem hoặc chạy lại sau). Nên kết hợp thêm **`fallback_on_transient_errors: false`** (`BUG-106`) trong `config.local.yaml` để các lỗi tạm thời (HTTP 504 treo stream, timeout, 502 rỗng...) không làm tụt chất lượng sang `fallback_models` trên tài khoản vẫn khỏe model chính, mà để `retry_until_draft` tự thử lại bằng chính model chính ở vòng sau (`fallback_models` vẫn tự kích hoạt ngay khi tài khoản thực sự bị hạ cấp, mất Thinking hoặc không hỗ trợ model).

---

## Xử lý các lỗi thường gặp

- **`Không kết nối được tới máy chủ OpenAI-compatible`**: kiểm tra container/tiến trình `gemini-web-to-api` có đang lắng nghe tại cổng `4981` không.
- **`Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi (HTTP 503)`**: copy lại `Cookie` header mới từ `gemini.google.com` và cập nhật `GEMINI_COOKIES` (hoặc cấu hình `GEMINI_COOKIE_API_KEY` để đẩy cookie mới qua `POST /admin/cookies` không cần khởi động lại container).
- **`Model yêu cầu '...' bị Google Web hạ cấp âm thầm sang '...'`**: xảy ra khi bật `strict_model: true` và tài khoản đã chạm hạn mức tạm thời của model Pro trên Gemini Web. Bạn có thể đợi hạn mức hồi, chuyển tạm về **`🔑 AI Studio`**, hoặc tắt `Strict model` nếu chấp nhận model hạ cấp.
- **`Proxy trả về 0 ký tự suy luận (Thiếu Thinking)` / file chạy bất thường chỉ 4–10 giây**: xảy ra khi Google Web vẫn giữ nguyên tên model (`gemini-deeper-analysis`) nhưng tự tắt pha suy luận (hoặc định tuyến ngầm sang nhánh Fast) khi tài khoản chạm ngưỡng Thinking / tải cao. `TomTatBienSoan` luôn gắn cảnh báo rõ trên file và trong **📋 Xem log AI** (kể cả log cũ). Để **chặn lưu kết quả mất Thinking và tự dừng đợt chạy hàng loạt ngay lập tức**, hãy mở **`⚙️ Cấu hình Proxy`** và tick **`🧠 Bắt buộc có Thinking (require_reasoning)`**, đồng thời hạ **`max_workers: 1`** và tăng giãn nhịp (`min_interval_s: 15–20s`). Lưu ý: không thể ép cứng `gemini.google.com` bật Thinking 100% ở phía ứng dụng khi tài khoản Web đã chạm ngưỡng; khi bị chặn liên tục, hãy đợi hạn mức Thinking hồi lại, đổi sang cookie tài khoản Google AI Pro khác, hoặc chuyển tạm sang **`🔑 AI Studio`** (nơi API chính thức hỗ trợ tham số `thinking_level` trực tiếp).
- **`Model '...' không được proxy hỗ trợ (HTTP 400)`**: mở **`⚙️ Cấu hình Proxy`** → bấm **`🔄 Kiểm tra lại`** và chọn đúng tên model trong danh sách proxy trả về (nếu tài khoản thuộc nhóm Auto picker của Gemini Web, hãy chọn `gemini-auto`).
- **`context deadline exceeded` / `gemini stream stalled` (`bytes=224`) / `BardErrorInfo 1155: Too many requests`**:
  - Gói `bytes=224` là gói mở đầu (`186B`) + 1 gói heartbeat giữ kết nối (`38B`, `[{"37":[0]}]`) ở mốc `60s` khi cụm model chuyên biệt (`gemini-deeper-analysis` / `4 Neon` hoặc `gemini-everyday-help` / `4 Hydrogen`) trên Google Web đang bị nghẽn hoặc áp giới hạn `1155: Too many requests. Try again later.`.
  - **Giải pháp đã kiểm chứng ổn định**:
    1. Dùng image proxy cục bộ đã cập nhật upstream `v1.3.13+` (đổi `requestID`/`_reqid` mới ở mỗi lượt retry như nút Redo, cập nhật sống `Set-Cookie` sau từng lượt trả lời, và trả thẳng HTTP `429` cho mã `1155` thay vì spam retry sau `1s`).
    2. Khi `gemini-deeper-analysis` (`4 Neon`) bị Google Web treo `bytes=224` liên tục, hãy chuyển `model` trong `config.local.yaml` (hoặc **`⚙️ Cấu hình Proxy`**) sang **`gemini-auto`** kèm `reasoning_effort: high` cho `label_extract`/`extract`/`abstract`, `fallback_models: [gemini-code-complex-work]`, `strict_model: false`, `require_reasoning: false`, `min_interval_s: 10.0`. `gemini-auto` tự định tuyến tới cụm còn tải khỏe của Google Web (nhanh `10–55s`/file và vẫn chạy pha Thinking sâu cho bước biên soạn).
    3. `TomTatBienSoan` tự đặt cooldown riêng trên từng endpoint khi gặp HTTP `429` / `1155` và chuyển nhanh sang tài khoản còn rảnh; mặc định `deadline_breaker_threshold: 0` (`BUG-089`) kết hợp `retry_until_draft: true` (`BUG-090`) để batch chạy hết danh sách.
  - Thông số khuyến nghị trên `proxy.env`–`proxy4.env` (chế độ **không đặt trần cứng tổng thời gian, chỉ hủy khi thực sự im bặt không có tiến triển mới** — `BUG-103`): `GEMINI_MAX_RETRIES=2`, `GEMINI_REQUEST_TIMEOUT_MINUTES=0` (cho phép các lượt đang suy nghĩ thật chạy tới 700–850s+ mà không bị cắt ngang), `GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=70` (cắt nhanh khi `bytes=224, labels=0`), `GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=240` (4 phút im bặt hoàn toàn — không có label mới và không có cập nhật suy nghĩ `candidates[0][37]` mới, bỏ qua heartbeat 38B — cắt các ca đóng băng sớm sau 1–2 label thay vì chờ tới trần `900s` của Google), `GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=60` (cắt nếu stream im bặt 60s sau khi bắt đầu trả lời); tương ứng đặt `openai_compat.timeout_s: 0` trong `config.local.yaml` (chờ tới xong, vẫn hủy tức thì bằng nút `⏹ Dừng`). Ngoài ra Proxy tự từ chối phản hồi rỗng (`HTTP 502` thay vì `HTTP 200` rỗng) để kích hoạt Redo, còn `OpenAICompatClient` tự cứu các phản hồi JSON bị Google nối sau bản nháp cắt cụt ở đầu chuỗi.
- **`Gemini Web từ chối trả lời` (canned refusal: *"Tôi không thể giúp bạn việc đó..."*, *"Yêu cầu của bạn nằm ngoài khả năng tôi được lập trình. Tôi chỉ có thể tạo văn bản."*, *"Tôi không được lập trình để làm điều đó."*)**: đây là phản hồi từ chối mẫu do bộ lọc an toàn/chính sách/bản quyền (recitation) hoặc ngắt suy luận nội bộ đóng cứng phía máy chủ `gemini.google.com` chèn đè lên câu trả lời (thỉnh thoảng bắt nhầm cả văn bản bình thường hoặc xuất hiện sau khi nhánh Thinking bị treo lâu). Để giảm tối đa tình trạng này trên Gemini Web Proxy, hãy bật **`send_system_as_user: true`** trong `config.local.yaml` kết hợp bản vá `BuildPromptFromMessages` (bỏ tiền tố giả `System:`/`User:`, đưa văn bản gốc lên đầu và `system.md` + JSON Schema xuống cuối — giống hệt gửi trực tiếp trên trình duyệt Web mà vẫn giữ nguyên 100% quy tắc biên soạn). `TomTatBienSoan` vẫn tự động nhận diện riêng lỗi này, hiển thị rõ nội dung từ chối trong Nhật ký và gửi lại với khung biên tập trung lập (giữ nguyên `reasoning_effort` để bảo toàn chất lượng).
- **Mất hoàn toàn Thinking (`0%` suy luận, trả lời trong `4–8s`) do hết phiên đăng nhập âm thầm (`BUG-093`)**: Khi cookie bị Google đăng xuất/thu hồi (hoặc trên Chrome mới bật DBSC — `__Secure-1PSIDRTS` khóa vào phần cứng TPM khiến `RotateCookies` trong Docker không gia hạn được `__Secure-1PSIDTS` quá ~2 giờ), `StreamGenerate` của Gemini Web **không trả HTTP 401/403** mà âm thầm chuyển sang chế độ **khách ẩn danh** (Fast mode, không có Thinking). Bản vá cục bộ (`gemini-web-to-api:10m`) tự xác minh lại phiên đăng nhập ngay khi lượt `medium`/`high` trả về `0` ký tự suy luận — nếu phiên đã bị đăng xuất sẽ lập tức trả HTTP `503` (`SessionExpiredError`) để `TomTatBienSoan` dừng/báo thay cookie mới thay vì chạy mù cả batch.
  - **Khắc phục triệt để hết hạn ~2 giờ trên Chrome (Tự động đồng bộ qua `/admin/cookies`)**: Bật `GEMINI_COOKIE_API_KEY` trong `proxy.env`..`proxy4.env` (giữ `GEMINI_REFRESH_INTERVAL=1440`) và cài tiện ích cục bộ `work/gemini-web-proxy/cookie-sync-extension` vào từng profile Chrome (`chrome://extensions` → bật **Chế độ dành cho nhà phát triển** → **Tải tiện ích đã giải nén**). Extension tự khớp đúng tài khoản theo mã băm SHA-256 của `__Secure-1PSID` (`:4981`–`:4984`), tự kích hoạt DBSC của Chrome mỗi 15 phút và tự đẩy cookie mới sang `/admin/cookies` khi Chrome xoay phiên (không cần copy tay hay khởi động lại Docker). Hoặc dùng cookie đăng nhập từ **Firefox** (không bị DBSC của Chrome).
- **Tự trượt model dự phòng kèm nâng mức Thinking riêng (`reasoning_effort_by_model`, `BUG-094`)**: Có thể cấu hình model chính `gemini-deeper-analysis` ở `medium` cho cả 2 bước (`label_extract`/`extract` & `abstract`) và `fallback_models: [gemini-everyday-help]` kèm `reasoning_effort_by_model.gemini-everyday-help` ở `high` cho cả 2 bước, kết hợp `require_reasoning: true` + `strict_model: true`. Khi `gemini-deeper-analysis` chạm trần Thinking (`0` ký tự suy luận) hoặc bị hạ cấp âm thầm, hệ thống tự cách ly riêng model chính trên tài khoản đó và chuyển sang `gemini-everyday-help` mức `high` cho các bước và file tiếp theo (chỉ dừng đợt chạy khi cả model dự phòng cũng hết Thinking hoặc hết phiên cookie).
