# Chạy Backend trên macOS và Windows

Dùng Python 3.11 64-bit. Source Backend, AI và checkpoint cần cùng phiên bản bàn giao.
Backend lưu PostgreSQL và ảnh WebP trên máy chủ. Chỉ Backend được xuất bản qua Cloudflare Tunnel.

## Cài lần đầu

Cài PostgreSQL, FFmpeg và WebP CLI từ nguồn chính thức hoặc package manager.
Trên Mac có thể dùng Homebrew: `brew install postgresql ffmpeg webp`.
Trên Windows cài PostgreSQL từ installer, ghi nhớ mật khẩu tài khoản quản trị;
thêm thư mục bin của FFmpeg và cwebp vào PATH rồi mở Terminal mới.
Các lệnh `ffmpeg -version`, `ffprobe -version`, `cwebp -version` phải chạy được.

Trong thư mục repo Backend:

| Bước | macOS | Windows PowerShell |
|---|---|---|
| Tạo môi trường | `python3.11 scripts/setup.py` | `py -3.11 scripts/setup.py` |
| Tạo DB và cấu hình | `.venv-portable/bin/python scripts/configure_local.py --admin TEN_USER_POSTGRES` | `.venv-portable\Scripts\python.exe scripts/configure_local.py` |
| Migration | `.venv-portable/bin/python scripts/local.py migrate` | `.venv-portable\Scripts\python.exe scripts/local.py migrate` |
| Kiểm tra | `.venv-portable/bin/python scripts/local.py check` | `.venv-portable\Scripts\python.exe scripts/local.py check` |
| Tạo tài khoản | `.venv-portable/bin/python scripts/local.py create-user --email EMAIL_CUA_BAN` | `.venv-portable\Scripts\python.exe scripts/local.py create-user --email EMAIL_CUA_BAN` |
| Chạy Backend | `.venv-portable/bin/python scripts/local.py run` | `.venv-portable\Scripts\python.exe scripts/local.py run` |

Homebrew thường dùng tên tài khoản macOS làm user quản trị PostgreSQL.
Script tạo DB hỏi mật khẩu qua lời nhắc ẩn, tạo role riêng và file `.env.local-deploy`.
Script dừng nếu file hoặc database/role đã tồn tại. Người đã có cấu hình giữ file đó và chạy migration.
Không sao chép môi trường `.venv` giữa hai máy.

Backend nghe `127.0.0.1:8000`, gọi AI ở `127.0.0.1:8001`.
Giữ Terminal chạy để đọc log; Ctrl+C dừng Backend. Cấu hình một worker vì worker video có bước khôi phục job khi khởi động.
Nếu dịch vụ đã chạy nền, dừng dịch vụ trước khi chạy bản foreground để tránh trùng cổng.

Mở Frontend bằng `http://127.0.0.1:5173`, đặt `VITE_AUTH_MODE=local` và
`VITE_API_BASE_URL=http://127.0.0.1:8000`. Chromium/Brave coi địa chỉ loopback là môi trường tin cậy;
kiểm tra cookie phiên khi sử dụng trình duyệt khác. Truy cập từ máy khác qua HTTPS domain.
Đăng ký email cần cấu hình SMTP riêng; tài khoản tạo bằng script dùng được khi chưa có SMTP.

## Lưu trữ và cập nhật

Mặc định ảnh ở `video-data/evidence`, video tạm ở `video-data/uploads`.
Để trống hoặc bỏ `EVIDENCE_BUCKET` để lưu filesystem. Sao lưu cả database và thư mục evidence.
File `.env.local-deploy`, SMTP key, tunnel token và database chứa thông tin riêng phải được giữ ngoài Git.

Khi cập nhật: kết thúc phiên đang chạy, dừng Backend, pull source,
cài lại dependencies nếu thay đổi, chạy migration rồi khởi động lại.
Khởi động AI bản cùng đợt trước Backend.
Máy Mac hiện có vẫn dùng được `scripts/run-local-backend.sh` và LaunchAgent cũ.

## Kết nối Frontend production qua domain

1. Trong `.env.local-deploy` đặt `PUBLIC_FRONTEND_URL=https://happybeans.cloud`,
   `CORS_ALLOWED_ORIGINS=https://happybeans.cloud,http://127.0.0.1:5173`.
2. Chạy AI, Backend; kiểm tra `http://127.0.0.1:8000/readyz` có AI ONLINE.
3. Cài cloudflared chính thức. Chủ domain tạo tunnel riêng cho máy mới, cấp token qua kênh riêng.
   Trên Windows dùng lệnh connector mà dashboard Cloudflare cung cấp.
4. Chuyển route `api.happybeans.cloud` tới tunnel mới và service `http://127.0.0.1:8000`.
   Kết thúc các phiên cũ trước khi chuyển. Chỉ một máy phục vụ API production tại một thời điểm.
5. Kiểm tra `https://api.happybeans.cloud/readyz`. Frontend đã dùng domain API này nên tiếp tục gọi máy mới.
6. Chuyển database và evidence nếu cần giữ lịch sử; DB mới cần tài khoản mới.
   Cấu hình SMTP riêng nếu muốn gửi thư xác minh/đặt lại mật khẩu.

Máy phải thức và có mạng. Trên Windows có thể tạo Task Scheduler cho AI và Backend
bằng đường dẫn tuyệt đối tới python.exe, đối số scripts/local.py run và Start in là repo tương ứng.
Chỉ bật tự chạy sau khi chạy foreground thành công. Không đưa token vào source.
