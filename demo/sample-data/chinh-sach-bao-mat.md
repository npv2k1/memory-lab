# Chính sách bảo mật dữ liệu khách hàng

## Phạm vi

Chính sách áp dụng cho mọi dịch vụ của Hệ thống Giao hàng Nhanh có xử lý số điện thoại và địa chỉ của khách hàng.

## Mã hoá

Dữ liệu cá nhân được mã hoá bằng AES-256 khi lưu trong PostgreSQL. Khoá mã hoá quản lý bằng HashiCorp Vault và xoay vòng mỗi 90 ngày.

## Quyền truy cập

Chỉ đội Hỗ trợ khách hàng và đội Platform được xem dữ liệu cá nhân. Mọi lượt truy cập được ghi vào nhật ký kiểm toán trong 1 năm.

## Xoá dữ liệu

Khách hàng có thể yêu cầu xoá dữ liệu. Yêu cầu được xử lý trong 30 ngày.
