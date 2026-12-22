---
name: tomtat-batch
description: Quy trình xử lý hàng loạt file .docx trực tiếp bằng Agent (không gọi Gemini API) cho dự án TomTatBienSoan. Kích hoạt khi người dùng yêu cầu làm các file mới trong input/, sửa hàng loạt file lỗi/cảnh báo, hoặc chạy theo lô (batch_01, batch_02...).
---

# Quy trình Tóm tắt – Biên soạn Hàng loạt (Zero-API)

Sử dụng công cụ cục bộ `scripts/agent_batch.py` để xử lý 10–150 file `.docx` trực tiếp mà **không tốn API key/RPD** và **tối ưu quota hội thoại**.

## 1. Quy trình 3 bước chuẩn cho mỗi lô

1. **Chuẩn bị & chia lô (0 token, chạy 1 lần đầu đợt):**
   ```powershell
   .venv\Scripts\python.exe scripts\agent_batch.py prepare --mode pending
   ```
   *(Dùng `--mode fix-warnings` để gom các file nháp còn cảnh báo, hoặc `--mode all-todo` cho toàn bộ file chưa xuất.)*
   - Script tự chạy `inspect` cục bộ, tách riêng danh sách file nghi hủy, và tạo các gói gọn tại `work/_agent_batches/batch_01.txt`, `batch_02.txt`, ... (~12.000–15.000 từ / tối đa 10 file mỗi lô).

2. **Đọc 1 file packet và viết 1 file JSON kết quả cho cả lô:**
   - Đọc `work/_agent_batches/batch_XX.txt` bằng `read_file`.
   - Ghi toàn bộ kết quả của lô vào `work/_agent_batches/batch_XX_out.json` theo đúng cấu trúc:
     ```json
     {
       "S86180": {
         "style": "khoa học",
         "confidence": "cao",
         "label_reason": "Giải thích ngắn gọn lý do gán nhãn.",
         "selections": {"1": [19, 21, 22]},
         "abstract": "Văn bản thuần cho ô Word...",
         "note": "Ghi chú ngắn cho mốc version"
       }
     }
     ```
   - Nếu chỉ sửa phần biên soạn (giữ nguyên trích chọn cũ): đặt `"keep_extract": true` và bỏ `"selections"`.

3. **Kiểm chứng cơ học & lưu nháp:**
   ```powershell
   .venv\Scripts\python.exe scripts\agent_batch.py apply work\_agent_batches\batch_XX_out.json --strict
   ```
   - Mặc định lưu ở trạng thái **`đã có nháp` (`da_co_nhap`)** để người dùng duyệt tay trên Web UI (`127.0.0.1:8765`). Chỉ thêm cờ `--export` khi người dùng yêu cầu rõ xuất thẳng `.docx`.
   - Nếu còn 1–2 file báo `[FIX]` (vượt `ratio`, `too_short`, `numbered_sequence_gap`, `number_missing`...): sửa đúng các file đó trong `batch_XX_out.json` rồi chạy lại `apply --strict` tới khi **0 lỗi / 0 cảnh báo**.

## 2. Xử lý đợt lớn (50–150 file) tiết kiệm quota tối đa

- **KHÔNG** xử lý dồn 10–15 lô trong cùng một lịch sử hội thoại dài (gây phình ngữ cảnh theo cấp số nhân) và **KHÔNG** dùng `/teamwork` swarm.
- Khi người dùng giao *"Làm hết các file mới trong input"* với nhiều lô (`batch_01`..`batch_12`):
  1. Chạy `prepare` 1 lần ở hội thoại chính.
  2. Xử lý từng lô (hoặc ủy quyền mỗi lô cho 1 subagent `self` mới, chạy tuần tự 1–2 lô/lượt, mỗi subagent chỉ đọc đúng `batch_XX.txt` → ghi `batch_XX_out.json` → chạy `apply --strict` → kết thúc). Mỗi lô chỉ tốn **2–3 lượt gọi** trên ngữ cảnh sạch.
  3. Cuối cùng chạy `scripts/agent_batch.py status` để báo cáo tổng kết cho người dùng vào Web UI duyệt.

