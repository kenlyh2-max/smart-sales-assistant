SMART SALES ASSISTANT 2.2 – BẢN THỬ NGHIỆM CÓ BACKEND

Tính năng hiện có:
- Quản lý nguồn RSS/Atom do bạn thêm.
- Kiểm tra nguồn theo lịch mỗi 30 phút khi máy chủ đang chạy.
- Thu thập tiêu đề, mô tả, liên kết; lọc trùng bằng dấu vân tay.
- Tìm theo từ khóa trong dữ liệu đã thu thập.
- Tạo bài nháp mẫu từ thông tin nguồn.
- Giao diện web tối ưu cho điện thoại.

GIỚI HẠN QUAN TRỌNG:
- Đây chưa phải công cụ tìm kiếm toàn bộ Internet.
- Website/sàn chỉ lấy được khi có RSS, product feed hoặc API được phép.
- Facebook chưa kết nối Meta API; không tự đọc mọi Fanpage/bài đăng công khai chỉ bằng URL.
- Không tự động đăng Facebook. Chức năng Fanpage sẽ làm sau khi bạn có Page và cấp quyền Meta.
- Máy chủ phải chạy liên tục để tự kiểm tra nguồn; mở file HTML tĩnh trên Netlify không chạy backend.
- Cần database/volume bền vững khi deploy production; bản demo SQLite phù hợp thử nghiệm đơn người dùng.

CHẠY THỬ TRÊN MÁY TÍNH:
1. Cài Python 3.11+
2. Mở terminal tại thư mục này:
   pip install -r requirements.txt
   uvicorn app:app --host 0.0.0.0 --port 8000
3. Mở http://localhost:8000

TRIỂN KHAI:
Deploy như một Python web service (ví dụ Render/Railway/VPS), không phải Static Site.
Start command: uvicorn app:app --host 0.0.0.0 --port $PORT
Cần persistent disk/volume để giữ smart_sales.db. Gói này chưa tự deploy và chưa có URL server.
