## VĂN BẢN ĐÁNH SỐ
{{ units_listing }}

Thông tin văn bản: {{ docs | length }} văn bản gốc ({{ "đa văn bản" if (docs | length) > 1 else "đơn văn bản" }})
{% for d in docs %}
- Văn bản {{ d.n }}: {{ d.words }} từ
{% endfor %}

## CÂU TRUY VẤN (QUERY)
{{ query if query else "(Không có câu truy vấn)" }}

---

# NHIỆM VỤ KÉP: GÁN NHÃN PHONG CÁCH CHỨC NĂNG & TRÍCH CHỌN NỘI DUNG QUAN TRỌNG

Hãy đọc kỹ (các) văn bản gốc đã đánh số `[id]` ở trên và thực hiện đồng thời 2 phần trong cùng một JSON đầu ra:

## PHẦN 1: GÁN NHÃN PHONG CÁCH CHỨC NĂNG (`label`, `per_doc`, `confidence`, `reason`)

### 5 NHÃN HỢP LỆ (phải chọn đúng một chuỗi, viết thường, đúng dấu và khoảng trắng quanh gạch nối)
1. `sinh hoạt hằng ngày`
   - Loại văn bản: tâm sự, chia sẻ kinh nghiệm, quan điểm cá nhân (kể cả khi bàn về chính trị, xã hội, nghề nghiệp).
   - Dấu hiệu: ngôn ngữ tự nhiên đời thường, hầu như không có khuôn mẫu nghiêm ngặt, có thể lịch sự hoặc không, có thể xưng hô cá nhân ("tôi", "mình", "bạn"...), mang tính cá nhân hơn là đại diện tư tưởng.
2. `hành chính - công vụ`
   - Loại văn bản: nội quy, hướng dẫn, điều lệ, thủ tục, quyết định, thông tư, chỉ thị, văn bản pháp luật.
   - Dấu hiệu: có đề mục khuôn mẫu rõ ràng (căn cứ, điều, khoản, mục, quyền và nghĩa vụ, trách nhiệm thi hành).
3. `khoa học`
   - Loại văn bản: bài giảng, giáo trình, công trình nghiên cứu, bài viết phổ cập kiến thức (có thể về tự nhiên hoặc chính trị, xã hội).
   - Dấu hiệu: từ ngữ chuyên ngành rõ ràng, trình bày mạch lạc, giải thích khái niệm/phương pháp/kết quả. Bài phổ cập khoa học ngôn từ sinh động và gần gũi hơn (gần với phong cách báo chí - công luận), nhưng mục đích chính vẫn là phổ biến kiến thức chứ không phải đưa tin thời sự.
4. `báo chí - công luận`
   - Loại văn bản: tin tức, phóng sự, bài phản ánh, quảng cáo (bao gồm cả tin tức thời sự về chính trị hoặc khoa học).
   - Dấu hiệu: có tính thời sự, nêu bật tình hình, sự kiện mới, mốc thời gian, địa điểm, nhân vật, trích dẫn phát ngôn.
5. `chính luận`
   - Loại văn bản: diễn văn, bài phát biểu của lãnh đạo Đảng, Nhà nước; xã luận; bài tuyên truyền chính sách, chủ trương, quan điểm, đường lối; bài phân tích, phản biện xã hội; bài chống diễn biến hòa bình, bảo vệ nền tảng tư tưởng của Đảng.
   - Dấu hiệu: ngôn từ trang trọng, có sức biểu cảm và tác động thuyết phục, lập luận khẳng định chủ trương/quan điểm, kêu gọi hành động.

