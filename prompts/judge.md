## BẢN BIÊN SOẠN CẦN CHẤM ({{ abstract_words }} từ)
{{ abstract }}

{% if merged_source %}
## VĂN BẢN GỐC KÈM ĐÁNH DẤU BẢN TRÍCH CHỌN (Các phần trong `【...】` là Bản trích chọn)
{{ merged_source }}
{% else %}
## BẢN TRÍCH CHỌN
{{ extract }}

## VĂN BẢN GỐC
{{ source_text }}
{% endif %}

## THÔNG TIN BÀI CẦN CHẤM
- Phong cách đã gán: **{{ style }}**
- Loại bài: **{{ "Đa văn bản (" ~ ((docs or []) | length) ~ " văn bản độc lập)" if (docs or []) | length > 1 else "Đơn văn bản" }}**
{% if query %}

## CÂU TRUY VẤN (QUERY) CẦN TRẢ LỜI
{{ query }}
{% endif %}

---

# NHIỆM VỤ: BƯỚC 5 (TÙY CHỌN) - CHẤM ĐIỂM G-EVAL VÀ SOÁT LỖI NỘI DUNG

Bạn đóng vai giám khảo độc lập, nghiêm khắc chấm chất lượng **Bản biên soạn** ở trên so với **Văn bản gốc** và **Bản trích chọn** theo chuẩn G-Eval (4 tiêu chí, thang 1.0–5.0, bước 0.5).
KHÔNG mặc định cho điểm cao (4.5–5.0) nếu chưa rà soát từng câu; phải tìm lỗi và đối chiếu bằng chứng trước, sau đó mới chốt điểm.

## QUY TRÌNH KIỂM TRA BẮT BUỘC (THỰC HIỆN THEO ĐÚNG THỨ TỰ)
0. **Bước 0 — Soát độ bao quát & chất lượng Bản trích chọn (`extract_ok`, `extract_issue`)**:
   Đối chiếu **Bản trích chọn** (các phần trong `【...】` hoặc mục `BẢN TRÍCH CHỌN`) với toàn bộ **Văn bản gốc**:
   - Kiểm tra xem Bản trích chọn có **bỏ sót các điều/khoản/mục trọng tâm** của văn bản gốc không (đặc biệt trường hợp văn bản có chuỗi `Khoản 1..6`, `Khoản 1..7`, `Điều 14..16` hay danh sách nhiều nhiệm vụ nhưng chỉ chọn 1–2 mục đầu rồi bỏ hết phần sau, hoặc bỏ trống ý cốt lõi của một văn bản trong bài đa văn bản);
   - Kiểm tra xem có **cắt cụt giữa mệnh đề** (ví dụ dừng ở dấu phẩy bỏ mất vị ngữ chính) hoặc **dính nhiễu OCR/sách in** (số trang đứng lẻ, dòng tiêu đề đầu trang sách in chen giữa câu như `Chương 2: NGHIÊN CỨU...`, `TĂNG CƯỜNG...`, chú thích cuối trang cắt cụt) không. *(Lưu ý: với câu trích lọc 1 phần bằng `【...】` đã lược vế phụ cuối câu hoặc số chú thích cuối câu, hệ thống tự nối gọn dấu kết câu khi xuất Bản trích chọn nên KHÔNG bắt lỗi dấu chấm kết câu nằm ngoài `【...】` hoặc đứng rời ở cuối câu gốc.)*
   - Nếu Bản trích chọn đã phủ đủ ý cốt lõi và sạch lỗi -> đặt `extract_ok: true`, `extract_issue: ""`. Nếu có lỗi nghiêm trọng như trên -> đặt `extract_ok: false` và ghi rõ trong `extract_issue` các khoản/mục bị bỏ sót hoặc rác OCR cần sửa (gợi ý dùng `excerpts` trích lọc ngắn gọn từng khoản nếu chọn trọn câu sẽ vượt trần 50% từ).
