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
   - Dấu hiệu: ngôn ngữ tự nhiên đời thường, hầu như không có khuôn mẫu nghiêm ngặt, có thể xưng hô cá nhân ("tôi", "mình", "bạn"...), mang tính cá nhân hơn là đại diện tư tưởng.
2. `hành chính - công vụ`
   - Loại văn bản: nội quy, hướng dẫn, điều lệ, thủ tục, quyết định, thông tư, chỉ thị, văn bản pháp luật.
   - Dấu hiệu: có đề mục khuôn mẫu rõ ràng (căn cứ, điều, khoản, mục, quyền và nghĩa vụ, trách nhiệm thi hành).
3. `khoa học`
   - Loại văn bản: bài giảng, giáo trình, công trình nghiên cứu, bài viết phổ cập kiến thức (có thể về tự nhiên hoặc chính trị, xã hội).
   - Dấu hiệu: từ ngữ chuyên ngành rõ ràng, trình bày mạch lạc, giải thích khái niệm/phương pháp/kết quả. Bài phổ cập khoa học ngôn từ sinh động, gần gũi hơn nhưng mục đích chính vẫn là phổ biến kiến thức chứ không phải đưa tin thời sự.
4. `báo chí - công luận`
   - Loại văn bản: tin tức, phóng sự, bài phản ánh, quảng cáo (bao gồm cả tin tức thời sự về chính trị hoặc khoa học).
   - Dấu hiệu: có tính thời sự, nêu bật tình hình, sự kiện mới, mốc thời gian, địa điểm, nhân vật, trích dẫn phát ngôn.
5. `chính luận`
   - Loại văn bản: diễn văn, bài phát biểu của lãnh đạo Đảng, Nhà nước; xã luận; bài tuyên truyền chính sách, chủ trương, quan điểm, đường lối; bài phân tích, phản biện xã hội; bài chống diễn biến hòa bình, bảo vệ nền tảng tư tưởng của Đảng.
   - Dấu hiệu: ngôn từ trang trọng, có sức biểu cảm và tác động thuyết phục, lập luận khẳng định chủ trương/quan điểm, kêu gọi hành động.

### QUY TẮC PHÂN BIỆT CÁC CẶP DỄ NHẦM
- **báo chí - công luận vs chính luận**: Báo chí tường thuật sự kiện, có mốc thời gian, địa điểm, nhân vật, trích lời. Chính luận lập luận để thuyết phục, khẳng định chủ trương/quan điểm, giọng đại diện, trang trọng.
- **khoa học vs báo chí - công luận**: Khoa học giải thích khái niệm, thuật ngữ, phương pháp, số liệu có hệ thống. Báo chí đưa tin sự kiện thời sự.
- **sinh hoạt hằng ngày vs chính luận**: Cùng bàn chuyện xã hội/nghề nghiệp, nhưng sinh hoạt là tiếng nói và trải nghiệm cá nhân, lời lẽ đời thường; chính luận mang giọng đại diện cho quan điểm, đường lối.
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
     - Nếu một câu có những phần **không phải ý chính** (vế dẫn dắt dài dòng, bình luận phụ, ví dụ minh họa thừa, chú thích rườm rà ở đầu/giữa/cuối câu): vẫn đưa `id` vào `ids`, đồng thời thêm mục vào `excerpts` dạng `{"id": <số>, "spans": ["đoạn ý chính nguyên văn 1", ...]}` để **chỉ giữ những phần là ý chính** (giữ đúng thứ tự gốc).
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
   - Lược bỏ các câu hoặc các phần trong câu mang tính dẫn dắt rườm rà, ý lặp lại, ý nhấn mạnh phụ, câu cảm thán vụn vặt, ví dụ minh họa dài, chú giải, hashtag; nếu cả câu đã cô đọng và hợp lý thì chọn trọn câu.
   - **Giữ trọn đề mục đánh số và đúng mạch từ mục `1.`:** Nếu văn bản có chuỗi đề mục/giai đoạn/bước đánh số (`1.`, `2.`, `3.`, `I.`, `II.`, `Phần 1`, `Bước 1`...):
     - Đã chọn câu nội dung hoặc gạch đầu dòng (`- ...`) thuộc mục nào thì BẮT BUỘC chọn kèm dòng đề mục/câu mở đầu của mục đó (tuyệt đối không để sót gạch đầu dòng mồ côi không rõ thuộc mục nào).
     - Không tùy tiện bỏ mất các mục mở đầu (`1.`, `2.`) để bắt đầu bản trích chọn từ `3.` hay nhảy cóc mục xen kẽ giữa mạch trình bày; khi cần gói gọn trong **{{ budget.extract_target_low }} - {{ budget.extract_target_high }} từ**, hãy giữ câu mở đầu cốt lõi của đủ các mục từ `1.` trở đi và lược bỏ các câu giải thích/ví dụ/lựa chọn phụ bên trong từng mục (tuyệt đối không chọn gần hết bài vượt quá 50% số từ).
   {% if (docs | length) > 1 %}
   - **Đa văn bản ({{ docs | length }} văn bản):** MỖI văn bản gốc đều phải có các đơn vị được chọn đại diện tương xứng với độ dài và tầm quan trọng của văn bản đó; không bỏ trống văn bản nào.
   {% endif %}
{% if user_note %}

## GHI CHÚ CỦA NGƯỜI DUYỆT (ưu tiên tuân thủ các yêu cầu liên quan đến gán nhãn phong cách và trích chọn câu)
{{ user_note }}
{% endif %}
