## VĂN BẢN ĐÁNH SỐ
{{ units_listing }}

## CÂU TRUY VẤN (QUERY)
{{ query if query else "(Không có câu truy vấn)" }}

---

# NHIỆM VỤ: BƯỚC 2 - TRÍCH CHỌN NỘI DUNG QUAN TRỌNG

Hãy chọn các đơn vị câu/đề mục quan trọng nhất từ (các) văn bản gốc đã được đánh số `[id]` ở trên để tạo bản tóm tắt trích chọn.

## QUY TẮC BẮT BUỘC
1. **CHỌN ĐƠN VỊ (`ids`) VÀ TRÍCH LỌC PHẦN Ý CHÍNH TRONG CÂU (`excerpts`, TÙY CHỌN):**
   - Luôn trả về danh sách `ids` hợp lệ (theo thứ tự tăng dần) trong `selections` của từng văn bản `doc`.
   - **Không nhất thiết phải chọn cả câu:**
     - Nếu cả câu đều là ý chính và chọn trọn câu là hợp lý: chỉ cần đưa `id` vào `ids` (KHÔNG cần ghi vào `excerpts`), hệ thống sẽ tự động ghép nguyên văn cả câu theo đúng thứ tự gốc.
     - Nếu một câu có những phần **không phải ý chính** (vế dẫn dắt dài dòng, bình luận phụ, ví dụ minh họa thừa, chú thích rườm rà ở đầu/giữa/cuối câu): vẫn đưa `id` vào `ids`, đồng thời thêm mục vào `excerpts` dạng `{"id": <số>, "spans": ["đoạn ý chính nguyên văn 1", ...]}` để **chỉ giữ những phần là ý chính** (giữ đúng thứ tự gốc). Khi cắt bỏ vế phụ cuối của một câu trần thuật hoàn chỉnh (câu gốc kết thúc bằng `.`/`!`/`?`, không phải tiêu đề), hãy kèm dấu kết câu cuối cùng vào `spans` (ví dụ `["Tuy nhiên, ..., tinh thần chiến đấu suy sụp", "."]`) để không bị mất dấu chấm giữa hai câu (hệ thống tự ghép sát không thừa dấu cách).
     - **Bắt buộc nguyên văn 100% cho `spans`:** mỗi chuỗi trong `spans` phải chép chính xác từng ký tự từ đơn vị `[id]` (không tự sửa chính tả, không diễn đạt lại, không thêm từ nối, không cắt cụt giữa từ).
2. **NGÂN SÁCH SỐ TỪ:**
   - Tổng số từ văn bản gốc: **{{ budget.total_words }} từ**.
   - Giới hạn bắt buộc (10% - 50%): từ **{{ budget.extract_min }}** đến **{{ budget.extract_max }} từ**.
   - **Khoảng mục tiêu an toàn ({{ budget.target_low_pct }}% - {{ budget.target_high_pct }}%): từ {{ budget.extract_target_low }} đến {{ budget.extract_target_high }} từ (lý tưởng khoảng {{ budget.extract_target_mid }} từ ~ {{ budget.target_mid_pct }}%).**
   - Hãy cộng nhẩm số từ ghi trong ngoặc `(... từ)` của các đơn vị chọn trọn câu và số từ thực tế của các phần `spans` (nếu dùng `excerpts`) để tổng số từ nằm gọn trong khoảng **{{ budget.extract_target_low }} - {{ budget.extract_target_high }} từ**.