1. **Bước 1 — Soát Tính nhất quán / Trung thực (`consistency`)**:
   Đối chiếu từng mệnh đề, số liệu, ngày tháng, tên riêng, chủ thể hành động trong **Bản biên soạn** với **Văn bản gốc**. Bắt mọi lỗi:
   - Thêm ý, suy diễn, tự bịa tổng số/nhãn gom nhóm (như *"hai quan điểm"*, *"ba nhiệm vụ trọng tâm"* không có trong bản gốc), hoặc kiến thức ngoài văn bản gốc;
   - **Rút gọn làm lệch quan hệ ngữ nghĩa**: gộp câu/cụm làm sai đối tượng của bổ ngữ, mục đích hay mẫu số so sánh (ví dụ nén *"Điều 16: Kế thừa Điều 18 Quy chế 290, sửa đổi, bổ sung một số nội dung phù hợp với các văn bản quy định về giám sát, phản biện xã hội"* thành *"Điều 16 (kế thừa, sửa đổi, bổ sung Điều 18 Quy chế 290 về giám sát, phản biện xã hội)"* gây hiểu nhầm Điều 18 quy định về giám sát, phản biện xã hội);
   - **Lược mất từ tình thái, lượng từ, động từ định hướng** làm đổi mức độ chắc chắn hoặc phạm vi gốc (như bỏ `có thể`, `cần`, `phải`, `cam kết sẽ`, `một số`, `tăng`/`giảm`, `nhất là`);
   - Làm tròn số liệu, đổi dạng số, hoặc đổi dấu phẩy thập phân thành dấu chấm (ví dụ `18,5` thành `18.5`);
   - Đổi lập trường hoặc áp sai nhóm xử lý thông tin, quan điểm nhạy cảm, gây tranh cãi:
     + Với **quan điểm đấu tranh phù hợp chủ trương của Đảng Cộng sản Việt Nam và Nhà nước Việt Nam**: trung lập hóa lập trường (nếu AI làm trung lập đi là lỗi `consistency`, phải sửa lại để giữ nguyên lập trường gốc);
     + Với **nhận định, cáo buộc chưa được kiểm chứng chính thức / nghi ngờ là tin giả** HOẶC **quan điểm độc hại, gây tranh cãi, nhạy cảm hướng về các đối tượng khác KHÔNG phải Việt Nam** (không nhắm trực tiếp vào Đảng Cộng sản Việt Nam hay Nhà nước Việt Nam): phải trình bày **trung lập, thận trọng** và dẫn rõ nguồn phát ngôn; bắt lỗi nếu biến cáo buộc chưa kiểm chứng thành sự thật khách quan HOẶC áp nhầm giọng/cụm dẫn phê phán gay gắt (`"xuyên tạc rằng"`, `"quy chụp"`, `"phản động"`...) lên đối tượng ngoài Việt Nam;
     + **CHỈ với quan điểm độc hại, xuyên tạc của các thế lực thù địch, phản động nhắm TRỰC TIẾP vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** (xuyên tạc lịch sử Việt Nam, bôi nhọ Đảng Cộng sản Việt Nam, Nhà nước Việt Nam, chế độ xã hội chủ nghĩa tại Việt Nam hoặc kích động chống phá Việt Nam): bắt lỗi nếu để trung lập hóa hoàn toàn (chỉ dùng `"lập luận rằng"`, `"nhận định"` mà không có lấy 1–2 khung phê phán giữ khoảng cách như `"xuyên tạc rằng"`, `"quy chụp"`, `"quy kết chủ quan"`, `"cáo buộc phiến diện"`, `"gán ghép"`, `"cổ súy..."`), để **"tuột" chủ ngữ dẫn** ở câu mở đầu/các vế `"Một là... Hai là..."`/câu kết khiến câu đọc độc lập như thừa nhận hoặc đồng tình với quan điểm phản động, hoặc quên đặt trong **ngoặc kép** các cụm từ/khẩu hiệu quy chụp, nhạy cảm lấy từ bản gốc như `"chế độ toàn trị"`, `"độc quyền chân lý"`, `"ách độc tài"`...;
     + **ĐỒNG THỜI BẮT LỖI LẠM DỤNG PHÊ PHÁN QUÁ MỨC (`consistency` / `fluency`)**: Nếu bản biên soạn **chèn lặp dày đặc ≥ 3 cụm từ phê phán nặng ngoài văn bản gốc** ở nhiều câu liên tiếp, **đặt từ phê phán nặng ngay ở dòng tiêu đề**, gắn nhãn `"xuyên tạc"`/`"quy chụp"` lên chi tiết nền trung tính, hoặc **gán oan Nhóm 3** cho sách/nghiên cứu lịch sử học thuật, bài bàn luận lý thuyết chung hay phê bình vụ việc/cá nhân không chống phá Đảng/Nhà nước -> PHẢI liệt kê rõ lỗi `[Nhất quán]`/`[Trôi chảy]` yêu cầu tiết chế còn **1–2 khung phê phán cô đọng** và dùng dẫn lời ngôi thứ ba sát nguồn ở các câu còn lại (tránh bị hệ thống G-Eval chính thức trừ điểm vì chèn đánh giá chủ quan ngoài văn bản gốc!).
   - Lưu ý khi kiểm tra văn bản phản động/xuyên tạc nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam: bản biên soạn PHẢI tách bạch và phê phán cô đọng bằng 1–2 khung phê phán, dẫn lời ngôi thứ ba sát nguồn và ngoặc kép, đồng thời **KHÔNG được tự bịa thêm luận điểm phản bác hay kiến thức ngoài văn bản gốc** (nếu tự bịa thêm kiến thức/phản bác ngoài nguồn cũng là lỗi `consistency`).
   - Lẫn lộn phát ngôn/cáo buộc với sự kiện khách quan, biến giả thuyết thành kết luận, gộp các sự kiện độc lập thành một, treo chủ ngữ, hoặc sai/nhập nhằng chủ thể thực hiện hành động, quyền và nghĩa vụ.
