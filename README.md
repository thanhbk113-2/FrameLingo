# Dịch chữ và hội thoại trong video

Web app chạy cục bộ: tải video → AI vision đọc và dịch tiêu đề, lời thoại, nhãn nhân vật → che chữ hội thoại cũ và hiển thị lời thoại trong bong bóng bo góc gần nhân vật, đồng thời xuất tệp SRT có nhãn người nói. Có thể sửa từng tiêu đề trong ô nhập và sửa lời thoại trực tiếp trong SRT; các bản sửa được dùng khi xuất lại video. Có thể thêm MP3 để thay hoặc trộn với âm thanh gốc. Ứng dụng không nhận dạng giọng nói.

## Chạy
1. Cài ffmpeg (một lần): `winget install ffmpeg`. Ứng dụng tự tìm bản Gyan cài bằng WinGet kể cả khi terminal VS Code chưa cập nhật PATH.
2. Chép cả thư mục này vào `auto-sub-video` (cùng chỗ với thư mục `.claude`).
3. Bấm đúp `run.bat` (hoặc chạy `python server.py`). Trình duyệt tự mở http://127.0.0.1:8765.
4. Ngôn ngữ mặc định là tiếng Trung → tiếng Việt (có thể đổi trong giao diện). Cấu hình endpoint và model AI có hỗ trợ ảnh, xác nhận gửi khung hình video tới endpoint, rồi phân tích video. Có thể sửa SRT trong giao diện, thêm MP3, chọn thay âm thanh gốc hoặc trộn âm thanh, rồi xuất video.

## Dịch bằng AI
Tự đọc `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL` trong `.claude/settings.json`
(mục `env`) hoặc biến môi trường. Model cần hỗ trợ ảnh. Các khung hình được gửi tới endpoint đã cấu hình để nhận dạng và dịch tiêu đề nổi bật, hội thoại và nhãn nhân vật; watermark và chữ nền không liên quan được bỏ qua.

## Lưu ý
- Ứng dụng lấy tối đa 24 khung hình đại diện cho phân tích. Nếu model không hỗ trợ ảnh, endpoint sẽ báo lỗi.
- SRT chỉ chứa lời thoại, mỗi mục có dạng `[Tên nhân vật] Bản dịch` cùng timecode. Title và nhãn nhân vật được ghi trực tiếp lên video.
- Chữ trên bong bóng dùng Segoe UI Bold (Microsoft YaHei Bold cho chữ CJK). Lời thoại dài và nhãn nhân vật tự xuống dòng; bong bóng co giãn trong giới hạn khung hình và cỡ chữ tự điều chỉnh để không tràn ra ngoài. Sửa SRT không đổi video đã xuất; cần xuất video lại để áp dụng.
- Khi sửa SRT, giữ nguyên số mục lời thoại để chúng khớp với vị trí bong bóng đã nhận diện. Thời lượng MP3 được cắt theo thời lượng video; MP3 ngắn hơn sẽ kết thúc tự nhiên.
- File xử lý nằm trong `workspace/jobs/`; xóa thư mục `workspace` khi muốn dọn.