## 3. Quy tắc nghiệp vụ bắt buộc (5 phong cách & kiểm tra cơ học)

### Ngưỡng cơ học bắt buộc đạt ngay lần đầu
- **Câu truy vấn (`Query:`) — ƯU TIÊN HÀNG ĐẦU KHI CÓ:** Nếu file có `Query: ...`, BẮT BUỘC đối chiếu từng vế/câu hỏi con của `Query:` ở **cả Bản trích chọn (`selections`/`excerpts`) lẫn Bản biên soạn (`abstract`)**: phủ đầy đủ mọi khía cạnh có trong văn bản gốc (không bỏ sót vế cuối, không chọn tiêu đề rỗng thiếu thân bài), tuân thủ tuyệt đối yêu cầu loại trừ (*"bỏ thông tin phụ"*...), và **tuyệt đối không** đánh đổi độ bám sát câu truy vấn để kéo thông tin ngoài truy vấn tăng ROUGE-2.
- **Trích chọn (`selections` và tùy chọn `excerpts`):**
  - Mục tiêu `Compress (T/G)` (tối ưu ROUGE-2 F1): **16%–35%** (lý tưởng ~26%, bài ngắn `< 1.000` từ có thể tới 45%); với **bài vừa/dài (`>= 1.200` từ)** tự kẹp mục tiêu quanh **~300–420 từ** (bài rất dài `>= 3.000` từ giữ sát **12%–15%**, luôn trên sàn cứng 10%) — tuyệt đối không chọn lan man 38%–45% (500–2.000+ từ) làm tụt mạnh Precision của ROUGE-2 F1. Ưu tiên giữ câu mở đầu/luận đề chính và nêu kèm tên sách/mục tương ứng với bài danh sách.
  - **Không nhất thiết phải chọn cả câu:** Nếu chọn trọn câu là hợp lý thì chỉ cần đưa `id` vào `selections`. Nếu trong một câu dài/câu ghép có phần không phải ý chính (vế dẫn dắt, bình luận phụ, ví dụ rườm rà), có thể khai báo thêm `"excerpts": {"1": {"9": ["đoạn ý chính nguyên văn...", "."]}}` để chỉ giữ phần ý chính nguyên văn 100% đúng thứ tự gốc và bảo toàn dấu chấm cuối câu (hệ thống tự ghép sát không thừa dấu cách).
  - **Đề mục & chuỗi số (`[H]` và `seqs=[...]`):** Luôn giữ đủ các mục từ `1.`/`I.`/`Khoản 1` trở đi trong chuỗi đánh số (không nhảy cóc bỏ `1., 2.` để bắt đầu từ `3.`, và **không dừng sớm ở 1–2 khoản/mục đầu rồi bỏ hết phần sau**; khi danh sách điều/khoản dày đặc vượt 50% từ, dùng `excerpts` trích lọc vế ý chính của từng khoản để phủ đều toàn bộ chuỗi; bỏ qua mọi nhiễu OCR như số trang lẻ, số trang đầu câu, tiêu đề đầu trang sách in dạng `KỶ YẾU...`/`TĂNG CƯỜNG...`/`Chương 2: NGHIÊN CỨU...`, chú thích cắt cụt, và dùng `excerpts` tách `spans` nguyên văn quanh nhiễu như `"87 Trải qua ... địch1."` → `["Trải qua ... địch", "."]`, `đã69 họp` → `["... đã", "họp ..."]`, `2013.79` → `["... 2013."]`, `công tácKỶ YẾU...` → `["... công tác"]`, `sựChương 2: NGHIÊN CỨU...` → `["... sự"]` không gắn `.` vào nửa câu bị ngắt trang). `apply` sẽ tự gọi `ensure_extract_headings` bổ sung đề mục cha còn thiếu.
  - Đa văn bản (`M...`): mỗi văn bản gốc phải có câu đại diện.
