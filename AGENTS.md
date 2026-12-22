# TomTatBienSoan — Quy tắc Chống Tái Diễn Lỗi (Regression Guard)

Mọi phiên làm việc, sửa lỗi (debug), hoặc nâng cấp trong repo `d:\TomTatBienSoan` PHẢI tuân thủ quy trình khóa lỗi dưới đây để lỗi đã sửa không bao giờ tái diễn.

## 1. Tài liệu & Bộ kiểm tra Bắt buộc
- **Sổ lỗi & Invariant**: [docs/KNOWN_BUGS.md](docs/KNOWN_BUGS.md) — **Bắt buộc đọc** các mục liên quan trước khi sửa code ở module tương ứng.
- **Bộ test hồi quy chuyên biệt**: [tests/regressions/](tests/regressions/) (chia theo miền: `test_llm_gemini.py`, `test_llm_openai_compat.py`, `test_pipeline_checks.py`, `test_services_web.py`, `test_memory_suspicious.py`, `test_updater_scripts.py`, cùng với `tests/test_*.py`).
- **Script kiểm tra nhanh**: `.agents/verify_guard.py` (kiểm tra cú pháp Python, ES module imports/syntax JS, CSS `@import`, `config.yaml`, tham chiếu tĩnh HTML, khuôn mẫu proxy).

## 2. Quy trình Bắt buộc Khi Fix Một Lỗi
1. **Tìm nguyên nhân gốc (Root Cause) & Xác định Invariant**: Không vá triệu chứng tạm thời; phải xác định điều kiện bất biến cần giữ vĩnh viễn.
2. **Viết Test Hồi Quy (Regression Test)**:
   - Thêm test tái hiện đúng điều kiện gây lỗi vào file đúng miền trong `tests/regressions/` (hoặc file test module tương ứng nếu phù hợp).
   - Nếu lỗi nằm ở tầng config (`config.yaml`), batch (`.bat`), HTML/JS (`web/static`), hoặc `updater.py`, phải viết test hợp đồng / cú pháp / mô phỏng I/O thay vì bỏ qua test.
3. **Cập nhật `docs/KNOWN_BUGS.md`**:
   - Ghi nhận mục `BUG-XXX` mới gồm: Ngày, File/Symbol, Triệu chứng, Nguyên nhân gốc, Bất biến cần bảo vệ (Invariant), và tên hàm test bảo vệ.
4. **Chạy Kiểm Chứng Toàn Bộ Sau Lần Sửa Cuối**:
   - Chạy guard nhanh: `.venv\Scripts\python.exe .agents\verify_guard.py`
   - Chạy toàn bộ test suite: `.venv\Scripts\pytest.exe -q`
   - Tuyệt đối không xóa, skip, hoặc nới lỏng assertion của test cũ nếu người dùng không yêu cầu đổi nghiệp vụ.

