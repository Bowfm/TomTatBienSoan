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
   - TUYỆT ĐỐI KHÔNG trộn ký tự ngoại lai (chữ Hán/Trung Quốc, chữ Hàn, chữ Nhật, chữ Cyrillic/Nga, dấu câu CJK...) và TUYỆT ĐỐI KHÔNG chêm từ tiếng Anh không có trong bản gốc hay viết song ngữ gạch chéo/ngoặc kiểu `brain/não`, `brain (não)`, `trong brain`; mọi từ tiếng Việt phải viết thuần tiếng Việt chuẩn (ví dụ: viết `não`, `áp`, KHÔNG viết `脑`, `압`, `brain`, `brain/não`, `brain (não)`).
   - **TUYỆT ĐỐI KHÔNG viết tắt tùy tiện** (kể cả khi bản gốc hoặc bản nháp viết tắt, và KHÔNG tự ý viết tắt thêm để giảm số từ): phải viết đầy đủ bằng tiếng Việt chuẩn mực các từ viết tắt phi chuẩn như `VN` → `Việt Nam`, `TQ` → `Trung Quốc`, `CS` → `Cộng sản`, `CSVN` → `Cộng sản Việt Nam`, `ĐCSVN` → `Đảng Cộng sản Việt Nam`, `SN 1980` → `sinh năm 1980`, `Công ty CP` → `Công ty Cổ phần`, `NXB` → `Nhà xuất bản`, `GS`/`PGS`/`TS`/`BS` → `Giáo sư`/`Phó Giáo sư`/`Tiến sĩ`/`Bác sĩ`, `ĐBQH`/`BCH`/`HĐQT`/`HTX`/`XSKT`, `H.Long Thành`/`Tp Hà Nội`, `ko`/`đc`/`cty`/`sđt`... Chỉ giữ viết tắt quốc tế/khoa học/tiền tệ thông dụng có trong bản gốc (`USD`, `GDP`, `EU`, `WHO`, `FBI`, `CEO`, `MRI`, `CT`, `TP.HCM`, `Công ty TNHH`), số hiệu văn bản, hoặc viết tắt dài đã giải nghĩa ở lần đầu dạng `Tên đầy đủ (VIẾT TẮT)`.
   - Không có khoảng trắng thừa trước dấu câu, không có khoảng trắng kép; đóng mở ngoặc đơn `()` và ngoặc kép `""` / `“”` cân bằng.
{% if (docs | length) > 1 %}
2. **QUY TẮC ĐẶC BIỆT BẮT BUỘC CHO ĐA VĂN BẢN ({{ docs | length }} VĂN BẢN ĐỘC LẬP):**
   - **Mỗi bài ở file đa văn bản là độc lập (mỗi bài là một hàng), không dính líu gì tới nhau.** Vì vậy phần biên soạn cho từng bài cũng phải hoàn toàn độc lập.
   - **CHÍNH XÁC {{ docs | length }} KHỐI CÁCH NHAU 1 DÒNG TRỐNG:** Giữa các khối tóm tắt của từng văn bản BẮT BUỘC để trống đúng 1 dòng (`\n\n` thực trong JSON). **BÊN TRONG cùng một văn bản, TUYỆT ĐỐI KHÔNG chèn dòng trống (`\n\n`)** (tránh tách 2 văn bản thành 4–5 đoạn rời nhau); nếu bên trong 1 văn bản có tiêu đề hoặc gạch đầu dòng thì chỉ xuống dòng đơn (`\n`), hoặc gom gọn thành 1 đoạn liền mạch cho mỗi văn bản. KHÔNG viết chuỗi ký tự `\n\n` theo nghĩa đen và KHÔNG dùng `&#10;` hay `<br>`.
   - **TUYỆT ĐỐI KHÔNG thêm từ nối hoặc câu dẫn dắt giữa hai đoạn** (CẤM các từ/câu như: *"Trong chia sẻ khác"*, *"Ở một chia sẻ khác"*, *"Bên cạnh đó"*, *"Mặt khác"*, *"Ngoài ra"*, *"Văn bản 2..."*, v.v.).
   - Hãy **đâm thẳng trực tiếp vào tóm tắt nội dung** của từng văn bản (Ví dụ: thay vì viết *"Trong chia sẻ khác, ngành dịch vụ được xem là..."*, hãy viết thẳng: *"Ngành dịch vụ được xem là..."*).
{% endif %}

