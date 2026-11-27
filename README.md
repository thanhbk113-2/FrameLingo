# Dịch chữ và hội thoại trong video

Ứng dụng web chạy cục bộ để nhận diện và dịch chữ xuất hiện trong video bằng AI vision. Ứng dụng tìm tiêu đề, lời thoại trong bong bóng/phụ đề và nhãn nhân vật, sau đó ghi bản dịch lên video. Lời thoại còn có thể xuất thành tệp SRT để chỉnh sửa riêng. Ứng dụng không nhận dạng giọng nói.

Tên và vị trí thư mục dự án có thể thay đổi. `run.bat` chuyển về thư mục chứa chính nó trước khi khởi chạy; file làm việc được lưu trong `workspace` cạnh `server.py`.

## Tính năng

- Tải video lên, chọn ngôn ngữ nguồn hoặc tự nhận diện, và chọn ngôn ngữ đích.
- Trích xuất khung hình định kỳ và thêm khung hình khi phát hiện chữ mới xuất hiện; tối đa 90 khung hình được đưa vào phân tích.
- Dịch tiêu đề, lời thoại và nhãn nhân vật bằng model vision.
- Tinh chỉnh vị trí và thời gian hiển thị bằng cách phân tích các khung hình video.
- Chỉnh sửa bản dịch tiêu đề và sửa nội dung/timecode lời thoại trong SRT trước khi xuất video.
- Ghi bản dịch lên video bằng bong bóng lời thoại bo góc gần vùng chữ gốc.
- Tải SRT lời thoại có nhãn người nói nếu nhận diện được.
- Tùy chọn dùng MP3 để thay âm thanh gốc hoặc trộn cùng âm thanh gốc.
- Hủy tác vụ đang phân tích hoặc xuất video.

## Yêu cầu

- Windows và Python 3.9 trở lên.
- FFmpeg và FFprobe. Cài bằng WinGet:

  ```powershell
  winget install ffmpeg
  ```

  Ứng dụng tự tìm một số bản FFmpeg cài bằng WinGet. Sau khi cài, hãy chạy lại ứng dụng.
- Một endpoint tương thích Anthropic Messages API và model có hỗ trợ ảnh.

Không cần cài thêm package Python; `requirements.txt` ghi nhận ứng dụng không có dependency Python bên ngoài.

## Khởi chạy

1. Giữ `server.py`, `index.html` và `run.bat` cùng nhau trong thư mục dự án.
2. Cài FFmpeg/FFprobe nếu máy chưa có.
3. Cấu hình AI trong giao diện hoặc qua file cấu hình/biến môi trường như phần bên dưới.
4. Bấm đúp `run.bat`. Trình duyệt tự mở tại <http://127.0.0.1:8765>.
5. Đóng cửa sổ `run.bat` để dừng ứng dụng.

Hoặc chạy từ PowerShell tại thư mục dự án:

```powershell
python server.py
```

Mặc định server chỉ lắng nghe trên máy hiện tại tại cổng `8765`. Có thể đổi cổng hoặc tắt tự mở trình duyệt:

```powershell
python server.py --port 9000
python server.py --no-browser
```

## Cấu hình AI

Ứng dụng đọc các biến cấu hình sau:

- `ANTHROPIC_BASE_URL`: URL gốc của endpoint, mặc định `https://api.anthropic.com`.
- `ANTHROPIC_MODEL`: tên model có hỗ trợ ảnh.
- `ANTHROPIC_AUTH_TOKEN` hoặc `ANTHROPIC_API_KEY`: token truy cập; có thể để trống nếu endpoint không yêu cầu.

Có thể đặt chúng trong mục `env` của `.claude/settings.local.json` hoặc `.claude/settings.json`, đặt thành biến môi trường, hoặc nhập trực tiếp tại **Cấu hình AI vision** trong giao diện. Không đưa token thật vào README hoặc commit/chia sẻ file cấu hình chứa token.

Ví dụ cấu hình cục bộ:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://your-endpoint.example",
    "ANTHROPIC_AUTH_TOKEN": "your-token",
    "ANTHROPIC_MODEL": "your-vision-model"
  }
}
```

Trong giao diện, chỉ bật xác nhận gửi khung hình nếu bạn đồng ý gửi nội dung video tới endpoint AI đã chọn.

## Quy trình dịch và xuất video

1. Chọn hoặc kéo thả video vào ứng dụng.
2. Chọn ngôn ngữ nguồn và ngôn ngữ đích. Mặc định là tiếng Trung sang tiếng Việt.
3. Kiểm tra cấu hình model vision, rồi bấm **Phân tích video**.
4. Sửa tiêu đề hoặc nội dung/timecode trong SRT nếu cần. Khi sửa SRT, giữ nguyên số lượng mục để lời thoại khớp với bong bóng đã nhận diện.
5. Tùy chọn tải MP3; chọn thay âm thanh gốc hoặc trộn với âm thanh gốc.
6. Bấm **Xuất video đã dịch** để xem hoặc tải MP4. Thay đổi SRT chỉ có hiệu lực trên video sau khi xuất lại.

SRT chỉ chứa lời thoại, theo dạng `[Tên người nói] Nội dung`. Nếu không xác định được người nói, SRT dùng nhãn tương ứng với ngôn ngữ đích.

Các ngôn ngữ hiện có: Tiếng Việt, Trung, Anh, Nhật, Hàn, Thái, Indonesia, Pháp, Tây Ban Nha, Bồ Đào Nha, Đức, Nga, Hindi và Ả Rập.

## Cấu trúc và dữ liệu

- `server.py`: web server, phân tích video, gọi AI và xuất video.
- `index.html`: giao diện web.
- `run.bat`: khởi chạy trên Windows.
- `requirements.txt`: ghi chú dependency Python.
- `workspace/`: video tải lên, khung hình trích xuất, SRT và video kết quả theo tác vụ.
- `graphify-out/`: dữ liệu và sơ đồ Graphify nếu đã tạo.

File trong `workspace/` có thể chứa video và dữ liệu nhạy cảm. Khi muốn dọn chúng, dừng ứng dụng trước rồi xóa các file cần thiết.

## Sơ đồ mã nguồn bằng Graphify

Nếu đã cài Graphify CLI, chạy tại thư mục dự án:

```powershell
graphify extract . --code-only
graphify export html
```

Sau khi cập nhật mã, chạy lại:

```powershell
graphify update .
graphify export html
```

Sơ đồ tương tác được tạo tại `graphify-out/graph.html`. `.graphifyignore` loại dữ liệu sinh ra, cấu hình cục bộ, tài liệu và hình ảnh. Graphify ở chế độ `--code-only` hiện phân loại `index.html` là tài liệu thay vì mã nguồn, nên sơ đồ chế độ này có thể chỉ gồm phần Python.