2. **Bước 2 — Soát Mức độ phù hợp (`relevance`)**:
   Kiểm tra xem **Bản biên soạn** có bao quát đầy đủ các ý trọng tâm nhất của **Văn bản gốc** và **Bản trích chọn** (bao gồm **ý mở đầu/luận đề chính** của bài và **tên đối tượng/tên sách/hạng mục** tương ứng khi tóm tắt bài danh sách){% if query %} và **trả lời đúng trọng tâm CÂU TRUY VẤN (QUERY)**{% endif %}, đồng thời lược bỏ được thông tin phụ/rườm rà không (nếu `extract_ok` là `false` vì bỏ sót nhiều khoản/ý cốt lõi dẫn đến bản biên soạn cũng thiếu ý trọng tâm thì ghi rõ lỗi `[Phù hợp]` và trừ điểm `relevance` tương ứng).
3. **Bước 3 — Soát Mức độ liền mạch (`coherence`)**:
   Kiểm tra bố cục, mạch lập luận, liên kết câu và cấu trúc của phong cách **{{ style }}**.
   {% if (docs or []) | length > 1 %}
   - **QUY TẮC RIÊNG CHO ĐA VĂN BẢN ({{ docs | length }} văn bản độc lập)**: Toàn bài phải chia thành **đúng {{ docs | length }} khối** ứng với {{ docs | length }} văn bản gốc, cách nhau đúng 1 dòng trống (chỉ cho phép ngoại lệ có thêm đúng 1 dòng tiêu đề chung duy nhất ở đầu bài) và **TUYỆT ĐỐI KHÔNG** dùng từ nối hoặc câu dẫn dắt giữa các đoạn (cấm: *"Trong chia sẻ khác"*, *"Bên cạnh đó"*, *"Ngoài ra"*, *"Mặt khác"*, *"Văn bản 2..."*). KHÔNG được trừ điểm `coherence` vì các khối độc lập không nối với nhau; ngược lại, phải **trừ điểm nếu xuất hiện từ nối dẫn dắt** HOẶC **chèn thừa dòng trống bên trong cùng một văn bản làm tách {{ docs | length }} văn bản thành 3–5 khối rời**.
   {% endif %}