## CHẾ ĐỘ RÚT GỌN TRỰC TIẾP BẢN NHÁP (BẮT BUỘC ĐẠT B/T ≤ {{ (ratio_limit * 100) | int }}%)
Bản nháp ở trên đã bám sát nội dung gốc nhưng **VẪN VƯỢT QUÁ GIỚI HẠN ĐỘ DÀI** ({{ compress_info.prev_words }} tiếng = {{ compress_info.prev_pct }}% bản trích chọn, vượt trần cứng {{ targets.short_max }} tiếng ít nhất {{ compress_info.excess_words }} tiếng).

**NHIỆM VỤ DUY NHẤT:** Hãy **NÉN / RÚT GỌN MẠNH** trực tiếp trên bản nháp ở trên xuống còn khoảng **{{ compress_info.goal_low }}–{{ compress_info.goal_high }} tiếng** (tuyệt đối không vượt **{{ targets.short_max }} tiếng** — cần cắt giảm khoảng **{{ compress_info.cut_pct }}%** tổng số tiếng):
- Bản nháp hiện có {{ compress_info.line_count }} dòng/mục (trung bình ~{{ compress_info.avg_words_per_line }} tiếng/dòng). Hãy rút ngắn mạnh TỪNG mục: loại bỏ diễn giải vòng vo, gộp các mục liệt kê/bài thuốc/quy trình tương đồng theo nhóm chủ đề hoặc công dụng, mỗi mục con chỉ giữ ý cốt lõi thật súc tích (~15–30 tiếng).
- **GIỮ NGUYÊN các thuật ngữ chuyên ngành và con số hợp lệ đã có trong bản nháp**, ĐỒNG THỜI sửa sạch nếu bản nháp có lỗi chữ ngoại lai, từ tiếng Anh/song ngữ lọt vào (ví dụ sửa `brain/não`, `brain (não)` thành `não`) hoặc từ viết tắt tùy tiện (`VN` → `Việt Nam`, `CS` → `Cộng sản`, `CSVN` → `Cộng sản Việt Nam`, `ĐCSVN` → `Đảng Cộng sản Việt Nam`, `SN` → `sinh năm`, `NXB` → `Nhà xuất bản`, `ko`/`đc`...); **TUYỆT ĐỐI KHÔNG tự ý viết tắt thêm để rút ngắn số từ**, không tự thay từ đồng nghĩa lạ, TUYỆT ĐỐI KHÔNG bịa thêm ý hay số liệu ngoài bản nháp này.
- **CHỐNG LỆCH NGHĨA KHI NÉN:** Khi rút gọn tuyệt đối KHÔNG gộp câu làm lệch quan hệ bổ ngữ/mục đích/mẫu số (vd không nén *"kế thừa Điều 18..., sửa đổi phù hợp quy định về giám sát"* thành *"kế thừa Điều 18... về giám sát"*), KHÔNG lược mất từ tình thái/lượng từ/động từ định hướng (`có thể`, `cần`, `phải`, `cam kết sẽ`, `một số`, `tăng`/`giảm`), KHÔNG làm treo chủ ngữ hoặc cắt cụt ngữ pháp (thiếu động từ liên kết/giới từ), KHÔNG tự bịa tổng số (*"ba nhiệm vụ"*, *"hai quan điểm"*) ngoài bản nháp. Trước khi xuất JSON, đối chiếu nhanh từng câu vừa nén để bảo đảm giữ nguyên đúng quan hệ nghĩa.
{% if query %}
- **BẮT BUỘC giữ đủ câu trả lời cho mọi vế của `CÂU TRUY VẤN (QUERY)`** khi rút gọn — không cắt mất một vế/khía cạnh mà câu truy vấn yêu cầu chỉ để giảm số từ.
{% endif %}
- **BẮT BUỘC bảo toàn quy tắc 3 nhóm cho thông tin, quan điểm nhạy cảm, gây tranh cãi khi rút gọn:**
  - Với nhận định/cáo buộc chưa kiểm chứng, nghi tin giả HOẶC quan điểm độc hại, gây tranh cãi, nhạy cảm hướng về các đối tượng khác **không phải Việt Nam**: chỉ giữ cách trình bày **trung lập, thận trọng** và dẫn rõ nguồn phát ngôn ở ngôi thứ ba (KHÔNG thêm giọng/cụm dẫn phê phán gay gắt kiểu phản động).
  - Với quan điểm đấu tranh phù hợp chủ trương của Đảng: **giữ nguyên** lập trường, không chuyển thành trung lập (nếu bản nháp bị AI trung lập hóa thì phải khôi phục lại).
  - **CHỈ** với quan điểm độc hại, xuyên tạc của các thế lực thù địch, phản động nhắm **trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** (nếu bản nháp thuộc nhóm này): khi rút gọn tuyệt đối KHÔNG cắt bỏ chủ thể phát ngôn ở ngôi thứ ba (xuyên suốt từ câu mở đầu, từng vế `"Một là... Hai là..."` đến câu kết — không để câu nào "tuột" chủ ngữ dẫn thành khẳng định sự thật), giữ đúng **1–2 cụm dẫn phê phán cô đọng** (`"xuyên tạc rằng"`, `"quy chụp"`, `"quy kết chủ quan"`, `"cáo buộc phiến diện"`, `"gán ghép"`, `"cổ súy..."`) ở câu mở đầu/điểm trọng tâm (không trung lập hóa hoàn toàn thành mỗi `"lập luận rằng"` hay `"nhận định"`, nhưng **KHÔNG lặp dày ≥ 3 cụm phê phán nặng chồng chéo ở mọi câu** và **KHÔNG đặt từ phê phán nặng ở dòng tiêu đề** — các câu sau dẫn ngôi thứ ba gọn, sát nguồn kèm ngoặc kép quanh cụm từ quy chụp `"chế độ toàn trị"`, `"độc quyền chân lý"`, `"ách độc tài"`...), KHÔNG tự bịa thêm luận điểm phản bác ngoài bản nháp; và bắt buộc **tự rà soát (self-check) từng câu độc lập** (cả lỗi lặp từ/gõ nhầm như `"bị nêu bị cáo buộc"`) trước khi trả JSON.
