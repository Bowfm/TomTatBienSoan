{% if compress_only and previous_abstract and compress_info %}
### BẢN NHÁP CẦN RÚT GỌN ({{ compress_info.prev_words }} tiếng -> mục tiêu {{ compress_info.goal_low }}–{{ compress_info.goal_high }} tiếng, tối đa {{ targets.short_max }} tiếng):
"""
{{ previous_abstract }}
"""

{% if query %}
## CÂU TRUY VẤN (QUERY)
{{ query }}
{% endif %}

---

# NHIỆM VỤ: BƯỚC 3 - BIÊN SOẠN BẢN TÓM TẮT

Hãy rút gọn bản nháp ở trên thành bản tóm tắt biên soạn (`abstract`) đạt chuẩn độ dài và đúng phong cách chức năng đã xác định.

## THÔNG SỐ VÀ GIỚI HẠN ĐỘ DÀI (BẮT BUỘC ĐẠT)
- Phong cách chức năng: **{{ style }}**
- Loại bài: **{{ "Đa văn bản (" ~ (docs | length) ~ " văn bản)" if (docs | length) > 1 else "Đơn văn bản" }}**
- Số từ bản trích chọn (T): **{{ extract_words }} từ**
- **YÊU CẦU ĐỘ DÀI (BẮT BUỘC ngắn hơn bản trích chọn, B/T ≤ {{ (ratio_limit * 100) | int }}%):**
  - **Cách đếm số từ:** Hệ thống đếm theo từng **tiếng (âm tiết) cách nhau bằng khoảng trắng** (ví dụ cụm *"phương pháp dưỡng sinh Ohsawa"* là **5 từ**, KHÔNG phải 2–3 từ ghép).
  - Tối đa không được vượt quá: **{{ targets.short_max }} từ** (kể cả dòng tiêu đề nếu có).
  - **Khoảng số từ mục tiêu an toàn (nhắm đúng khoảng này để đạt ngay lần đầu): từ {{ targets.short_low }} đến {{ targets.short_high }} từ.**

{{ style_guide }}

## NGUYÊN TẮC CỐT LÕI KHI BIÊN SOẠN
1. **Định dạng văn bản thuần cho ô bảng Word:**
   - Đối với đơn văn bản, ngắt các đoạn văn bằng xuống dòng thực sự (dòng mới trong chuỗi JSON); TUYỆT ĐỐI KHÔNG viết hai ký tự `\n` theo nghĩa đen, KHÔNG dùng thực thể HTML/XML (`&#10;`, `&#13;`, `&#x0A;`, `&nbsp;`, `&amp;`, `&lt;`, `&gt;`...) và KHÔNG dùng thẻ HTML (`<br>`, `<br/>`) ra văn bản.
   - KHÔNG dùng ký hiệu Markdown (`**in đậm**`, `# tiêu đề`, `*in nghiêng*`).
   - Không có khoảng trắng thừa trước dấu câu, không có khoảng trắng kép; đóng mở ngoặc đơn `()` và ngoặc kép `""` / `“”` cân bằng.
{% if (docs | length) > 1 %}
2. **QUY TẮC ĐẶC BIỆT BẮT BUỘC CHO ĐA VĂN BẢN ({{ docs | length }} VĂN BẢN ĐỘC LẬP):**
   - **Mỗi bài ở file đa văn bản là độc lập (mỗi bài là một hàng), không dính líu gì tới nhau.** Vì vậy phần biên soạn cho từng bài cũng phải hoàn toàn độc lập.
   - **Giữa các đoạn tóm tắt của từng văn bản BẮT BUỘC để trống 1 dòng** (tạo 1 dòng trắng phân cách giữa các đoạn trong chuỗi JSON). Tuyệt đối không viết dính liền nhau, KHÔNG viết chuỗi ký tự `\n\n` theo nghĩa đen và KHÔNG dùng `&#10;` hay `<br>`.
   - **TUYỆT ĐỐI KHÔNG thêm từ nối hoặc câu dẫn dắt giữa hai đoạn** (CẤM các từ/câu như: *"Trong chia sẻ khác"*, *"Ở một chia sẻ khác"*, *"Bên cạnh đó"*, *"Mặt khác"*, *"Ngoài ra"*, *"Văn bản 2..."*, v.v.).
   - Hãy **đâm thẳng trực tiếp vào tóm tắt nội dung** của từng văn bản (Ví dụ: thay vì viết *"Trong chia sẻ khác, ngành dịch vụ được xem là..."*, hãy viết thẳng: *"Ngành dịch vụ được xem là..."*).
{% endif %}

## CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP (BẮT BUỘC ĐẠT B/T ≤ {{ (ratio_limit * 100) | int }}%)
Bản nháp ở trên đã bám sát nội dung gốc nhưng **VẪN VƯỢT QUÁ GIỚI HẠN ĐỘ DÀI** ({{ compress_info.prev_words }} tiếng = {{ compress_info.prev_pct }}% bản trích chọn, vượt trần cứng {{ targets.short_max }} tiếng ít nhất {{ compress_info.excess_words }} tiếng).