3. **CÁCH CHỌN NỘI DUNG:**
   {% if query %}
   - **Có câu truy vấn (query):** Ưu tiên chọn các câu/vế/đề mục trả lời hoặc liên quan trực tiếp đến truy vấn trước, sau đó chọn thêm các phần ý chính quan trọng nhất của văn bản cho đến khi đạt khoảng số từ mục tiêu.
   {% else %}
   - **Không có câu truy vấn:** Chọn các câu/vế nêu luận đề, sự kiện chính, số liệu chính, đề mục chính có ý nghĩa bao quát nhất.
   {% endif %}
   - Lược bỏ các câu hoặc các phần trong câu mang tính dẫn dắt rườm rà, ý lặp lại, ý nhấn mạnh phụ, câu cảm thán vụn vặt, ví dụ minh họa dài, chú giải, hashtag; đồng thời **bỏ qua mọi nhiễu OCR/sách in** — gồm cả số trang lẻ đứng riêng (`117`, `119`), **số trang đứng lẻ đầu câu** (`87 Trải qua...`, `85 Chúng có thể...`), dòng chú thích cuối trang bị cắt cụt, **số trang/số chú thích dính liền vào từ hoặc dấu chấm ở giữa/cuối câu** (`đã69 họp`, `chỉ đạo71 tác chiến`, `địch1.`, `2013.79`) và **tiêu đề đầu trang sách in chen giữa/cuối câu** (cả dạng IN HOA dính liền như `công tácKỶ YẾU HỘI THẢO...`, `trongTĂNG CƯỜNG CÔNG TÁC...`, lẫn dạng `Chương 2: NGHIÊN CỨU NHỮNG VẤN ĐỀ LÝ LUẬN...` dính chữ thường `sựChương 2: ...` hoặc đứng sau khoảng trắng/dấu câu). Khi câu ý chính bị dính nhiễu OCR ở đầu/giữa/cuối câu, **HÃY DÙNG `excerpts`** tách `spans` nguyên văn loại bỏ phần nhiễu (ví dụ `"87 Trải qua ... đại đội địch1."` → `["Trải qua ... đại đội địch", "."]` để giữ trọn dấu chấm cuối câu, hệ thống tự ghép sát không thừa dấu cách; `"... đã69 họp ..."` → `["... đã", "họp ..."]`; `"... Cờ giải phóng2, cơ quan ..."` → `["... Cờ giải phóng", ", cơ quan ..."]`; `"... năm 2013.79 ..."` → dừng tại `"... năm 2013."`; `"... công tácKỶ YẾU..."` → `["... công tác"]`; `"... Phù hợp với sựChương 2: NGHIÊN CỨU..."` → `["... Phù hợp với sự"]`, và KHÔNG gắn thêm dấu `"."` vào nửa câu bị ngắt trang giữa chừng). Nếu dùng `excerpts`, **không cắt cụt mệnh đề trạng ngữ ngay ở dấu phẩy** mà bỏ mất vị ngữ chính của câu; nếu cả câu đã cô đọng, sạch nhiễu và hợp lý thì chọn trọn câu.
   - **Giữ trọn đề mục đánh số và đúng mạch từ mục `1.` (không cắt cụt đuôi chuỗi):** Nếu văn bản có chuỗi đề mục/giai đoạn/bước/điều/khoản đánh số (`1.`, `2.`, `3.`, `I.`, `II.`, `Phần 1`, `Bước 1`, `- Điều 14`, `+ Khoản 1`, `+ Khoản 2`...):
     - Đã chọn câu nội dung hoặc gạch đầu dòng (`- ...`) thuộc mục nào thì BẮT BUỘC chọn kèm dòng đề mục/câu mở đầu của mục đó (tuyệt đối không để sót gạch đầu dòng mồ côi không rõ thuộc mục nào).
     - Không tùy tiện bỏ mất các mục mở đầu (`1.`, `2.`) để bắt đầu bản trích chọn từ `3.`, không nhảy cóc mục xen kẽ, và **TUYỆT ĐỐI KHÔNG dừng sớm ở 1–2 mục/khoản đầu rồi bỏ hết các mục/khoản trọng tâm phía sau** (ví dụ Điều có 6–7 khoản nhưng chỉ chọn trọn Khoản 1–2 rồi bỏ Khoản 3–6/3–7).
     - Khi văn bản có nhiều điều/khoản/mục dày đặc mà chọn trọn câu tất cả các mục sẽ vượt trần 50% từ, **HÃY DÙNG `excerpts`** để trích lọc nguyên văn phần ý cốt lõi ngắn gọn của **TỪNG khoản/mục** nhằm phủ đều toàn bộ chuỗi trong khoảng **{{ budget.extract_target_low }} - {{ budget.extract_target_high }} từ** (tuyệt đối không vượt quá 50% số từ).
   {% if (docs | length) > 1 %}
   - **Đa văn bản ({{ docs | length }} văn bản):** MỖI văn bản gốc đều phải có các đơn vị được chọn đại diện tương xứng với độ dài và tầm quan trọng của văn bản đó; không bỏ trống văn bản nào.
   {% endif %}

{% if retry_message %}
## YÊU CẦU ĐIỀU CHỈNH TỪ LẦN THỬ TRƯỚC (BẮT BUỘC KHẮC PHỤC)
{{ retry_message }}
{% endif %}
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến trích chọn câu)
{{ user_note }}
{% endif %}
