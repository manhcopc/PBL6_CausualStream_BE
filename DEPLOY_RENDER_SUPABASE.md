# Triển khai Backend trên Render với Supabase

Backend là repo Git riêng. Render chỉ thấy mã đã commit và push lên remote của repo này.

## 1. Tạo database Supabase

1. Tạo một project Supabase, chọn region gần Render (ví dụ Singapore nếu cả hai dịch vụ đều hỗ trợ).
2. Trong **Connect**, chọn **Session pooler** và sao chép connection string của project. Dùng host pooler và cổng `5432`; không dùng host `db.<project-ref>.supabase.co` cho Render Free vì kết nối trực tiếp thường chỉ có IPv6.
3. Đặt chuỗi vào biến `DATABASE_URL` của Render. Đổi tiền tố `postgresql://` thành `postgresql+psycopg://` để SQLAlchemy dùng driver đã khai báo trong `pyproject.toml`. Giữ nguyên user, host, port và tên database do Supabase cung cấp. Ví dụ với **giá trị giả**:

   ```text
   postgresql+psycopg://postgres.PROJECT_REF:PASSWORD@POOLER_HOST:5432/postgres?sslmode=require
   ```

   Nếu mật khẩu có ký tự đặc biệt như `@`, `/`, `#`, `%`, hãy URL-encode phần mật khẩu trong connection string. Không đưa mật khẩu hoặc connection string thật vào Git, Vercel hay trình duyệt.

Backend dùng SQLAlchemy và Alembic trực tiếp với PostgreSQL. Supabase Auth được dùng riêng để xác thực người dùng; Backend cần project URL và publishable key, không cần service role key.

## 2. Tạo Web Service trên Render

1. Push mã Backend lên Git remote, vào Render → **New** → **Web Service** và kết nối đúng repo Backend.
2. Chọn runtime **Docker**, Dockerfile ở gốc repo, instance **Free** nếu phù hợp hạn mức tài khoản. Chọn region gần Supabase.
3. Đặt **Health Check Path** là `/healthz`. Dockerfile tự chạy `alembic upgrade head` trước khi mở API và bind `0.0.0.0:$PORT`; không cần nhập Start Command khác.
4. Nhập các biến môi trường:

   | Tên | Giá trị |
   | --- | --- |
   | `DATABASE_URL` | Chuỗi Session pooler đã đổi sang `postgresql+psycopg://...` ở bước 1 |
   | `CORS_ALLOWED_ORIGINS` | Origin Vercel chính xác, ví dụ `https://ten-du-an.vercel.app` (không có `/` cuối) |
   | `AI_SERVICE_URL` | Địa chỉ HTTPS của AI trên Mac **sau khi** thiết lập đường kết nối có xác thực; chưa khai báo biến này trong lần deploy DEMO đầu |
   | `AUTH_MODE` | `supabase` (mặc định; không tắt trên Render) |
   | `SUPABASE_URL` | Project URL dạng `https://PROJECT_REF.supabase.co` |
   | `SUPABASE_PUBLISHABLE_KEY` | Publishable key hoặc legacy anon key của cùng project |

   Nếu cần giữ môi trường phát triển, `CORS_ALLOWED_ORIGINS` nhận danh sách phân tách bằng dấu phẩy, ví dụ `https://ten-du-an.vercel.app,http://localhost:5173`.

5. Chờ deploy thành công, lưu origin dạng `https://ten-backend.onrender.com`. Kiểm tra:

   ```bash
   curl -i https://ten-backend.onrender.com/healthz
   curl -i https://ten-backend.onrender.com/readyz
   ```

   `/healthz` trả `{"status":"ok"}`. `/readyz` xác nhận truy cập database; khi AI chưa kết nối, `ai_service` có thể là `OFFLINE`.

6. Trong Supabase → Authentication, tạo tài khoản cho từng người dùng. Phiên mới được gắn với ID người đã đăng nhập. Các phiên cũ trước migration không có chủ sở hữu và không xuất hiện trong tài khoản mới. API phiên yêu cầu Supabase access token; `/healthz` và `/readyz` vẫn dùng cho health check.

`AI_SERVICE_URL=http://127.0.0.1:8001` chỉ đúng khi Backend chạy trên cùng máy với AI. Trên Render, địa chỉ này trỏ vào chính container Render và LIVE sẽ không hoạt động. Không mở AI public khi chưa có xác thực giữa Backend và AI.

## 3. Sau khi có địa chỉ Vercel

Nếu chưa biết tên miền Vercel lúc tạo Render, deploy Backend trước, tạo Vercel sau, rồi cập nhật `CORS_ALLOWED_ORIGINS` trên Render và redeploy. Dùng tên miền production cố định; URL preview của Vercel là origin khác và phải được thêm riêng nếu muốn preview gọi API.

Mỗi lần Render Free ngủ sau thời gian không có traffic, request đầu có thể chậm khoảng một phút. Frontend đã dành tối đa 75 giây để kết nối và nhận phản hồi. Filesystem Render là tạm thời, vì vậy dữ liệu lịch sử cần nằm ở Supabase thay vì SQLite trong container.

Nguồn: [Render FastAPI](https://render.com/docs/deploy-fastapi), [Render Web Services](https://render.com/docs/web-services), [Render Free](https://render.com/docs/free), [Supabase connection modes](https://supabase.com/docs/guides/database/connecting-to-postgres).
