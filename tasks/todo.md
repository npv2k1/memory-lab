# Drive + UI Apple-style

Hợp đồng: `docs/drive.md`. Design: canvas “Memory Lab · Thiết kế Apple-style”.

- [x] Backend 1: Drive lõi (mọi loại tệp, thư mục, phiên bản, danh sách, không gian)
- [x] Backend 2: xem trước, so sánh, giải nén, chép lời
- [x] Backend 3: quyền + thực thi trong tìm kiếm/Tri thức/MCP, hoạt động, trích dẫn
- [x] Web 0: nền (design system, tách index.astro, router, thanh bên, helper)
- [x] Web 1: Tệp (danh sách, lưới, tải lên, chia sẻ, trạng thái)
- [x] Web 2: xem trước theo loại tệp
- [x] Web 3: Hỏi, kết quả, ký ức
- [x] Web 4: Chỉ mục & metadata, chi tiết, nạp web, thùng rác
- [x] Web 5: Tri thức, cài đặt, màn nhà phát triển
- [x] Review + e2e + so ảnh với design + README

## Kết quả

- Kiểm tra cuối: 411 pytest pass (7 bỏ qua), 5 e2e pass, `tsc` sạch, build được.
- Hai lượt review (backend, web): đã sửa các lỗi tìm thấy, có test hồi quy cho phần backend.
- Chưa kiểm với dịch vụ thật: S3, Neo4j, Postgres, Docling, dịch vụ chép lời, `docker-compose.e2e.yml`.
- Chờ quyết định: màu chính. Chữ trắng trên `--keyColor` đạt 3,6:1, dưới mức 4,5:1 của WCAG AA.

Giới hạn đã biết:

- Quyền của không gian chưa áp dụng cho ký ức (`/memory/*`).
- Bản chép lời đổi quyền theo bản ghi khi đổi chia sẻ, không theo khi chuyển bản ghi sang thư mục khác.
- Hỏi trả về đoạn trích kèm nguồn; API chưa sinh câu trả lời.
- Bộ tách thực thể có thể nối tên qua dấu chấm câu.