### QUY TẮC PHÂN BIỆT CÁC CẶP DỄ NHẦM
- **báo chí - công luận vs chính luận**: Báo chí tường thuật sự kiện, có mốc thời gian, địa điểm, nhân vật, trích lời. Chính luận lập luận để thuyết phục, khẳng định chủ trương/quan điểm, giọng đại diện, trang trọng.
- **khoa học vs báo chí - công luận**: Khoa học giải thích khái niệm, thuật ngữ, phương pháp, số liệu có hệ thống hoặc là sách/tài liệu nghiên cứu lịch sử, lịch sử quân sự, tiểu sử nhân vật lịch sử (không mang tính thời sự báo chí). Báo chí đưa tin, phóng sự, phản ánh sự kiện **có tính thời sự**, hoặc là **bài phỏng vấn báo chí trực tiếp (`PV:` / phóng viên hỏi – chuyên gia/nhân vật trả lời đăng báo, kể cả khi giải đáp kiến thức y tế/khoa học trước tin đồn dư luận)**. Ngược lại, bài phổ cập kiến thức sức khỏe/y học/dinh dưỡng đăng trên báo mạng (dù có tên báo, ngày đăng, chú thích ảnh minh họa hay trích ý kiến chuyên gia) nhưng **không tường thuật sự kiện thời sự, không có ca bệnh/nhân vật thực tế cụ thể và không phải bài phỏng vấn `PV:`** vẫn gán **`khoa học`**.
- **khoa học vs sinh hoạt hằng ngày**: Không gán máy móc theo giọng kể mạng xã hội lẫn theo đề tài sức khỏe:
  - **`khoa học`**: bài phổ cập kiến thức y học, sinh học, dinh dưỡng, chăm sóc trẻ hoặc hướng dẫn cơ chế vận hành – kỹ thuật chuyên môn có hệ thống (ví dụ giải thích cơ chế hormone `HGH`, giấc ngủ sâu `NREM`, `melatonin`, nhịp sinh học `circadian rhythm`, hoặc phân tích cơ chế và kỹ thuật sử dụng máy massage theo từng mục) **dù diễn đạt bằng giọng khẩu ngữ thân mật, xưng hô cá nhân (`"tôi"`, `"mình"`, `"các mẹ"`), chen câu đùa ngắn, emoji hay lỗi viết tắt (`kg`, `BN`)** vẫn căn cứ nội dung cốt lõi để gán `khoa học`.
  - **`sinh hoạt hằng ngày`**: bài chia sẻ trải nghiệm cá nhân/gia đình, mẹo dân gian truyền miệng, review, hoặc **chuỗi tin nhắn lan truyền trên mạng xã hội (`Copy fb`, kêu gọi *"gửi cho 10 người để cứu 1 người"*)** kể chuyện truyền miệng với nguồn dẫn ẩn danh (*"một bác sĩ nói..."*), thiếu thuật ngữ và cơ chế khoa học chuyên ngành (dù nói về chủ đề sức khỏe/bệnh tật).
- **sinh hoạt hằng ngày vs chính luận**: Cùng bàn chuyện xã hội/nghề nghiệp, nhưng sinh hoạt là tiếng nói và trải nghiệm cá nhân, lời lẽ đời thường; chính luận mang giọng đại diện cho quan điểm, đường lối.
- **khoa học vs chính luận**: Không gán máy móc theo **đề tài** (nói về Đảng/Nhà nước không tự động là `chính luận`) lẫn theo **hình thức sách in** (có tiêu đề đầu trang, đề mục đánh số hay chú thích `Văn kiện..., Nxb., Sđd, tr.` không tự động là `khoa học`, vì sách chính luận cũng in kèm chú thích). Phải căn cứ **mục đích cốt lõi và giọng văn**:
  - **`khoa học`**: giáo trình, bài giảng, công trình nghiên cứu/kỷ yếu hội thảo tập trung giải thích khái niệm, mô hình, cơ chế, phương pháp, số liệu chuyên ngành (kể cả đề tài chính trị – kinh tế – xã hội, đánh giá bước tiến và hạn chế lý luận) với giọng **khách quan, trung tính**, ít biểu cảm.
  - **`chính luận`**: diễn văn, bài phát biểu lãnh đạo, xã luận, bài/sách tuyên truyền chủ trương/đường lối, xây dựng Đảng, phân tích–phản biện xã hội hoặc chống diễn biến hòa bình, bảo vệ nền tảng tư tưởng dùng ngôn từ **trang trọng, giàu sức biểu cảm và tác động thuyết phục**, khẳng định lập trường/cảnh báo nguy cơ (*"Đảng ta"*, *"sự tồn vong của chế độ"*, *"thế lực thù địch chống phá"*, *"trách nhiệm trước giai cấp và dân tộc"*...).
- **hành chính - công vụ vs khoa học**: Hành chính có tính quy phạm, thủ tục, điều khoản; khoa học là luận giải tri thức.

### QUY TẮC ĐA VĂN BẢN (NHÃN)
- Phân loại phong cách cho từng văn bản gốc (`per_doc`).
- Nếu các văn bản cùng phong cách: chọn phong cách chung đó.
- Nếu khác phong cách: cộng tổng số từ theo từng phong cách và chọn phong cách chiếm đa số (nhiều từ nhất).
- Nếu một văn bản không thật rõ ràng, hãy gán phong cách **gần nhất**, không bỏ trống.
- Đánh giá mức độ chắc chắn (`confidence`): `cao` (rõ ràng), `trung_binh` (hơi giao thoa giữa 2 phong cách), hoặc `thap` (rất mơ hồ, cần người duyệt kiểm tra kỹ).

{% if learned_label_memory %}
{{ learned_label_memory }}
{% endif %}

---

## PHẦN 2: TRÍCH CHỌN NỘI DUNG QUAN TRỌNG (`selections`, `note`)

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
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến gán nhãn phong cách và trích chọn câu)
{{ user_note }}
{% endif %}