- Giữ đúng định dạng văn bản thuần theo phong cách **{{ style }}** (không Markdown, không `\n` hay `&#10;` viết thô).
{% if retry_errors %}
- Đồng thời khắc phục triệt để các vấn đề kèm theo sau:
{% for err in retry_errors %}
  - {{ err }}
{% endfor %}
{% endif %}
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến biên soạn, nhưng vẫn phải đạt mọi giới hạn độ dài B/T ≤ {{ (ratio_limit * 100) | int }}% và không bịa thông tin)
{{ user_note }}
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
  - Nếu viết xong thấy gần hoặc vượt {{ targets.short_high }} từ, hãy cô đọng câu chữ, bỏ chi tiết phụ/ví dụ rườm rà trước khi trả lời. Ước lượng nhanh độ dài tổng thể để nằm thoải mái dưới trần {{ targets.short_max }} từ; KHÔNG sa đà đếm lặp đi lặp lại từng tiếng nhiều vòng trong quá trình suy nghĩ — chỉ cần viết cô đọng, rà soát nội dung 1 lần rồi xuất JSON ngay.
  {% if extract_words >= 1500 %}
  - **LƯU Ý BÀI RẤT DÀI ({{ extract_words }} tiếng trích chọn):** Mô hình thường ước lượng thấp hơn số tiếng tiếng Việt thực tế khoảng 40–50%. Hãy chủ động **nén mạnh hơn cảm giác trực quan** (giữ tổng độ dài khoảng **45%–55%** bản trích chọn, tuyệt đối không vượt **{{ targets.short_max }} tiếng**): **BẮT BUỘC gom nhóm** các danh mục, bài thuốc, quy trình hoặc ví dụ lặp lại theo chủ đề/công dụng; mỗi mục con chỉ nêu tóm tắt cốt lõi trong 1 câu ngắn (~15–30 tiếng), TUYỆT ĐỐI KHÔNG tường thuật chi tiết từng bước pha chế/công đoạn lặp đi lặp lại.
  {% elif extract_words >= 800 %}
  - **LƯU Ý BÀI DÀI ({{ extract_words }} tiếng trích chọn):** BẮT BUỘC tổng hợp và gom nhóm các mục liệt kê/chi tiết tương đồng thành nhận định khái quát kèm ví dụ tiêu biểu; TUYỆT ĐỐI KHÔNG diễn giải lại từng mục liệt kê một cách dài dòng ngang bằng bản gốc (dễ vượt trần {{ targets.short_max }} từ).
  {% endif %}