- **Biên soạn (`abstract`):**
  - **Đếm từ theo từng tiếng (âm tiết)** tách khoảng trắng. Nhắm **50%–58%** số từ trích chọn (khung an toàn `48%–60%`, trần cứng **`<= 70%`**, tránh `< 40%` bị `too_short`).
  - **Đúng thứ tự các ý trong văn bản gốc**, trung thực 100%, không bịa số liệu/ý mới/tổng số ngoài gốc, tái sử dụng thuật ngữ cốt lõi của bản gốc (giữ `BARTScore >= -2.56`, mục tiêu `-0.9` đến `-1.3`).
  - **Chống lệch nghĩa khi rút gọn:** Không nén câu làm lệch quan hệ bổ ngữ/mục đích/mẫu số so sánh; không lược mất từ tình thái/lượng từ/động từ định hướng (`có thể`, `cần`, `phải`, `cam kết sẽ`, `một số`, `tăng`/`giảm`); không treo chủ ngữ hay cắt cụt ngữ pháp; luôn đối chiếu nhanh từng câu sau khi rút gọn với bản gốc.
  - **Văn bản thuần cho ô Word:** KHÔNG Markdown (`**`, `#`, `__`), KHÔNG viết thô `\n` hay HTML (`<br>`, `&#10;`), KHÔNG chêm chữ ngoại lai/tiếng Anh không có trong gốc (`brain (não)`), giữ nguyên số liệu và **dấu phẩy thập phân** (`18,5%`) đúng như bản gốc.
  - **Đa văn bản (`M...`):** Chia thành **đúng `N` khối** tương ứng `N` văn bản gốc cách nhau đúng 1 dòng trống (`\n\n`); bên trong cùng 1 văn bản chỉ dùng xuống dòng đơn (`\n`), tuyệt đối KHÔNG chèn dòng trống bên trong cùng 1 văn bản và KHÔNG thêm cụm từ nối dẫn dắt (*"Trong chia sẻ khác"*, *"Bên cạnh đó"*, *"Ngoài ra"*, *"Văn bản 2:"*...).

### 5 nhãn phong cách hợp lệ (viết thường chính xác)
1. **`sinh hoạt hằng ngày`**: Ngôi thứ ba trung tính (không dùng *tôi/mình/em*), **CẤM bullet/gạch đầu dòng/đánh số đầu dòng**, **CẤM dòng tiêu đề**; chỉ viết đoạn văn hoàn chỉnh, bỏ emoji/hashtag. *(Với quan điểm nhạy cảm/gây tranh cãi hướng về đối tượng khác không phải Việt Nam chỉ trình bày trung lập, thận trọng; CHỈ khi mang nội dung độc hại, phản động, xuyên tạc nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam mới áp dụng quy tắc phê phán ở ngôi thứ ba bên dưới.)*
2. **`hành chính - công vụ`**: Giữ cấu trúc khuôn mẫu, **nên dùng tiêu đề và bullet `- `**; nêu rõ chủ thể, quyền/nghĩa vụ, điều kiện, ngoại lệ, số hiệu văn bản, mốc thời gian và thuật ngữ pháp lý (*phải, được, không được, có trách nhiệm*).
3. **`khoa học`**: Đúng thứ tự ý bản gốc, **nên chia đề mục rõ ràng + bullet `- `** (tránh viết dồn 1 khối dài); giữ nguyên số liệu không làm tròn, tách bạch giả thuyết với kết luận, tương quan với nhân quả, thuật ngữ nhất quán.
4. **`báo chí - công luận`**: **CẤM bullet/gạch đầu dòng/đánh số**, **CẤM dòng kết thúc bằng `:` rồi xuống dòng**; chỉ dùng đoạn văn hoàn chỉnh (có thể có 1 dòng tiêu đề báo ở đầu), đưa thời gian/địa điểm lên đầu, tách bạch sự kiện và phát ngôn. *(Quan điểm độc hại/nhạy cảm hướng về đối tượng khác không phải Việt Nam hoặc cáo buộc chưa kiểm chứng chỉ trình bày trung lập, thận trọng; CHỈ khi chứa luận điệu độc hại, phản động, xuyên tạc nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam mới áp dụng quy tắc phê phán bên dưới.)*
5. **`chính luận`**: **CẤM bullet/gạch đầu dòng** (dùng mẫu *"Một là, ... Hai là, ..."* khi liệt kê chủ trương/giải pháp/luận điểm); mở đầu bằng câu dẫn. Với quan điểm đấu tranh phù hợp chủ trương của Đảng/Nhà nước thì giữ nguyên luận đề/lập trường/mạch phản bác, **không chuyển thành trung lập**, giữ đúng cụm từ chỉ đạo; với quan điểm độc hại/nhạy cảm hướng về đối tượng khác không phải Việt Nam chỉ trình bày trung lập, thận trọng; **CHỈ** với quan điểm độc hại, phản động, xuyên tạc nhắm **trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** mới áp dụng quy tắc tách bạch và phê phán ở ngôi thứ ba dưới đây.