## 3. Các Bất Biến Cốt Lõi Của Dự Án (Tóm tắt)
- `api_keys.txt` luôn ưu tiên hơn biến môi trường `.env` (`GEMINI_API_KEY`).
- Chu kỳ reset quota ngày tính theo **00:00 Pacific Time (`15:00` giờ VN)**.
- Lỗi `429` hết RPD ngày (`requests per day` / `daily` / `quota_limit_value=0`) khóa ngay cặp `(key, model)` ở lần đầu tiên (không chờ 3 lần) tới `15:00` giờ VN (BUG-066); lỗi `429` RPM/TPM tạm thời chỉ đặt cooldown (đủ 3 lần mới khóa); lỗi `401/403` loại key khỏi toàn bộ `models_chain`.
- `updater.py` không bao giờ báo có bản cập nhật mới khi commit local mới hơn `origin/main` (`_is_git_ancestor`), và ZIP update tuyệt đối bảo vệ `PROTECTED_ENTRIES` (`input`, `output`, `work`, `.venv`, `.env`, `api_keys.txt`), `config.local.yaml` cùng dữ liệu cục bộ của thư mục Proxy đơn nhất `tools/gemini-web-proxy/{proxy*.env,cookies*/}` (`BUG-109`).
- `setup.bat` tránh bọc khối lệnh chứa biến đường dẫn trong `if (...)` dễ văng `cmd.exe` khi gặp dấu ngoặc; `khoi_dong.bat` không chặn khởi động bằng auto-update đồng bộ.
- `B/T <= 70%` (`abstract.ratio_limit = 0.70`, `allow_longer_below_words = 0`) luôn là bất biến ở tầng kiểm tra độ dài biên soạn.
- Quy trình và prompt biên soạn/chấm điểm/skill (`prompts/{system,abstract,judge,distill_rules}.md`, `prompts/styles/{chinh-luan,bao-chi,sinh-hoat}.md`, `.agents/skills/tomtat-batch/SKILL.md`) luôn phân biệt chặt 3 nhóm thông tin/quan điểm nhạy cảm, gây tranh cãi (BUG-087, BUG-107, BUG-151): (1) nhận định/cáo buộc chưa kiểm chứng, nghi tin giả **và** quan điểm độc hại, gây tranh cãi, nhạy cảm hướng về các đối tượng khác **không phải Việt Nam** (cũng như nghiên cứu học thuật/lịch sử khách quan hay bình luận chung không chống phá Đảng/Nhà nước) chỉ trình bày **trung lập, thận trọng** (không dùng giọng phê phán gay gắt); (2) quan điểm đấu tranh phù hợp chủ trương của Đảng **giữ nguyên**, không chuyển thành trung lập (nếu AI trung lập hóa thì phải sửa lại); (3) **CHỈ** các quan điểm độc hại, xuyên tạc của thế lực thù địch, phản động nhắm **trực tiếp vào Đảng Cộng sản Việt Nam và Nhà nước Việt Nam** mới trình bày phê phán cô đọng (tối đa **1–2 khung phê phán**, không lặp dày `≥ 3` cụm phê phán ngoài bản gốc và không đặt từ phê phán nặng ở dòng tiêu đề để tránh tụt G-Eval/BARTScore) và dẫn ở ngôi thứ ba xuyên suốt mọi câu/vế liệt kê + đặt cụm từ quy chụp trong ngoặc kép + không bịa luận điểm phản bác ngoài văn bản gốc + tự rà soát self-check từng câu độc lập trước khi xuất.
- Ngân sách trích chọn thích ứng theo độ dài văn bản (`compute_budget` + `estimate_rouge2` F1 chuẩn, BUG-151): bài ngắn nhắm ~`26%` (`16%–45%`); bài vừa/dài (`>= 1.200` từ) tự kẹp mục tiêu quanh `~360`–`420` từ (bài rất dài giữ sàn an toàn `>= 12%` trên sàn cứng `10%`, kèm cắt tỉa cục bộ mềm bảo vệ đề mục khi `>= 1.200` từ và tự động đồng bộ lại `units_data["budget"]` từ `cfg` tại mọi điểm nạp `units.json` trong pipeline/service) để tránh kéo dài `38%–45%` (`500–2.000+` từ) làm tụt mạnh Precision của ROUGE-2 F1.
- Xử lý song song tối đa `max_workers` (hiện là 3 trong `config.yaml` cho Google AI Studio Free Tier, chặn ở cả config/UI/API/CLI); riêng chế độ Multi-Account Proxy (`llm.provider: openai_compat`) được mở rộng theo số tài khoản độc lập thực tế tới `min(endpoint_count, MAX_PROXY_WORKERS=8)` với cô lập `in_flight <= 1`/tài khoản (BUG-100); pacing `(key, model)` đặt chỗ dưới `_key_lock` đảm bảo `<= 60/min_interval_s < rpm_limit` RPM/key bất kể số luồng (BUG-014), kèm giãn nhịp cổng toàn cục chống `429 QPS` và mạch ngắt bão `503` tiết kiệm RPD (BUG-027).