{{ style_guide }}

## NGUYÊN TẮC CỐT LÕI KHI BIÊN SOẠN
1. **Trọng tâm là các ý trong bản trích chọn**, tổng hợp và diễn đạt lại cho mạch lạc. Được phép lấy thêm chi tiết từ văn bản gốc để câu văn rõ nghĩa và liền mạch.
{% if query %}
   - **BẮT BUỘC trả lời trực tiếp, đầy đủ mọi vế của `CÂU TRUY VẤN (QUERY)`** có trong văn bản gốc: rà soát từng khía cạnh câu truy vấn hỏi để không bỏ sót vế nào đã có trong bản trích chọn/văn bản gốc, đồng thời tôn trọng yêu cầu giới hạn/loại trừ của câu truy vấn (không kéo lan man thông tin phụ ngoài truy vấn).
{% endif %}
2. **Bám sát bản gốc, tối ưu BARTScore và CHỐNG LỆCH NGHĨA KHI RÚT GỌN (QUAN TRỌNG):**
   - **Dùng lại từ ngữ, thuật ngữ, cụm từ của bản gốc** ở những chỗ không cần đổi (thay từ đồng nghĩa tùy tiện sẽ làm tụt điểm BARTScore).
   - **Tuyệt đối không bịa thêm ý, số liệu, hay tự đặt tổng số/nhãn gom nhóm ngoài bản gốc** (không tự viết *"hai quan điểm"*, *"ba định hướng trọng tâm"*, *"để thúc đẩy..."* nếu bản gốc không nêu đúng như vậy).
   - **Mọi con số xuất hiện trong bản biên soạn đều phải có mặt nguyên dạng trong văn bản gốc** (không làm tròn số, không đổi dạng viết, giữ nguyên dấu phẩy thập phân như `18,5`).
   - **Bảo toàn quan hệ bổ ngữ, mục đích và mẫu số khi nén câu:** Khi rút gọn câu dài có nhiều vế, tuyệt đối KHÔNG xóa từ nối/vế đệm theo cách làm cụm bổ nghĩa gắn nhầm sang đối tượng khác (Ví dụ: bản gốc viết *"Điều 16: Kế thừa Điều 18 Quy chế 290, sửa đổi, bổ sung một số nội dung đảm bảo phù hợp với các văn bản quy định về giám sát, phản biện xã hội"* thì TUYỆT ĐỐI KHÔNG rút thành *"Điều 16 (kế thừa, sửa đổi, bổ sung Điều 18 Quy chế 290 về giám sát, phản biện xã hội)"* vì làm sai nghĩa thành Điều 18 quy định về giám sát, phản biện xã hội; không gộp 2 chỉ tiêu khác mẫu số vào chung *"so với GDP"*).
   - **Giữ nguyên từ tình thái, lượng từ và động từ định hướng:** Không lược bỏ các từ làm thay đổi độ chắc chắn/phạm vi/chiều biến động của bản gốc (`có thể`, `cần`, `phải`, `cam kết sẽ`, `một số`, `tăng`/`giảm`, `nhất là`, `trọng tâm là`...).
   - **Không treo chủ ngữ, không nhập nhằng chủ thể, không cắt cụt ngữ pháp, không lặp từ/số lỗi:** Mọi mệnh đề mở đầu/vế phụ phải gắn rõ chủ thể thực hiện hành động; không lược bỏ động từ liên kết/giới từ/danh từ đơn vị làm câu cụt nghĩa chỉ để ép số từ; soát sạch lỗi lặp từ vô nghĩa (như `"bị nêu bị cáo buộc"`) và đối chiếu kỹ con số nghi bị lỗi gõ trong nguồn; đảm bảo bao quát đúng ý mở đầu cốt lõi của bài (và nêu rõ tên sách/hạng mục tương ứng nếu bài dạng danh sách). Trước khi xuất JSON, rà soát lại từng câu vừa rút gọn với bản gốc để bảo đảm không câu nào bị lệch quan hệ nghĩa.