### Quy tắc phân biệt các cặp phong cách dễ nhầm khi gán nhãn (BẮT BUỘC)
- **`báo chí - công luận` vs `khoa học`**: Bài **phỏng vấn báo chí trực tiếp (`PV:` / phóng viên hỏi – chuyên gia trả lời đăng báo)** dù giải đáp kiến thức y học/khoa học trước tin đồn dư luận vẫn gán **`báo chí - công luận`**. Ngược lại, bài phổ cập kiến thức sức khỏe/y học/dinh dưỡng đăng trên báo mạng nhưng không gắn sự kiện thời sự, không có ca bệnh/nhân vật thực tế cụ thể và không phải bài phỏng vấn `PV:` thì vẫn gán **`khoa học`**.
- **`khoa học` vs `sinh hoạt hằng ngày`**: Bài phổ cập kiến thức sinh học, y học, dinh dưỡng hoặc hướng dẫn cơ chế – kỹ thuật chuyên môn có hệ thống (như cơ chế hormone `HGH`/`NREM`/`circadian rhythm`, nguyên lý vận hành và kỹ thuật dùng máy massage) **dù viết bằng giọng khẩu ngữ thân mật, xưng hô cá nhân (`"tôi"`, `"mình"`, `"các mẹ"`), chen câu đùa/emoji hay viết tắt (`kg`, `BN`)** vẫn gán **`khoa học`**. Ngược lại, **chuỗi tin nhắn lan truyền (`Copy fb`, kêu gọi gửi tiếp cho 10 người)**, bài kể chuyện truyền miệng/trải nghiệm cá nhân, hay mẹo dân gian đời thường thiếu thuật ngữ/cơ chế khoa học chuyên ngành và chỉ dẫn nguồn ẩn danh (*"một bác sĩ nói..."*) dù nói về sức khỏe/bệnh tật vẫn gán **`sinh hoạt hằng ngày`**.

### Xử lý thông tin, quan điểm nhạy cảm, gây tranh cãi và phản động (BẮT BUỘC)
Áp dụng cho **mọi phong cách** (đặc biệt hay gặp ở `chính luận`, `báo chí - công luận`, `sinh hoạt hằng ngày`) — phân biệt chặt **3 nhóm**:
1. **Bước kiểm tra trước khi biên soạn (xác định đúng nhóm và đúng đối tượng):**
   - **Nhóm 1 — Nhận định, cáo buộc chưa được kiểm chứng chính thức, nghi ngờ là tin giả, HOẶC quan điểm độc hại, gây tranh cãi, nhạy cảm hướng về các đối tượng khác KHÔNG phải Việt Nam** (chính phủ/đảng phái/nhân vật/vấn đề quốc tế không nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam): **CHỈ trình bày một cách trung lập, thận trọng** và dẫn rõ chủ thể phát ngôn ở ngôi thứ ba; TUYỆT ĐỐI KHÔNG dùng giọng/cụm dẫn phê phán gay gắt (`"xuyên tạc rằng"`, `"quy chụp"`, `"phản động"`...).
   - **Nhóm 2 — Quan điểm đấu tranh phù hợp với chủ trương của Đảng Cộng sản Việt Nam và Nhà nước Việt Nam**: **GIỮ NGUYÊN** lập trường, sắc thái và mạch phản bác, **KHÔNG chuyển thành trung lập** (nếu bản nháp AI bị trung lập hóa thì phải sửa lại).
   - **Nhóm 3 — Quan điểm độc hại, xuyên tạc của các thế lực thù địch, phản động nhắm TRỰC TIẾP vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** (xuyên tạc lịch sử Việt Nam, bôi nhọ Đảng Cộng sản Việt Nam, Nhà nước Việt Nam, chế độ xã hội chủ nghĩa tại Việt Nam hoặc kích động chống phá Việt Nam): **CHỈ với nhóm này** mới áp dụng nghiêm ngặt các mục 2–4 dưới đây.