**NHIỆM VỤ DUY NHẤT:** Hãy **NÉN / RÚT GỌN MẠNH** trực tiếp trên bản nháp ở trên xuống còn khoảng **{{ compress_info.goal_low }}–{{ compress_info.goal_high }} tiếng** (tuyệt đối không vượt **{{ targets.short_max }} tiếng** — cần cắt giảm khoảng **{{ compress_info.cut_pct }}%** tổng số tiếng):
- Bản nháp hiện có {{ compress_info.line_count }} dòng/mục (trung bình ~{{ compress_info.avg_words_per_line }} tiếng/dòng). Hãy rút ngắn mạnh TỪNG mục: loại bỏ diễn giải vòng vo, gộp các mục liệt kê/bài thuốc/quy trình tương đồng theo nhóm chủ đề hoặc công dụng, mỗi mục con chỉ giữ ý cốt lõi thật súc tích (~15–30 tiếng).
- **GIỮ NGUYÊN các thuật ngữ và con số hợp lệ đã có trong bản nháp** (không tự thay từ đồng nghĩa lạ, TUYỆT ĐỐI KHÔNG bịa thêm ý hay số liệu ngoài bản nháp này).
- Giữ đúng định dạng văn bản thuần theo phong cách **{{ style }}** (không Markdown, không `\n` hay `&#10;` viết thô).
{% if retry_errors %}
- Đồng thời khắc phục triệt để các vấn đề kèm theo sau:
{% for err in retry_errors %}
  - {{ err }}
{% endfor %}
{% endif %}
{% else %}
{% if merged_source %}
## VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN ({{ extract_words }} từ trọng tâm đặt trong cặp dấu `【...】`)
{{ merged_source }}

(Ghi chú: Các câu nằm trong cặp dấu `【...】` là **Bản trích chọn** — trọng tâm nội dung cần tóm tắt; phần ngoài `【...】` là ngữ cảnh gốc để đối chiếu sự thật, số liệu, thuật ngữ và phong cách. TUYỆT ĐỐI KHÔNG đưa ký hiệu `【` hoặc `】` vào bản biên soạn.)
{% else %}
## BẢN TRÍCH CHỌN ĐÃ CHỌN ({{ extract_words }} từ - trọng tâm nội dung)
{{ extract }}

## TOÀN BỘ VĂN BẢN GỐC (nguồn đối chiếu sự thật, số liệu, thuật ngữ và phong cách)
{{ source_text }}
{% endif %}

{% if query %}
## CÂU TRUY VẤN (QUERY)
{{ query }}
{% endif %}

{% if ai_abstract %}
## GỢI Ý BIÊN SOẠN CỦA AI TRƯỚC ĐÓ (chỉ tham khảo; cẩn thận vì gợi ý này hay sai phong cách, sai độ dài hoặc trung lập hóa sai quy tắc)
{{ ai_abstract }}
{% endif %}

---

# NHIỆM VỤ: BƯỚC 3 - BIÊN SOẠN BẢN TÓM TẮT

Hãy viết bản tóm tắt biên soạn (`abstract`) cho (các) văn bản gốc ở trên theo đúng phong cách chức năng đã xác định.

## THÔNG SỐ VÀ GIỚI HẠN ĐỘ DÀI (BẮT BUỘC ĐẠT)
- Phong cách chức năng: **{{ style }}**
- Loại bài: **{{ "Đa văn bản (" ~ (docs | length) ~ " văn bản)" if (docs | length) > 1 else "Đơn văn bản" }}**
- Số từ bản trích chọn (T): **{{ extract_words }} từ**
- **YÊU CẦU ĐỘ DÀI (BẮT BUỘC ngắn hơn bản trích chọn, B/T ≤ {{ (ratio_limit * 100) | int }}%):**
  - **Cách đếm số từ:** Hệ thống đếm theo từng **tiếng (âm tiết) cách nhau bằng khoảng trắng** (ví dụ cụm *"phương pháp dưỡng sinh Ohsawa"* là **5 từ**, KHÔNG phải 2–3 từ ghép).
  - Tối đa không được vượt quá: **{{ targets.short_max }} từ** (kể cả dòng tiêu đề nếu có).
  - **Khoảng số từ mục tiêu an toàn (nhắm đúng khoảng này để đạt ngay lần đầu): từ {{ targets.short_low }} đến {{ targets.short_high }} từ.**
  - Nếu viết xong thấy gần hoặc vượt {{ targets.short_high }} từ, hãy cô đọng câu chữ, bỏ chi tiết phụ/ví dụ rườm rà trước khi trả lời.
  {% if extract_words >= 1500 %}
  - **LƯU Ý BÀI RẤT DÀI ({{ extract_words }} tiếng trích chọn):** Mô hình thường ước lượng thấp hơn số tiếng tiếng Việt thực tế khoảng 40–50%. Hãy chủ động **nén mạnh hơn cảm giác trực quan** (giữ tổng độ dài khoảng **45%–55%** bản trích chọn, tuyệt đối không vượt **{{ targets.short_max }} tiếng**): **BẮT BUỘC gom nhóm** các danh mục, bài thuốc, quy trình hoặc ví dụ lặp lại theo chủ đề/công dụng; mỗi mục con chỉ nêu tóm tắt cốt lõi trong 1 câu ngắn (~15–30 tiếng), TUYỆT ĐỐI KHÔNG tường thuật chi tiết từng bước pha chế/công đoạn lặp đi lặp lại.
  {% elif extract_words >= 800 %}
  - **LƯU Ý BÀI DÀI ({{ extract_words }} tiếng trích chọn):** BẮT BUỘC tổng hợp và gom nhóm các mục liệt kê/chi tiết tương đồng thành nhận định khái quát kèm ví dụ tiêu biểu; TUYỆT ĐỐI KHÔNG diễn giải lại từng mục liệt kê một cách dài dòng ngang bằng bản gốc (dễ vượt trần {{ targets.short_max }} từ).
  {% endif %}