3. **Định dạng văn bản thuần cho ô bảng Word:**
   - Đối với đơn văn bản, ngắt các đoạn văn bằng xuống dòng thực sự (dòng mới trong chuỗi JSON); TUYỆT ĐỐI KHÔNG viết hai ký tự `\n` theo nghĩa đen, KHÔNG dùng thực thể HTML/XML (`&#10;`, `&#13;`, `&#x0A;`, `&nbsp;`, `&amp;`, `&lt;`, `&gt;`...) và KHÔNG dùng thẻ HTML (`<br>`, `<br/>`) ra văn bản.
   - KHÔNG dùng ký hiệu Markdown (`**in đậm**`, `# tiêu đề`, `*in nghiêng*`).
   - TUYỆT ĐỐI KHÔNG trộn ký tự ngoại lai (chữ Hán/Trung Quốc, chữ Hàn, chữ Nhật, chữ Cyrillic/Nga, dấu câu CJK...) và TUYỆT ĐỐI KHÔNG chêm từ tiếng Anh không có trong bản gốc hay viết song ngữ gạch chéo/ngoặc kiểu `brain/não`, `brain (não)`, `trong brain`; mọi từ tiếng Việt phải viết thuần tiếng Việt chuẩn (ví dụ: viết `não`, `áp`, KHÔNG viết `脑`, `압`, `brain`, `brain/não`, `brain (não)`).
   - **TUYỆT ĐỐI KHÔNG viết tắt tùy tiện** (kể cả khi bản gốc hoặc bản nháp viết tắt, và KHÔNG tự ý viết tắt thêm để giảm số từ): phải viết đầy đủ bằng tiếng Việt chuẩn mực các từ viết tắt phi chuẩn như `VN` → `Việt Nam`, `TQ` → `Trung Quốc`, `CS` → `Cộng sản`, `CSVN` → `Cộng sản Việt Nam`, `ĐCSVN` → `Đảng Cộng sản Việt Nam`, `SN 1980` → `sinh năm 1980`, `Công ty CP` → `Công ty Cổ phần`, `NXB` → `Nhà xuất bản`, `GS`/`PGS`/`TS`/`BS` → `Giáo sư`/`Phó Giáo sư`/`Tiến sĩ`/`Bác sĩ`, `ĐBQH`/`BCH`/`HĐQT`/`HTX`/`XSKT`, `H.Long Thành`/`Tp Hà Nội`, `ko`/`đc`/`cty`/`sđt`... Chỉ giữ viết tắt quốc tế/khoa học/tiền tệ thông dụng có trong bản gốc (`USD`, `GDP`, `EU`, `WHO`, `FBI`, `CEO`, `MRI`, `CT`, `TP.HCM`, `Công ty TNHH`), số hiệu văn bản, hoặc viết tắt dài đã giải nghĩa ở lần đầu dạng `Tên đầy đủ (VIẾT TẮT)`.
   - Không có khoảng trắng thừa trước dấu câu, không có khoảng trắng kép; đóng mở ngoặc đơn `()` và ngoặc kép `""` / `“”` cân bằng.

{% if (docs | length) > 1 %}
4. **QUY TẮC ĐẶC BIỆT BẮT BUỘC CHO ĐA VĂN BẢN ({{ docs | length }} VĂN BẢN ĐỘC LẬP):**
   - **Mỗi bài ở file đa văn bản là độc lập (mỗi bài là một hàng), không dính líu gì tới nhau.** Vì vậy phần biên soạn cho từng bài cũng phải hoàn toàn độc lập.
   - **CHÍNH XÁC {{ docs | length }} KHỐI CÁCH NHAU 1 DÒNG TRỐNG:** Giữa các khối tóm tắt của từng văn bản BẮT BUỘC để trống đúng 1 dòng (`\n\n` thực trong JSON). **BÊN TRONG cùng một văn bản, TUYỆT ĐỐI KHÔNG chèn dòng trống (`\n\n`)** (tránh tách 2 văn bản thành 4–5 đoạn rời nhau); nếu bên trong 1 văn bản cần xuống dòng (tiêu đề, gạch đầu dòng hoặc ý con) thì chỉ xuống dòng đơn (`\n`), hoặc gom gọn thành 1 đoạn liền mạch cho mỗi văn bản. KHÔNG viết chuỗi ký tự `\n\n` theo nghĩa đen và KHÔNG dùng `&#10;` hay `<br>`.
   - **TUYỆT ĐỐI KHÔNG thêm từ nối hoặc câu dẫn dắt giữa hai đoạn** (CẤM các từ/câu như: *"Trong chia sẻ khác"*, *"Ở một chia sẻ khác"*, *"Bên cạnh đó"*, *"Mặt khác"*, *"Ngoài ra"*, *"Văn bản 2..."*, v.v.).
   - Hãy **đâm thẳng trực tiếp vào tóm tắt nội dung** của từng văn bản (Ví dụ: thay vì viết *"Trong chia sẻ khác, ngành dịch vụ được xem là..."*, hãy viết thẳng: *"Ngành dịch vụ được xem là..."*).
{% endif %}