2. **Bắt buộc tách bạch và phê phán ở ngôi thứ ba (CHỈ cho Nhóm 3 — nhắm trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam):**
   - Mọi luận điểm xuyên tạc phải dẫn ở **ngôi thứ ba**, gắn rõ chủ thể phát ngôn xuyên suốt từ **câu mở đầu**, **các vế liệt kê (`"Một là... Hai là... Ba là..."`)** đến **câu kết**; tuyệt đối KHÔNG để bất kỳ câu nào **"tuột" chủ ngữ dẫn** thành lời khẳng định sự thật.
   - **Định khung phê phán cô đọng (tối đa 1–2 cụm trong cả bài — bảo vệ G-Eval & BARTScore):** Chỉ dùng 1–2 cụm dẫn phê phán sắc nét (`"xuyên tạc rằng"`, `"quy chụp"`, `"quy kết chủ quan"`, `"cáo buộc phiến diện"`, `"gán ghép"`, `"phủ nhận vô căn cứ"`, `"cổ súy..."`, `"kêu gọi mang tính kích động..."`) ở câu mở đầu định khung và/hoặc luận điểm xuyên tạc trọng tâm (không chỉ dùng `"lập luận rằng"` hay `"nhận định"` toàn bài, nhưng **KHÔNG nhồi lặp dày ≥ 3 cụm phê phán nặng ở mọi câu**, **KHÔNG đặt từ phê phán nặng ở dòng tiêu đề** và **KHÔNG gán oan** cho bài học thuật/lịch sử khách quan hay bình luận chung; các câu sau dẫn ngôi thứ ba gọn, sát nguồn như `"tác giả cáo buộc"`, `"bài viết cho rằng"`, `"theo tác giả"`...).
   - Đặt trong dấu ngoặc kép (`"..."`) các cụm từ, khẩu hiệu mang tính quy chụp hoặc nhạy cảm lấy từ bản gốc (ví dụ: `"chế độ toàn trị"`, `"độc quyền chân lý"`, `"ách độc tài"`...).
3. **Giữ nguyên yêu cầu chất lượng chấm điểm:**
   - Chỉ giữ khoảng cách bằng 1–2 khung phê phán cô đọng, dẫn lời ngôi thứ ba sát nguồn và ngoặc kép; **KHÔNG** tự bịa thêm luận điểm phản bác hay kiến thức ngoài văn bản gốc và không rải dày từ đánh giá chủ quan ngoài bản gốc (để giữ `BARTScore` và `G-Eval consistency`).
   - Vẫn bám sát từ ngữ gốc, đủ ý chính bản trích chọn, đúng định dạng theo phong cách đã gán và đạt tỉ lệ độ dài `B/T <= 70%`.
4. **Bước tự rà soát (self-check) trước khi ghi `batch_XX_out.json`:**
   - Đọc lại **từng câu độc lập** trong bản biên soạn (đặc biệt là câu mở đầu, các vế `"Một là... Hai là..."` và câu kết). Với nội dung chống phá trực tiếp Đảng Cộng sản Việt Nam và Nhà nước Việt Nam, nếu câu nào đọc tách riêng có vẻ khẳng định sự thật hoặc đồng tình với quan điểm phản động thì bắt buộc viết lại ngay để gắn chủ thể và ngoặc kép; đồng thời bảo đảm mật độ cụm phê phán ngoài bản gốc `≤ 2`, không đặt từ phê phán ở tiêu đề, không trung lập hóa Nhóm 2 và không phê phán hóa Nhóm 1 (đối tượng ngoài Việt Nam / bài học thuật, bình luận chung).
