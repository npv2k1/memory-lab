# Sổ tay vận hành Hệ thống Giao hàng Nhanh

## 1. Tổng quan kiến trúc

Hệ thống Giao hàng Nhanh gồm ba dịch vụ chính: Order Service, Dispatch Service và Notification Service.
Các dịch vụ trao đổi qua NATS JetStream. Order Service lưu đơn hàng trong PostgreSQL, Dispatch Service dùng Redis để giữ vị trí tài xế theo thời gian thực.

## 2. Quy trình triển khai

Mỗi bản phát hành đi qua môi trường staging trước. Đội Platform do Minh Anh phụ trách duyệt bản phát hành vào thứ Ba và thứ Năm.
Triển khai production dùng Kubernetes với chiến lược rolling update, tối đa 25% pod thay mới cùng lúc.

## 3. Xử lý sự cố

Khi tỷ lệ lỗi của Dispatch Service vượt 2% trong 5 phút, PagerDuty gọi người trực.
Bước đầu tiên là kiểm tra độ trễ consumer trên NATS và dung lượng bộ nhớ Redis.
Nếu Redis đầy, tăng giới hạn maxmemory rồi khởi động lại pod Dispatch theo từng đợt.

## 4. Sao lưu dữ liệu

PostgreSQL được sao lưu mỗi đêm lúc 2 giờ sáng vào kho S3. Bản sao lưu giữ trong 14 ngày.
Kiểm tra khôi phục thử mỗi tháng một lần, do Quốc Bảo thực hiện.