## QUY TẮC BẮT BUỘC VỚI THÔNG TIN, QUAN ĐIỂM NHẠY CẢM, GÂY TRANH CÃI VÀ PHẢN ĐỘNG
1. **Bước kiểm tra trước khi biên soạn (xác định đúng nhóm và đúng đối tượng):**
   - **Nhóm 1 — Nhận định, cáo buộc chưa được kiểm chứng chính thức / nghi ngờ là tin giả, HOẶC quan điểm độc hại, gây tranh cãi, nhạy cảm hướng về các đối tượng khác KHÔNG phải Việt Nam** (chính phủ, đảng phái, chính trị gia, tổ chức, nhân vật, vấn đề quốc tế không nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam): **CHỈ trình bày một cách trung lập, thận trọng** và dẫn rõ nguồn/chủ thể phát ngôn ở ngôi thứ ba (`"theo..."`, `"cho rằng..."`, `"nhận định..."`, `"cáo buộc..."`, `"bị cáo buộc..."`, `"lập luận rằng..."`); TUYỆT ĐỐI KHÔNG áp dụng giọng/động từ phê phán gay gắt (`"xuyên tạc rằng"`, `"quy chụp"`, `"phản động"`...) cho các đối tượng ngoài Việt Nam.
   - **Nhóm 2 — Quan điểm đấu tranh phù hợp với chủ trương của Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** (kể cả bài đấu tranh phản bác quan điểm sai trái): **GIỮ NGUYÊN** lập trường, sắc thái, sức mạnh diễn đạt và mạch phản bác của bản gốc; **KHÔNG chuyển thành trung lập** (nếu bản nháp trước của AI bị trung lập hóa thì bắt buộc sửa lại để khôi phục đúng lập trường).
   - **Nhóm 3 — Quan điểm độc hại, xuyên tạc của các thế lực thù địch, phản động nhắm TRỰC TIẾP vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** (xuyên tạc lịch sử Việt Nam, bôi nhọ Đảng Cộng sản Việt Nam, Nhà nước Việt Nam, chế độ xã hội chủ nghĩa tại Việt Nam hoặc kích động chống phá Việt Nam): **CHỈ với nhóm thực sự thù địch, phản động nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam này** mới trình bày một cách phê phán và dẫn lại ở ngôi thứ ba theo nghiêm ngặt các mục 2–4 dưới đây. *(KHÔNG gán oan Nhóm 3 cho sách/nghiên cứu lịch sử học thuật, bài bàn luận lý thuyết quản trị chung, hồi ức sự kiện, hoặc bài chỉ nêu/phê bình sự việc hay cá nhân cụ thể không chống phá Đảng/Nhà nước -> các bài này xử lý theo Nhóm 1 trung lập, thận trọng.)*