4. **Bước 4 — Soát Độ trôi chảy & Định dạng (`fluency`)**:
   Kiểm tra chính tả, ngữ pháp (không rút gọn cụt ngữ pháp thiếu động từ liên kết/giới từ/danh từ đơn vị, không treo chủ ngữ, **không lặp từ/gõ nhầm như `"bị nêu bị cáo buộc"`**, không chép số lỗi gõ/mất đơn vị như `"800.000 1.000 mỗi ngày"`), dấu câu nhất quán, không viết tắt tùy tiện/không chuẩn mực (kể cả chép viết tắt phi chuẩn từ bản gốc như `VN`, `TQ`, `CS`, `CSVN`, `ĐCSVN`, `SN`, `NXB`, `GS`/`TS`/`BS`, `Công ty CP`, `H.Long Thành`, `ko`, `đc`... — bắt buộc viết đầy đủ trừ viết tắt quốc tế/khoa học thông dụng có trong bản gốc hoặc đã giải nghĩa dạng `Tên đầy đủ (VIẾT TẮT)`), không trộn ký tự ngoại lai không có trong bản gốc (chữ Hán/Trung, Hàn, Nhật, Cyrillic/Nga...), không chêm từ tiếng Anh ngoài bản gốc hoặc viết song ngữ gạch chéo/ngoặc kiểu `brain/não`, `brain (não)`, không dùng Markdown (`#`, `**`, `*`), không có chuỗi `\n` viết thô hay thực thể/thẻ HTML (`&#10;`, `&#13;`, `<br>`, `&amp;`...), tuân thủ quy tắc tiêu đề/bullet/ngôi kể của phong cách **{{ style }}**.

## THANG ĐIỂM NEO RÕ TỪNG MỨC (1.0 – 5.0, BƯỚC 0.5)
- **5.0 (Xuất sắc tuyệt đối)**: Không phát hiện bất kỳ lỗi nào ở tiêu chí đó (nếu `issues` có lỗi thuộc tiêu chí nào, điểm tiêu chí đó **không được là 5.0**).
- **4.5 (Tốt, đạt chuẩn cao)**: Đáp ứng đầy đủ yêu cầu, trung thực hoàn toàn, chỉ còn 1 điểm diễn đạt hơi cứng hoặc dư nhẹ 1 từ không ảnh hưởng nghĩa.
- **4.0 (Khá nhưng có lỗi nhẹ)**: Còn 1–2 lỗi nhẹ (bỏ sót 1 ý phụ, lặp từ nhẹ, 1 chỗ liên kết chưa mượt, hoặc 1 lỗi định dạng nhỏ); **KHÔNG** có lỗi bịa ý hay đổi lập trường.
- **3.0 – 3.5 (Trung bình / Chưa đạt ngưỡng 4.25)**: Có ít nhất 1 lỗi đáng kể (bỏ sót ý chính hoặc không trả lời rõ query; mạch văn lủng củng; hoặc **1 lỗi trung thực** như suy diễn nhẹ, nén lệch quan hệ bổ ngữ/chủ thể, thiếu nguồn phát ngôn, làm tròn số liệu).
- **1.0 – 2.5 (Kém)**: Sai sự thật nặng, bịa số liệu/chủ thể, đổi lập trường nghiêm trọng, sai hoàn toàn phong cách hoặc mất ý chính.

{{ style_guide }}
{% if learned_judge_memory %}

{{ learned_judge_memory }}
{% endif %}
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (lưu ý kiểm tra thêm khi chấm điểm G-Eval)
{{ user_note }}
{% endif %}

## YÊU CẦU ĐẦU RA (ĐÚNG THỨ TỰ JSON)
1. Điền **`extract_ok`** và **`extract_issue`** TRƯỚC: đánh giá Bản trích chọn có bỏ sót điều/khoản/ý trọng tâm, cắt cụt mệnh đề hay dính nhiễu OCR không (`true` + `""` nếu đạt; `false` + chỉ rõ chỗ thiếu/sai nếu cần sửa).
2. Điền **`issues`**: Liệt kê từng lỗi của Bản biên soạn theo mẫu `"[Tên tiêu chí] chỗ sai -> cách sửa ngắn gọn"` (nếu hoàn hảo trả về `[]`).
3. Điền **`summary`**: Nhận xét đối chiếu ngắn gọn cả Bản trích chọn và 4 tiêu chí Bản biên soạn.
4. Cuối cùng mới chốt 4 điểm số `relevance`, `coherence`, `consistency`, `fluency` nhất quán chặt chẽ với `extract_ok`, `issues` và `summary`.
