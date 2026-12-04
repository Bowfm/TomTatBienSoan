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

## Bước 3 — Chạy song song 2–8 tài khoản (2–8 luồng)

> [!NOTE]
> Toàn bộ mã nguồn proxy, script khởi động và extension đồng bộ cookie nằm gọn trong **một thư mục duy nhất `tools/gemini-web-proxy/`**. Khi bấm **Cập nhật** trên Web UI hoặc chạy `cap_nhat.bat`, mã nguồn và script trong `tools/gemini-web-proxy/` tự động cập nhật lên bản mới nhất, trong khi các file `proxy*.env` đã điền cookie và thư mục `cookies*/` của bạn được bảo toàn 100%, không bao giờ bị ghi đè hay xóa.

### Cách nhanh nhất — Thêm tài khoản mới ngay trên Web UI (~30 giây/tài khoản)
Mỗi tài khoản nên đăng nhập ở **1 Chrome Profile riêng** để tránh xung đột xoay vòng `__Secure-1PSIDTS`:
1. Mở Chrome Profile mới → đăng nhập [gemini.google.com](https://gemini.google.com) → cài tiện ích `tools\gemini-web-proxy\cookie-sync-extension` (từ `chrome://extensions` → **Load unpacked**) → bấm nút **`📋 Copy Cookie (để thêm TK mới)`** trên popup tiện ích *(khỏi cần mở F12 Network)*.
2. Trên giao diện Web `TomTatBienSoan` → mở **`⚙️ Cấu hình Proxy`** → bấm **`➕ Thêm tài khoản mới`**:
   - Hệ thống tự phát hiện vị trí trống tiếp theo (vd. **`TK #5 (:4985)`** → `proxy5.env`, `cookies5/`).
   - Bấm **`📋 Dán từ Clipboard`** (hoặc `Ctrl+V`) → bấm **`🚀 Tạo & Khởi động TK #N`**.
   - Hệ thống tự tạo `proxyN.env` (giữ nguyên `GEMINI_COOKIE_API_KEY`), khởi chạy container Docker `gemini-web-to-api-N` trên `127.0.0.1:498X`, xác thực danh sách model, **tự bổ sung URL vào `base_urls` và tự tăng `max_workers` trong `config.local.yaml`**.
3. Quay lại popup tiện ích Chrome (hoặc chờ chu kỳ tự động): tiện ích tự khớp đúng cổng `:4981`–`:4988` theo mã băm SHA-256 của `__Secure-1PSID` và giữ phiên tự động vĩnh viễn.
   - Nếu bạn tự khởi chạy container Docker bằng tay bên ngoài, chỉ cần bấm nút **`🔍 Quét cổng đang chạy`** ngay trong **`⚙️ Cấu hình Proxy`** để tự phát hiện mọi cổng `:4981`–`:4988` đang online rồi bấm **💾 Lưu cấu hình**.

### Cách thủ công (chỉnh file `proxyN.env` & chạy script `.bat`)
Mỗi container `gemini-web-to-api` quản lý 1 phiên Google (`GEMINI_COOKIES`), nên để chạy song song nhiều tài khoản:
1. Trong thư mục **`tools\gemini-web-proxy\`**:
   - Tài khoản #1: điền cookie vào `proxy.env`.
   - Tài khoản #2–#8: copy `proxy.env.example` thành **`proxy2.env`**..**`proxy8.env`** và điền cookie của từng tài khoản. Các file chưa tạo hoặc để trống `GEMINI_COOKIES=` sẽ tự động được `start_proxy.bat` bỏ qua gọn.
2. Chạy **`tools\gemini-web-proxy\start_proxy.bat`** (hoặc **`khoi_dong_all.bat`**): script tự khởi chạy độc lập từng container tương ứng:
   - Tài khoản #1 (`proxy.env`): `gemini-web-to-api` tại `http://127.0.0.1:4981/openai/v1` (mount `cookies/`)
   - Tài khoản #2–#8 (`proxy2.env`..`proxy8.env`): `gemini-web-to-api-2`..`gemini-web-to-api-8` tại `http://127.0.0.1:4982/openai/v1`..`http://127.0.0.1:4988/openai/v1` (mount `cookies2/`..`cookies8/`)
3. Trong `config.local.yaml` (hoặc mở **`⚙️ Cấu hình Proxy`** → bấm **`🔍 Quét cổng đang chạy`** → **💾 Lưu cấu hình**), khai báo `base_urls` và đặt `max_workers` bằng số tài khoản (tỷ lệ an toàn **1 luồng / 1 tài khoản**, giãn nhịp `min_interval_s: 12.0`–`15.0` độc lập cho từng tài khoản kèm lệch pha toàn cục `~3.3–4.0s` khi chạy chung 1 IP; trần Free Tier `max_workers: 3` của Google AI Studio trong `config.yaml` vẫn được bảo toàn riêng):
   ```yaml
   openai_compat:
     base_url: http://127.0.0.1:4981/openai/v1
     base_urls:
       - http://127.0.0.1:4981/openai/v1
       - http://127.0.0.1:4982/openai/v1
       - http://127.0.0.1:4983/openai/v1
       - http://127.0.0.1:4984/openai/v1
       - http://127.0.0.1:4985/openai/v1
     max_workers: 5
     min_interval_s: 12.0
   ```
4. Khi chạy hàng loạt, `TomTatBienSoan` đảm bảo mỗi tài khoản chỉ chạy tối đa 1 request tại cùng thời điểm (`in_flight <= 1`); nếu 1 tài khoản hết hạn cookie, rớt kết nối, bị hạ cấp model (`strict_model`) hoặc mất Thinking (`require_reasoning`), hệ thống tự cách ly tài khoản đó (hoặc chỉ cách ly riêng model chính bị lỗi) và chuyển mượt sang tài khoản/model dự phòng còn khỏe. Khi một số tài khoản chuyển sang chế độ **dự phòng** (vd. TK #3, #4 chạy `gemini-everyday-help` mức `high`) trong khi TK #1, #2 đang bận chạy model chính, bộ lập lịch đa model (`BUG-104`) tự phân phối các luồng còn lại vào tài khoản dự phòng đang rảnh (ưu tiên model chính mỗi khi rảnh lại) để **giữ trọn toàn bộ luồng song song**.
5. Bật **`🔁 Tự chạy lại file lỗi đến khi tất cả có nháp`** (`retry_until_draft: true`) kết hợp **`fallback_on_transient_errors: false`** (`BUG-106`) và **mạch ngắt nghẽn toàn pool (`BUG-117`: `model_outage_threshold: 2`, `model_outage_cooldown_s: 600`)** trong `config.local.yaml`: lỗi tạm thời đơn lẻ (1 lần) vẫn giữ nguyên model chính, nhưng hễ model chính gặp **2 lỗi nghẽn liên tiếp** trên toàn pool (`HTTP 504` treo stream, `HTTP 502` phản hồi rỗng, hoặc timeout mạng — bỏ qua `429` từng tài khoản và `refusal` bộ lọc), toàn bộ tài khoản lập tức trượt thẳng sang `fallback_models` (`gemini-everyday-help` mức `high`, 0 giây chờ oan) và tạm hạ nhiệt model chính **10 phút (`600s`)**; cứ mỗi 10 phút hệ thống thả đúng **1 lượt thăm dò** model chính trong khi các tài khoản khác vẫn chạy dự phòng (thăm dò OK sẽ khôi phục cả pool ngay, hoặc bấm nút **`🔄 Thử lại ngay`** trên thanh Proxy / hộp thoại Cấu hình Proxy).
6. **Khóa tạm tài khoản & hẹn giờ mở khóa (`BUG-110`)**: Khi một tài khoản chạm usage limit trên Google Web, bấm trực tiếp vào thẻ **`TK#1 :4981` .. `TK#8 :4988`** trên thanh trên cùng (hoặc vào mục **Trạng thái tài khoản Proxy** trong **`⚙️ Cấu hình Proxy`**) để khóa tạm tài khoản đó (chọn **Khóa tới khi tự mở** hoặc **Hẹn giờ tự động mở khóa** theo đúng mốc giờ Google Web báo, kèm nút nhanh `+1h`/`+3h`/`+5h`/`+12h`/`+24h` và ghi chú). Việc khóa chỉ áp dụng ở tầng `TomTatBienSoan` (giữ Docker & extension đồng bộ cookie chạy nền bình thường), thao tác được ngay cả khi batch đang chạy (tài khoản đang chạy dở sẽ hoàn tất nốt lượt đó rồi ngưng, số luồng tự co/giãn theo số tài khoản mở; nếu khóa hết tất cả nhưng có ít nhất 1 tài khoản hẹn giờ thì batch tự tạm nghỉ đếm ngược và tự chạy tiếp đúng giờ mở). Trạng thái khóa lưu bền vững tại `work/proxy_locked_accounts.json`.
7. **Phân vai theo từng tài khoản Proxy (`endpoint_policies`, `BUG-123`) — tối ưu chạy song song tài khoản `.edu` / Workspace cùng cụm Pro**: Bấm trực tiếp vào thẻ **`TK#N`** (hoặc dropdown vai trò trong **`⚙️ Cấu hình Proxy`**) để đổi vai trò nóng ngay cả khi batch đang chạy (lưu vào `config.local.yaml` tại `openai_compat.endpoint_policies`):
   - **Đầy đủ** (`full`, mặc định cho tài khoản Pro): chạy mọi bước và mọi model.
   - **🎓 Phụ Trích chọn** (`extract_helper`, khuyên dùng cho tài khoản `.edu` bị Google chặn `inner[49]=40` mã `1061`): bỏ qua `gemini-deeper-analysis` (0 lỗi 1061/504), ưu tiên gánh `label_extract` / `label` / `extract` / `judge` bằng `gemini-everyday-help` mức `high` khi đang rảnh — giữ **100% `abstract`** trên `gemini-deeper-analysis` (4 tài khoản Pro), tiết kiệm ~22% quota `4 Neon` và tăng tốc ~28%.
   - **🎯 Chuyên Chấm G-Eval** (`judge_only`, độc quyền cho TK `.edu`): CHỈ chạy bước `judge` (không đụng `label_extract`/`abstract`) và giữ **độc quyền** bước `judge` (`exclusive_for_allowed_steps: true`) để 100% G-Eval chạy riêng trên TK `.edu` (vd `gemini-everyday-help` mức `high` khi bật `judge.enabled: true`), tuyệt đối không tràn sang đốt quota 4 tài khoản Pro kể cả khi TK `.edu` đang bận hoặc khóa tạm.
   - **⚡ Dự phòng toàn phần** (`fallback_all`, tốc độ tối đa): bỏ qua `gemini-deeper-analysis`, tự động phụ chạy mọi bước (cả `label_extract` lẫn `abstract`) bằng `gemini-everyday-help` mức `high` khi các tài khoản Pro đang bận (~+46% tốc độ).
   - Ngoài ra, Go Proxy phát header `X-Gemini-Tool40-Rejected: 1` (và giữ nguyên cờ `toolFlag40Rejected` khi extension chỉ xoay `__Secure-1PSIDTS` cùng tài khoản) để nếu một tài khoản `.edu` chưa kịp gán vai trò vẫn không bao giờ làm mở nhầm mạch ngắt nghẽn (`model_outage`) cho các tài khoản Pro.

---

## Xử lý các lỗi thường gặp

- **`Không kết nối được tới máy chủ OpenAI-compatible`**: kiểm tra Docker Desktop và container `gemini-web-to-api` có đang chạy tại cổng `4981` không (chạy lại `tools\gemini-web-proxy\start_proxy.bat`).
- **`Cookie Gemini Web trên proxy đã hết hạn hoặc bị thu hồi (HTTP 503)`**: copy lại `Cookie` header mới từ `gemini.google.com` và cập nhật `proxy.env` (hoặc cài tiện ích tự đồng bộ bên dưới để đẩy cookie mới qua `POST /admin/cookies` không cần khởi động lại container).
- **`Model yêu cầu '...' bị Google Web hạ cấp âm thầm sang '...'`**: xảy ra khi bật `strict_model: true` và Google Web định tuyến sang model thấp hơn (do chạm hạn mức tạm thời hoặc load-shedding thoáng qua). Từ `BUG-124`, khi còn tài khoản Pro khỏe khác, lần hạ cấp đầu tiên (`1/2`) chỉ chuyển bài sang tài khoản khỏe và hạ nhiệt ngắn `30s` (không cách ly oan nếu chỉ là nhiễu 1 lượt); từ **2 lần hạ cấp liên tiếp**, tài khoản mới vào chế độ **tạm nghỉ hạ cấp leo thang (`15p → 30p → 60p`)** (vẫn chạy song song `fallback_models` khi các tài khoản Pro khác bận) và **tự động thả 1 lượt thăm dò hồi phục** về model chính khi hết thời gian nghỉ. Bạn cũng có thể bấm **`🔄 Thử lại model chính`** ngay trong thẻ **`TK#N`** hoặc **`⚙️ Cấu hình Proxy`** để thử lại tức thì.
- **`Proxy trả về 0 ký tự suy luận (Thiếu Thinking)` / file chạy bất thường chỉ 4–10 giây**: xảy ra khi Google Web vẫn giữ nguyên tên model nhưng tự tắt pha suy luận (hoặc hết phiên đăng nhập âm thầm rơi về khách ẩn danh). Bật **`🧠 Bắt buộc có Thinking (require_reasoning)`** trong **`⚙️ Cấu hình Proxy`** để chặn lưu kết quả mất Thinking.
- **`Model '...' không được proxy hỗ trợ (HTTP 400)`**: mở **`⚙️ Cấu hình Proxy`** → bấm **`🔄 Kiểm tra lại`** và chọn đúng tên model trong danh sách proxy trả về (vd. `gemini-auto`).
- **`context deadline exceeded` / `gemini stream stalled` (`bytes=224`) / `BardErrorInfo 1155: Too many requests`**:
  - Gói `bytes=224` / `bytes=262` là gói mở đầu (`186B`) + 1–2 gói heartbeat (`38B`, `[{"37":[0]}]`) mỗi ~60s khi cụm model chuyên biệt bị treo hoặc giới hạn `1155`.
  - **Cơ chế chống treo `4 Neon` (`gemini-deeper-analysis`, `BUG-121`)**: Go Proxy tự động gắn cờ giao thức web app `inner[49]=40` cho `4 Neon` (`ModelNumber=3`) và `4 Carbon` (`ModelNumber=8`) trên tài khoản đã đăng nhập để vượt qua lỗi treo khi không có BotGuard, tự đọc Thinking từ `candidates[0][37]` (`ReasoningText` đầy đủ cho `require_reasoning: true`), tự xóa hội thoại tạm bằng RPC `GzXR5e` (do `inner[49]=40` bỏ qua `inner[45]=1`), và tự phát hiện lỗi `BardErrorInfo 1061` trên tài khoản Google Workspace for Education (`.edu`) để tắt `inner[49]=40` cho riêng tài khoản đó. Lưu ý khi cập nhật mã nguồn Go Proxy, cần build lại image `gemini-web-to-api:10m` (`docker build -t gemini-web-to-api:10m tools\gemini-web-proxy\src`) và chạy lại `start_proxy.bat`.
  - Thông số khuyến nghị đã điền sẵn trong `tools/gemini-web-proxy/proxy.env.example` (`BUG-103`, `BUG-117`): `GEMINI_MAX_RETRIES=1`, `GEMINI_REQUEST_TIMEOUT_MINUTES=0`, `GEMINI_INITIAL_THINK_TIMEOUT_SECONDS=130`, `GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS=240`, `GEMINI_STREAM_IDLE_TIMEOUT_SECONDS=60`; tương ứng đặt `openai_compat.timeout_s: 0` cùng `model_outage_threshold: 2`, `model_outage_cooldown_s: 600` trong `config.local.yaml`. Khi cụm `gemini-deeper-analysis` nghẽn kéo dài, mạch ngắt tự chuyển cả pool sang `fallback_models` (`gemini-everyday-help` mức `high`) và tự thăm dò lại mỗi 10 phút.
- **`Gemini Web từ chối trả lời` (canned refusal / `0-Thinking` / `HTTP 500 canned error`)**:
  - Giữ bật **`send_system_as_user: true`** trong `config.local.yaml` (`BUG-099`, bỏ tiền tố giả `System:`/`User:` và giữ thứ tự doc-first).
  - Khi **1 tài khoản cá biệt** bị Google tạm giới hạn (soft-block trả từ chối `0-Thinking` hoặc `HTTP 500 canned error` trong ~2s dù các tài khoản khác vẫn chạy tốt), hệ thống (`BUG-119`) tự **loại cứng tài khoản đó khỏi các lượt thử lại của bài hiện tại** (đảm bảo chuyển sang tài khoản khỏe thay vì rơi ngược lại TK lỗi), và sau `2` bài khác nhau sẽ tự đưa riêng tài khoản lỗi vào trạng thái **tạm nghỉ từ chối** (`10p → 20p → 30p`, hiển thị badge vàng `⚠️ TK#N (tạm nghỉ từ chối ...)` kèm nút **`🔄 Thử lại ngay`** trong **⚙️ Cấu hình Proxy**). Hết hạ nhiệt sẽ thả đúng 1 lượt thăm dò hồi phục — nếu vẫn lỗi thì bài của người dùng lập tức chuyển sang tài khoản khỏe (không làm lỗi file). Nếu **toàn bộ cụm model** gặp bão từ chối `0-Thinking` trên nhiều bài khác nhau hoặc `BardErrorInfo [13 1211]` (`BUG-118`), mạch ngắt nghẽn toàn pool tự chuyển sang `fallback_models`.
- **Khắc phục triệt để hết hạn cookie ~2 giờ trên Chrome & khởi động 1-click trọn gói (Tự động đồng bộ qua `/admin/cookies`)**:
  - Giữ `GEMINI_COOKIE_API_KEY` và `GEMINI_REFRESH_INTERVAL=1440` như trong `proxy.env.example`.
  - Mở `chrome://extensions` trên từng Chrome Profile → bật **Chế độ dành cho nhà phát triển (Developer mode)** → bấm **Tải tiện ích đã giải nén (Load unpacked)** → chọn thư mục **`tools\gemini-web-proxy\cookie-sync-extension`** *(nếu nâng cấp từ bản cũ lên v1.2.0, bấm **Tải lại (↻)** đúng 1 lần trên từng profile để nạp `autosync.js`)*.
  - Từ đó về sau, chỉ cần nhấp đúp **`tools\gemini-web-proxy\khoi_dong_all.bat`** (hoặc bấm nút **`🌐 Đồng bộ Chrome`** ngay trên giao diện Web UI):
    1. Tự bật Docker Desktop và khởi chạy nhanh các container Proxy (`:4981`–`:4988`) mà không bị kẹt timeout khi cookie hôm qua đã hết hạn.
    2. Tự phát hiện toàn bộ Chrome Profile đang cài `cookie-sync-extension` (`Local State` + `Secure Preferences`), tự mở chúng tới URL kích hoạt cục bộ (`http://127.0.0.1:<port>/health?ttbs_autosync=1&minimize=1`).
    3. Tiện ích trong từng profile tự chạy **Làm mới DBSC + đẩy cookie** vào đúng container theo mã băm SHA-256 của `__Secure-1PSID`, rồi tự đóng tab kích hoạt thừa (nếu profile đã mở sẵn) hoặc tự **thu nhỏ cửa sổ xuống taskbar** (nếu mới mở) để tiếp tục giữ phiên ngầm mỗi 15 phút.
    4. Xác nhận toàn bộ cổng đã nạp danh sách model từ Google rồi tự mở giao diện Web `http://127.0.0.1:8765`.
  - Có thể tùy chỉnh danh sách profile thủ công hoặc tắt tự thu nhỏ trong `config.local.yaml` qua `openai_compat.chrome_sync_profiles` / `openai_compat.chrome_sync_minimize` (hoặc chạy `start_proxy.bat --skip-chrome-sync` nếu dùng cookie từ **Firefox**).
- **Tự trượt model dự phòng kèm nâng mức Thinking riêng (`reasoning_effort_by_model`, `BUG-094`)**: Có thể đặt model chính `gemini-deeper-analysis` ở `medium` và `fallback_models: [gemini-everyday-help]` kèm `reasoning_effort_by_model.gemini-everyday-help` ở `high` kết hợp `require_reasoning: true` + `strict_model: true`.