2. **Bắt buộc tách bạch và phê phán cô đọng ở ngôi thứ ba (CHỈ áp dụng cho Nhóm 3 — nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam):**
   - Mọi luận điểm xuyên tạc phải dẫn ở **ngôi thứ ba**, gắn rõ chủ thể phát ngôn (`tác giả`, `bài viết`, `<tên tác giả>`, `người viết`, `bị tác giả cho là`, `được bài viết mô tả là`...) **xuyên suốt từ câu mở đầu, từng vế liệt kê (`"Một là... Hai là... Ba là..."`) đến câu kết**; **TUYỆT ĐỐI KHÔNG** để bất kỳ câu nào "tuột" chủ ngữ dẫn thành lời khẳng định sự thật (để tránh đồng tình với quan điểm đó).
   - **Định khung phê phán cô đọng (tối đa 1–2 cụm trong cả bài — chống tụt G-Eval & BARTScore):** Chỉ dùng **1–2 cụm dẫn phê phán sắc nét, sát ngữ cảnh nhất** (`"xuyên tạc rằng"`, `"quy chụp"`, `"quy kết chủ quan"`, `"cáo buộc phiến diện"`, `"gán ghép"`, `"phủ nhận vô căn cứ"`, `"lập luận một chiều"`, `"cổ súy..."`, `"kêu gọi mang tính kích động..."`) tập trung ở **câu mở đầu định khung và/hoặc luận điểm xuyên tạc trọng tâm nhất** (không trung lập hóa hoàn toàn bằng mỗi `"lập luận rằng"`, `"nhận định"` hay diễn đạt kiểu thừa nhận `"chân trời lý tưởng"`, `"thực tế xã hội"`). **TUYỆT ĐỐI KHÔNG nhồi lặp dày đặc ≥ 3 cụm phê phán nặng ở mọi câu/vế**, **KHÔNG đặt từ phê phán nặng ở dòng tiêu đề** (với Nhóm 3 nên vào thẳng câu mở đầu hoặc dùng tiêu đề mô tả trung tính chủ đề), và **KHÔNG gắn nhãn `"xuyên tạc"`/`"quy chụp"` lên các sự kiện nền trung tính**; các câu/vế còn lại giữ ngôi thứ ba gọn, sát nguồn (`"tác giả cáo buộc"`, `"bài viết cho rằng"`, `"người viết cho là"`, `"theo tác giả"`, `"tác giả chỉ trích"`...).
   - **Đặt trong dấu ngoặc kép (`"..."`)** các cụm từ, khẩu hiệu, khái niệm mang tính quy chụp hoặc nhạy cảm lấy từ bản gốc (ví dụ: `"chế độ toàn trị"`, `"hệ thống toàn trị"`, `"độc quyền chân lý"`, `"ách độc tài"`, `"đang hy sinh trong tù vì tự do"`...).
3. **Giữ nguyên yêu cầu chất lượng chấm điểm:**
   - Chỉ giữ khoảng cách bằng 1–2 khung phê phán cô đọng, dẫn lời ngôi thứ ba sát nguồn và dấu ngoặc kép; **TUYỆT ĐỐI KHÔNG** tự bịa thêm luận điểm phản bác hay kiến thức lịch sử/chính trị ngoài văn bản gốc và không rải dày từ đánh giá chủ quan ngoài bản gốc (để giữ `BARTScore ≥ -2,56` và `G-Eval ≥ 4,25`).
   - Vẫn đảm bảo bám sát từ ngữ gốc, đủ ý chính của bản trích chọn, đúng định dạng theo phong cách **{{ style }}** và đạt tỉ lệ độ dài `B/T ≤ {{ (ratio_limit * 100) | int }}%`.
4. **Bước tự rà soát (self-check) bắt buộc trước khi xuất kết quả:**
   - Trước khi xuất JSON, đọc kiểm tra **từng câu độc lập** trong bản biên soạn (đặc biệt là câu mở đầu, từng vế `"Một là..."`, `"Hai là..."`, `"Ba là..."` và câu kết). Với nội dung chống phá trực tiếp Đảng Cộng sản Việt Nam và Nhà nước Việt Nam, nếu bất kỳ câu nào đọc tách riêng có vẻ như đang khẳng định sự thật hoặc đồng tình với quan điểm phản động/xuyên tạc, hay thiếu ngoặc kép ở cụm từ quy chụp, BẮT BUỘC viết lại ngay để gắn chặt chủ thể phát ngôn và ngoặc kép; ĐỒNG THỜI kiểm tra **không để mật độ cụm phê phán ngoài bản gốc ≥ 3 lần** và **không đặt từ phê phán ở tiêu đề**. Kiểm tra không trung lập hóa quan điểm đấu tranh phù hợp chủ trương của Đảng (Nhóm 2) và không dùng giọng phê phán gay gắt cho quan điểm độc hại/nhạy cảm hướng về các đối tượng khác không phải Việt Nam hay bài học thuật/bình luận chung (Nhóm 1 — chỉ trình bày trung lập, thận trọng).

{% if learned_style_memory %}
{{ learned_style_memory }}
{% endif %}
{% if rerun_hints %}

## GỢI Ý TINH CHỈNH TỪ BẢN NHÁP LẦN TRƯỚC (ưu tiên khắc phục cảnh báo để tăng điểm G-Eval & BARTScore, vẫn giữ B/T ≤ {{ (ratio_limit * 100) | int }}%)
{{ rerun_hints }}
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
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến biên soạn, nhưng vẫn phải đạt mọi giới hạn độ dài B/T ≤ {{ (ratio_limit * 100) | int }}% và không bịa thông tin)
{{ user_note }}
{% endif %}
{% endif %}
