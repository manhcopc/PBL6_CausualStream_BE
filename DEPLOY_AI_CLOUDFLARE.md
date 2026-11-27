# Kết nối Backend Render với AI trên Mac qua Cloudflare Tunnel

Luồng: Frontend → Backend Render → Cloudflare Access → Cloudflare Tunnel → AI trên `127.0.0.1:8001` của Mac. Frontend không có URL AI hoặc bí mật Cloudflare. Backend dùng hai biến `CLOUDFLARE_ACCESS_CLIENT_ID` và `CLOUDFLARE_ACCESS_CLIENT_SECRET` cho mọi HTTP request và WebSocket handshake tới AI. Không đặt hai biến này trong Vercel.

## 1. Chuyển DNS của tên miền sang Cloudflare Free

1. Tại nhà cung cấp DNS hiện tại, lưu danh sách đầy đủ các bản ghi. Đặc biệt kiểm tra A/AAAA/CNAME của website, bản ghi Vercel nếu có, MX và TXT (SPF, DKIM, DMARC) của email.
2. Cloudflare Dashboard → **Domains** → **Onboard a domain** → nhập tên miền gốc → chọn gói **Free**. Cloudflare có thể quét DNS, nhưng phải đối chiếu thủ công với danh sách ở bước 1 và bổ sung bản ghi thiếu.
3. Nếu DNSSEC đang bật tại nhà đăng ký tên miền, tắt DNSSEC ở đó trước khi đổi nameserver. Cloudflare hướng dẫn bật lại sau khi zone đã hoạt động.
4. Tại nhà đăng ký tên miền, thay nameserver cũ bằng đúng hai nameserver Cloudflare cấp. Không cần chuyển quyền đăng ký tên miền sang Cloudflare. Đợi trạng thái zone thành **Active**, rồi kiểm tra website/email hiện có.

Nguồn: [Onboard a domain](https://developers.cloudflare.com/fundamentals/manage-domains/add-site/), [Update nameservers](https://developers.cloudflare.com/dns/nameservers/update-nameservers/).

## 2. Chuẩn bị AI trên Mac

Từ repo AI trên Mac, chạy một Uvicorn worker và giữ AI bind vào loopback:

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --workers 1
curl http://127.0.0.1:8001/healthz
```

Kết quả health mong đợi: `{"status":"ok"}`. `GET /internal/v1/models` kiểm tra các checkpoint đã đặt đúng nơi; `available: false` nghĩa là chưa đủ file model. Mac cần luôn bật, có mạng và giữ AI cùng `cloudflared` chạy trong khi dùng LIVE.

## 3. Tạo Cloudflare Access trước khi công khai AI

1. Cloudflare Dashboard → **Zero Trust** → **Access controls** → **Service credentials** → **Service Tokens** → tạo một token cho Backend. Giữ kín **Client ID** và **Client Secret**. Secret chỉ hiển thị khi tạo.
2. **Access controls** → **Applications** → tạo ứng dụng **Self-hosted and private** với public hostname `ai.tenmien.com` (thay bằng tên miền thật). Tạo policy **Service Auth**, **Include → Service Token** vừa tạo. Không thêm policy **Bypass** hoặc **Allow everyone** cho hostname này. Nếu UI có tùy chọn **401 Response for Service Auth policies**, hãy bật để lỗi xác thực trả 401 thay vì trang đăng nhập.
3. Sau khi tạo, kiểm tra ứng dụng Access đã gắn đúng hostname và policy. Có thể bật **Protect with Access** ở tunnel để `cloudflared` xác minh Access token tại origin.

Cloudflare khuyến nghị tạo Access application **trước** tunnel route: route công khai mà chưa có Access sẽ mở AI cho mọi người. Nguồn: [Protect a self-hosted application](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/), [Service tokens](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/).

## 4. Tạo Named Tunnel trên Mac

1. Cài `cloudflared` trên Mac: `brew install cloudflared`.
2. Cloudflare Dashboard → **Networking** → **Tunnels** → **Create Tunnel** → đặt tên, ví dụ `pbl6-ai-mac`. Chọn macOS và chạy lệnh cài/chạy mà Dashboard cung cấp **trên Mac chạy AI**. Tunnel token là bí mật, không đưa vào Git hoặc chat.
3. Khi tunnel báo **Healthy**, mở tab **Routes** → **Add route** → **Published application**. Chọn subdomain `ai`, tên miền của bạn, và **Service URL** là `http://127.0.0.1:8001`. Không thêm path: cả REST lẫn WebSocket dùng cùng hostname.
4. Nếu có **Protect with Access**, bật cho route này và chọn Access application đã tạo ở bước 3.

Cloudflare Tunnel hỗ trợ WebSocket. Nguồn: [Create a tunnel](https://developers.cloudflare.com/tunnel/get-started/), [Tunnel WebSocket FAQ](https://developers.cloudflare.com/cloudflare-one/faq/cloudflare-tunnels-faq/).

## 5. Deploy Backend và cấu hình Render

Commit/push thay đổi Backend gồm `app/services/ai_access.py`, `app/services/ai_client.py`, `app/services/ai_stream.py` và `app/core/config.py`; Render phải deploy commit mới trước khi dùng các biến Access. Trong Render → Web Service Backend → **Environment**, đặt:

| Biến | Giá trị |
| --- | --- |
| `AI_SERVICE_URL` | `https://ai.tenmien.com` (không có `/` cuối) |
| `CLOUDFLARE_ACCESS_CLIENT_ID` | Client ID ở bước 3 |
| `CLOUDFLARE_ACCESS_CLIENT_SECRET` | Client Secret ở bước 3 |

Giữ nguyên `DATABASE_URL` và `CORS_ALLOWED_ORIGINS`. Chọn **Save and deploy**. Backend tự chuyển `https://` thành `wss://` cho kết nối tới AI. Hai biến Access phải được khai báo cùng nhau.

## 6. Kiểm tra lần lượt

1. Truy cập `https://ai.tenmien.com/healthz` **không có token**: phải bị Cloudflare Access từ chối (401/403 hoặc trang đăng nhập), không trả `{"status":"ok"}`.
2. Gọi cùng URL với hai header `CF-Access-Client-Id` và `CF-Access-Client-Secret`: phải trả `{"status":"ok"}`. Không chụp màn hình hay dán lệnh chứa secret vào chat.
3. Gọi `https://<backend>.onrender.com/readyz`: `ai_service` phải là `ONLINE`. `GET /api/v1/models` qua Backend phải hiện danh sách model.
4. Trên Frontend, chọn một model có `available: true`, tạo LIVE session và gửi frame. Đây là kiểm tra WebSocket qua toàn bộ luồng.

Nếu bước 1 trả 200, Access chưa bảo vệ hostname; kiểm tra lại trước khi thử LIVE. Nếu bước 2 lỗi 1033, tunnel không kết nối. Nếu bước 2 lỗi 502, kiểm tra AI ở `127.0.0.1:8001`. Nếu bước 3 báo AI OFFLINE nhưng bước 2 đạt, kiểm tra các biến trên Render và deploy commit Backend mới.
