## DỮ LIỆU KINH NGHIỆM THỰC TẾ TỪ NGƯỜI DUYỆT

{% if label_corrections %}
### 1. CÁC CA NGƯỜI DUYỆT ĐÃ SỬA HOẶC CHỐT NHÃN PHONG CÁCH ({{ label_corrections | length }} ca)
{% for c in label_corrections %}
- Bài `{{ c.stem }}`: AI đoán `{{ c.ai_guessed }}` -> Người duyệt chốt **`{{ c.human_approved }}`** | Trích đoạn: “{{ c.snippet }}”
{% endfor %}
{% else %}
### 1. CHƯA CÓ CA SỬA NHÃN PHONG CÁCH NÀO
{% endif %}

{% if edited_abstracts %}
### 2. CÁC BÀI ĐÃ DUYỆT / CHỈNH SỬA BẢN BIÊN SOẠN ({{ edited_abstracts | length }} bài)
{% for ex in edited_abstracts %}
- Bài `{{ ex.stem }}` (Phong cách: `{{ ex.human_approved }}`, {{ "Đa văn bản" if (ex.n_docs or 1) > 1 else "Đơn văn bản" }}, Compress={{ "%.0f" | format((ex.compress or 0.3) * 100) }}%, B/T={{ "%.0f" | format((ex.ratio_bt or 0.6) * 100) }}%){% if ex.edits_note %} — {{ ex.edits_note }}{% endif %}:
  Trích chọn: “{{ ex.extract_sample }}”
  Biên soạn chuẩn: “{{ ex.abstract_sample }}”
{% endfor %}
{% endif %}

{% if existing_rules and (existing_rules.label_rules or existing_rules.abstract_rules) %}
### 3. SỔ TAY QUY TẮC HIỆN CÓ (hãy giữ lại ý đúng, gộp bỏ ý trùng lặp và bổ sung quy tắc mới từ dữ liệu trên)
{% if existing_rules.label_rules %}
- Quy tắc nhãn cũ:
{% for r in existing_rules.label_rules %}
  * {{ r }}
{% endfor %}
{% endif %}
{% if existing_rules.abstract_rules %}
- Quy tắc biên soạn cũ:
{% for r in existing_rules.abstract_rules %}
  * {{ r }}
{% endfor %}
{% endif %}
{% endif %}

---

# NHIỆM VỤ: ĐÚC KẾT SỔ TAY QUY TẮC NGHIỆP VỤ RIÊNG

Dựa trên các ca thực tế mà người duyệt đã sửa nhãn và chốt bản biên soạn ở trên, hãy đúc kết thành **Sổ tay quy tắc ngắn gọn, sắc nét, dễ áp dụng** để chèn vào prompt ở các lần chạy sau.

## YÊU CẦU BẮT BUỘC
1. **Quy tắc phân loại nhãn (`label_rules`)** — tối đa **10** quy tắc (mỗi quy tắc 1 câu ngắn, cụ thể):
   - Tập trung vào các ranh giới thực sự hay bị nhầm giữa 5 phong cách (`sinh hoạt hằng ngày`, `hành chính - công vụ`, `khoa học`, `báo chí - công luận`, `chính luận`).
   - Nêu rõ dấu hiệu nhận biết -> chốt phong cách nào (ví dụ: *"Bài chia sẻ mẹo/kinh nghiệm cá nhân không mang tính tường thuật sự kiện mới -> gán `sinh hoạt hằng ngày`, không gán `báo chí - công luận`"*).
   - **KHÔNG viết quy tắc quá rộng đè lên phong cách thứ ba** (đặc biệt: khi phân biệt `sinh hoạt hằng ngày` / `báo chí - công luận` với `chính luận`, tuyệt đối không gom chung *"bài bàn luận hệ thống về khái niệm chính trị - xã hội / lý thuyết / mô hình thể chế"* vào `chính luận` mà quên loại trừ công trình nghiên cứu/giáo trình thuộc **`khoa học`**; không kéo sách/tài liệu lịch sử, lịch sử quân sự hay hồi ký xuất bản nhiều thập kỷ sau sự kiện vào `báo chí - công luận` vốn đòi hỏi **tính thời sự**; tách bạch **bài phỏng vấn báo chí (`PV:` – chuyên gia đăng báo) thuộc `báo chí - công luận`** với bài phổ cập kiến thức sức khỏe trên báo mạng thuộc **`khoa học`**; và tách bạch **bài phổ cập kiến thức / hướng dẫn cơ chế – kỹ thuật chuyên môn dùng giọng khẩu ngữ, xưng hô cá nhân thuộc `khoa học`** với **chuỗi tin nhắn lan truyền (`Copy fb`) / mẹo dân gian truyền miệng nguồn ẩn danh thuộc `sinh hoạt hằng ngày`**).
   - Không bịa quy tắc nếu dữ liệu chưa đủ căn cứ.
2. **Quy tắc biên soạn chung (`abstract_rules`)** — tối đa **8** quy tắc:
   - Rút ra từ xu hướng người duyệt thường sửa (cách cô đọng câu chữ, cách gom nhóm chi tiết liệt kê, giữ thuật ngữ/số liệu gốc, cách giữ văn phong tự nhiên không khô cứng).
   - Tuyệt đối KHÔNG viết quy tắc mâu thuẫn với chuẩn cứng của hệ thống (`B/T <= 70%`, không dùng Markdown, giữ nguyên dấu phẩy thập phân và số liệu gốc, không viết tắt tùy tiện, và bộ 3 quy tắc xử lý quan điểm nhạy cảm/gây tranh cãi: giữ nguyên không trung lập hóa quan điểm đấu tranh phù hợp chủ trương của Đảng; trình bày trung lập, thận trọng với cáo buộc chưa kiểm chứng/tin giả và quan điểm độc hại/gây tranh cãi/nhạy cảm hướng về các đối tượng khác không phải Việt Nam; chỉ trình bày phê phán, dẫn ngôi thứ ba + đặt ngoặc kép — không bịa thêm luận điểm ngoài bản gốc — đối với quan điểm độc hại, xuyên tạc của thế lực thù địch, phản động nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam).
3. **Quy tắc bổ sung theo từng phong cách (`style_rules`)** — tối đa **3** quy tắc/phong cách (để mảng rỗng `[]` cho phong cách chưa đủ mẫu).
4. **Tóm tắt (`summary`)** — 1–2 câu ngắn nêu các điểm cải thiện cốt lõi vừa rút ra.