{{ style_guide }}

## NGUYÊN TẮC CỐT LÕI KHI BIÊN SOẠN
1. **Trọng tâm là các ý trong bản trích chọn**, tổng hợp và diễn đạt lại cho mạch lạc. Được phép lấy thêm chi tiết từ văn bản gốc để câu văn rõ nghĩa và liền mạch.
2. **Bám sát bản gốc và tối ưu BARTScore:**
   - **Dùng lại từ ngữ, thuật ngữ, cụm từ của bản gốc** ở những chỗ không cần đổi (thay từ đồng nghĩa tùy tiện sẽ làm tụt điểm BARTScore).
   - **Tuyệt đối không bịa thêm ý hay số liệu ngoài bản gốc.**
   - **Mọi con số xuất hiện trong bản biên soạn đều phải có mặt nguyên dạng trong văn bản gốc** (không làm tròn số, không đổi dạng viết, giữ nguyên dấu phẩy thập phân như `18,5`).
3. **Định dạng văn bản thuần cho ô bảng Word:**
   - Đối với đơn văn bản, ngắt các đoạn văn bằng xuống dòng thực sự (dòng mới trong chuỗi JSON); TUYỆT ĐỐI KHÔNG viết hai ký tự `\n` theo nghĩa đen, KHÔNG dùng thực thể HTML/XML (`&#10;`, `&#13;`, `&#x0A;`, `&nbsp;`, `&amp;`, `&lt;`, `&gt;`...) và KHÔNG dùng thẻ HTML (`<br>`, `<br/>`) ra văn bản.
   - KHÔNG dùng ký hiệu Markdown (`**in đậm**`, `# tiêu đề`, `*in nghiêng*`).
   - Không có khoảng trắng thừa trước dấu câu, không có khoảng trắng kép; đóng mở ngoặc đơn `()` và ngoặc kép `""` / `“”` cân bằng.

{% if (docs | length) > 1 %}
4. **QUY TẮC ĐẶC BIỆT BẮT BUỘC CHO ĐA VĂN BẢN ({{ docs | length }} VĂN BẢN ĐỘC LẬP):**
   - **Mỗi bài ở file đa văn bản là độc lập (mỗi bài là một hàng), không dính líu gì tới nhau.** Vì vậy phần biên soạn cho từng bài cũng phải hoàn toàn độc lập.
   - **Giữa các đoạn tóm tắt của từng văn bản BẮT BUỘC để trống 1 dòng** (tạo 1 dòng trắng phân cách giữa các đoạn trong chuỗi JSON). Tuyệt đối không viết dính liền nhau, KHÔNG viết chuỗi ký tự `\n\n` theo nghĩa đen và KHÔNG dùng `&#10;` hay `<br>`.
   - **TUYỆT ĐỐI KHÔNG thêm từ nối hoặc câu dẫn dắt giữa hai đoạn** (CẤM các từ/câu như: *"Trong chia sẻ khác"*, *"Ở một chia sẻ khác"*, *"Bên cạnh đó"*, *"Mặt khác"*, *"Ngoài ra"*, *"Văn bản 2..."*, v.v.).
   - Hãy **đâm thẳng trực tiếp vào tóm tắt nội dung** của từng văn bản (Ví dụ: thay vì viết *"Trong chia sẻ khác, ngành dịch vụ được xem là..."*, hãy viết thẳng: *"Ngành dịch vụ được xem là..."*).
{% endif %}

{% if learned_style_memory %}
{{ learned_style_memory }}
{% endif %}

{% if retry_errors %}
## CÁC LỖI Ở LẦN VIẾT TRƯỚC CẦN SỬA NGAY (BẮT BUỘC KHẮC PHỤC TRIỆT ĐỂ)
Bản nháp trước của bạn bị hệ thống kiểm tra từ chối vì các lỗi sau:
{% for err in retry_errors %}
- {{ err }}
{% endfor %}
{% if previous_abstract %}

Bản nháp trước (để bạn sửa trực tiếp):
"""
{{ previous_abstract }}
"""
{% endif %}
{% endif %}
{% endif %}
