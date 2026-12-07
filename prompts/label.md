## DỮ LIỆU ĐẦU VÀO
{{ source_text }}

Thông tin văn bản: {{ docs | length }} văn bản gốc ({{ "đa văn bản" if (docs | length) > 1 else "đơn văn bản" }})
{% for d in docs %}
- Văn bản {{ d.n }}: {{ d.words }} từ
{% endfor %}

---

# NHIỆM VỤ: BƯỚC 1 - GÁN NHÃN PHONG CÁCH CHỨC NĂNG

Hãy đọc kỹ (các) văn bản gốc ở trên và xác định phong cách chức năng của từng văn bản cũng như nhãn chung cho toàn bài.

## 5 NHÃN HỢP LỆ (phải chọn đúng một chuỗi, viết thường, đúng dấu và khoảng trắng quanh gạch nối)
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

## QUY TẮC PHÂN BIỆT CÁC CẶP DỄ NHẦM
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

## QUY TẮC ĐA VĂN BẢN
- Phân loại phong cách cho từng văn bản gốc (`per_doc`).
- Nếu các văn bản cùng phong cách: chọn phong cách chung đó.
- Nếu khác phong cách: cộng tổng số từ theo từng phong cách và chọn phong cách chiếm đa số (nhiều từ nhất).
- Nếu một văn bản không thật rõ ràng, hãy gán phong cách **gần nhất**, không bỏ trống.
- Đánh giá mức độ chắc chắn (`confidence`): `cao` (rõ ràng), `trung_binh` (hơi giao thoa giữa 2 phong cách), hoặc `thap` (rất mơ hồ, cần người duyệt kiểm tra kỹ).

{% if learned_label_memory %}
{{ learned_label_memory }}
{% endif %}
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến gán nhãn phong cách)
{{ user_note }}
{% endif %}
