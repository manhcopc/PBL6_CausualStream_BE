# Triển khai Backend, PostgreSQL và AI trên Mac

Frontend production vẫn ở `https://happybeans.cloud` trên Vercel. Backend đã được xuất bản qua Cloudflare Tunnel tại `https://api.happybeans.cloud`. AI và PostgreSQL chỉ nghe trên máy Mac; route AI cũ trên Cloudflare còn được giữ tạm trong giai đoạn chuyển đổi.

## Dữ liệu khởi đầu

Đây là dự án mới: PostgreSQL local bắt đầu với **0 tài khoản và 0 phiên phân tích**. Không xuất CSV, `.dump`, hay mật khẩu từ Supabase; không nhập dữ liệu từ Render hoặc file SQLite cũ. Giữ nguyên các dịch vụ cũ cho tới khi frontend mới hoạt động, sau đó có thể tắt chúng theo quyết định của nhóm. File SQLite cũ đã có một bản sao riêng để tránh nhầm lẫn khi kiểm tra.

## PostgreSQL

Trên Mac đang triển khai, Homebrew đã cài PostgreSQL 19 và khởi động lúc đăng nhập. Cấu hình kết nối local dùng `peer` qua socket và SCRAM qua TCP `127.0.0.1`; không mở cổng 5432 trên router hay Cloudflare. Database mới `causalstream_local` và role ứng dụng đã được tạo. Mật khẩu ngẫu nhiên nằm trong `.env.local-deploy` (quyền 600, Git bỏ qua). Giữ file này riêng tư và sao lưu an toàn.

Trên máy khác với PostgreSQL mới và cấu hình peer tương tự, có thể chạy `python -m scripts.bootstrap_local_postgres` một lần từ thư mục Backend để tạo role, database và file cấu hình. Script từ chối ghi đè database hoặc file có sẵn.

Schema đã được tạo trên **database mới, rỗng**. Khi chạy lại migration sau các bản cập nhật:

```sh
cd product/backend
sh scripts/migrate-local-backend.sh
```

Migration `0010_session_owner_fk` đã liên kết `sessions.owner_id` với `users.id` trong database mới. Không có bước nhập dữ liệu cũ.

## Tài khoản khi chưa có SMTP

File `.env.local-deploy` đã đặt `AUTH_MODE=local`, `PUBLIC_FRONTEND_URL=https://happybeans.cloud`, `CORS_ALLOWED_ORIGINS` cho miền chính và frontend dev. Khi chưa cấu hình SMTP, đăng ký công khai và quên mật khẩu sẽ ẩn trên frontend. Quản trị viên có thể tạo tài khoản thử nghiệm trên Mac sau khi nạp file cấu hình:

```sh
cd product/backend
source .venv/bin/activate
set -a; . ./.env.local-deploy; set +a
python -m scripts.create_local_user --email you@example.com
```

Mật khẩu được nhập qua lời nhắc, không đặt trong câu lệnh hoặc lịch sử shell. Không cấp mật khẩu cho người khác qua chat. Khi có SMTP, đặt `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`; kiểm tra email xác minh và reset trước khi bật tự đăng ký cho người dùng.

## Chạy ba dịch vụ

AI chạy native với môi trường Python và checkpoint hiện có, một worker:

```sh
cd product/ai
source .venv-mps/bin/activate
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --workers 1
```

Backend trong cửa sổ terminal khác, cũng chỉ nghe nội bộ. Script đã nạp `.env.local-deploy`:

```sh
cd product/backend
sh scripts/run-local-backend.sh
```

Đặt `AI_SERVICE_URL=http://127.0.0.1:8001`, bỏ cặp `CLOUDFLARE_ACCESS_CLIENT_ID/SECRET` của đường AI công khai cũ. Kiểm tra `http://127.0.0.1:8001/healthz`, `http://127.0.0.1:8000/healthz`, `http://127.0.0.1:8000/readyz` và danh mục model. `/readyz` hiện báo trạng thái AI trong trường `ai_service`; cần kiểm tra trường đó là `ONLINE`.

Đã thử chạy AI và Backend cùng trên Mac: Backend `/readyz` báo `ai_service=ONLINE`; `GET /api/v1/models` trả hai model khả dụng (`full075`, `scratch110k`). AI đã suy luận trực tiếp với `full075` trên `video1.mp4` và trả bounding box cùng caption. Luồng video end-to-end từ Frontend qua Backend vẫn cần kiểm tra bằng một tài khoản local sau khi chuyển cấu hình Frontend.

### Tự khởi động trên Mac

Mac triển khai đã có bốn dịch vụ tự khởi động: PostgreSQL qua Homebrew, AI, Backend và Cloudflare Tunnel qua `launchd`. AI và Backend vẫn chỉ nghe ở `127.0.0.1`. Ba LaunchAgent nằm trong `~/Library/LaunchAgents/cloud.causalstream.{ai,backend,tunnel}.plist`; log ở `~/Library/Logs/CausalStream/`. Tunnel dùng token trong `.env.local-tunnel` (chỉ chủ sở hữu đọc được, Git bỏ qua) qua tùy chọn `--token-file`, nên token không xuất hiện trong tham số tiến trình.

Kiểm tra từng dịch vụ:

```sh
launchctl print gui/$(id -u)/cloud.causalstream.ai
launchctl print gui/$(id -u)/cloud.causalstream.backend
launchctl print gui/$(id -u)/cloud.causalstream.tunnel
curl http://127.0.0.1:8000/readyz
curl https://api.happybeans.cloud/readyz
```

Nếu cần khởi động lại một LaunchAgent, dùng `launchctl kickstart -k gui/$(id -u)/cloud.causalstream.backend` (thay nhãn cho AI hoặc Tunnel). Không chạy thêm một tiến trình Uvicorn trên cùng cổng khi LaunchAgent đã hoạt động.

Cloudflare Tunnel `ai-pbl6-tunnel` hiện có route `api.happybeans.cloud` tới `http://127.0.0.1:8000`. Đã kiểm tra từ Internet: `/readyz` trả `backend=ONLINE`, `ai_service=ONLINE`; `/api/v1/sessions` không có phiên đăng nhập trả 401; CORS cho `https://happybeans.cloud` đã bật credentials. Không gắn Service Auth token của AI cũ lên hostname API vì trình duyệt không giữ client secret. Route `ai.happybeans.cloud` cũ vẫn tồn tại; chỉ gỡ sau khi frontend production hoạt động với API mới.

Frontend Vercel cần đặt `VITE_API_BASE_URL=https://api.happybeans.cloud` và `VITE_AUTH_MODE=local`, rồi redeploy. Miền gốc vẫn là frontend trên Vercel. Chưa chuyển frontend production sang API mới.

Sau khi tạo tài khoản đầu tiên và chuyển frontend, kiểm tra từ trình duyệt: đăng nhập, tải lại trang, tạo phiên video, WebSocket gửi/nhận frame, lưu caption, xem lịch sử đúng tài khoản, đăng xuất và kiểm tra API/WS từ chối phiên cũ. Sao lưu PostgreSQL định kỳ sang nơi khác máy và thử khôi phục.
