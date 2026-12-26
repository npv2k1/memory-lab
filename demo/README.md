# Demo: một vòng Memory Lab

Luồng demo đi qua các màn chính của Memory Lab trên bộ dữ liệu mẫu tự tạo: sổ tay vận hành của một hệ thống giao hàng giả định ("Giao hàng Nhanh"). Ảnh chụp ở độ phân giải 1440×900.

Dữ liệu mẫu nằm trong [`sample-data/`](sample-data) (4 tệp tải lên) và [`sample-site/`](sample-site) (trang web 3 trang để nạp từ URL). Tên người và hệ thống trong đó đều là bịa.

## 1. Bắt đầu: kho trống

Màn Hỏi là trang chủ. Khi kho chưa có gì, nó gợi ý ba cách bắt đầu: tải tệp, nạp trang web, ghi ký ức.

![Trang chủ khi chưa có dữ liệu](screenshots/01-trang-chu-trong.png)

## 2. Tải tài liệu lên một bank

Ở màn Chỉ mục & metadata, bấm "Tải tệp lên", chọn bank `giao-hang` và gắn nhãn `vận hành, nội bộ` trước khi thả tệp.

![Chọn bank và nhãn trước khi tải lên](screenshots/02-tai-lieu-truoc-khi-tai-len.png)

Bốn tệp (Markdown, TXT, Python) được tự đọc, chia đoạn và lập chỉ mục trong nền. Mỗi dòng hiện số đoạn, bank và nhãn.

![Danh sách tài liệu đã xử lý xong](screenshots/03-tai-lieu-da-xu-ly.png)

## 3. Xem chi tiết tài liệu: đoạn và metadata

Mở một tài liệu để xem mục lục theo heading, chủ đề chính, thực thể nổi bật và từng đoạn kèm đường dẫn heading của nó. Có nút mở tệp gốc, tải xuống và xử lý lại.

![Chi tiết tài liệu sổ tay vận hành](screenshots/04-chi-tiet-tai-lieu.png)

## 4. Tệp: kho file của nhóm

Màn Tệp nhận mọi loại tệp, có thư mục, phiên bản và chia sẻ. Nhãn "Tìm được" là tệp đã vào chỉ mục, "Chỉ lưu trữ" là tệp chỉ cất và xem trước.

![Màn Tệp](screenshots/23-tep.png)

Mở một tệp để xem trước, kèm ranh giới đoạn, thông tin, hoạt động và nút "Hỏi về tệp này".

![Xem trước một tệp](screenshots/24-xem-truoc-tep.png)

## 5. Nạp tài liệu từ một trang web

Ở Chỉ mục & metadata, bấm "Thêm nguồn web", nhập địa chỉ, chọn độ sâu đi theo liên kết, số trang tối đa, lịch tự cập nhật, bank và nhãn.

![Form nạp trang web](screenshots/05-nap-trang-web.png)

Nguồn web hiện ở mục "Nguồn đưa vào chỉ mục" (3 trang đã nạp). Lọc "Từ web" để chỉ xem các trang lấy về, mỗi trang là một tài liệu riêng.

![Nguồn web và các trang đã nạp](screenshots/06-nguon-web-va-trang-da-nap.png)

## 6. Ghi ký ức

Màn Ký ức ghi nhanh các ghi chú và xếp theo dòng thời gian. Thực thể trong mỗi ghi chú được nhận ra và hiện thành nhãn bấm được.

![Dòng thời gian ký ức](screenshots/07-ky-uc-dong-thoi-gian.png)

## 7. Tìm kiếm hợp nhất, bộ lọc và trích dẫn

Trang chủ giờ có tài liệu và ký ức gần đây.

![Trang chủ khi đã có dữ liệu](screenshots/08-trang-chu-co-du-lieu.png)

Một câu hỏi trả về cả đoạn tài liệu lẫn ký ức, có tô từ khớp, đường dẫn heading và mức liên quan.

![Kết quả tìm kiếm hợp nhất](screenshots/09-tim-kiem-ket-qua.png)

Thu hẹp bằng bộ lọc: chỉ tài liệu, chỉ bank `giao-hang` (còn có lọc theo thời gian, tài liệu, loại file, nhãn). Mặc định chỉ trả version mới nhất của mỗi tài liệu.

![Tìm kiếm có lọc bank và chỉ tài liệu](screenshots/10-tim-kiem-loc-bank-tai-lieu.png)

Bấm một kết quả để mở ngăn đọc: đoạn trước làm ngữ cảnh, đoạn khớp, thực thể trong đoạn và nút mở hoặc tải tệp gốc.

![Ngăn đọc với trích dẫn nguồn](screenshots/11-trich-dan-nguon.png)

## 8. Tri thức

Bản đồ chủ đề gom các đoạn từ tài liệu và ký ức thành cụm, kèm thực thể chính và đoạn tiêu biểu.

![Bản đồ chủ đề](screenshots/12-kham-pha-ban-do-chu-de.png)

Đồ thị thực thể xoay quanh một thực thể (ở đây là Dispatch Service), có quan hệ và câu trích làm chứng cứ.

![Đồ thị thực thể](screenshots/13-kham-pha-do-thi-thuc-the.png)

Bảng thực thể liệt kê thực thể, loại, số lần nhắc và câu trích nguyên văn kèm nguồn.

![Bảng thực thể](screenshots/14-kham-pha-bang-thuc-the.png)

## 9. Cài đặt chiến lược và dung lượng

Bật tắt rerank, decision (phân loại ký ức), cách tìm tài liệu, chiến lược ký ức, MMR, trình đọc, cách chia đoạn, đơn vị và kích thước đoạn, tiêu đề ngữ cảnh và trích thực thể. Tìm kiếm đổi ngay sau khi lưu.

![Cài đặt chiến lược](screenshots/15-cai-dat-chien-luoc.png)

Kho tệp gốc cho biết đang lưu ở đâu (ổ đĩa hoặc S3) và dung lượng đã dùng, chia theo nguồn và loại tệp, so với hạn mức.

![Dung lượng đã dùng](screenshots/16-cai-dat-dung-luong.png)

## 10. Thùng rác và khôi phục

Xoá một tài liệu sẽ chuyển nó vào thùng rác: ẩn khỏi tìm kiếm, tự xoá hẳn sau 30 ngày.

![Thùng rác](screenshots/17-thung-rac.png)

Bấm "Khôi phục" để đưa tài liệu trở lại.

![Tài liệu đã khôi phục](screenshots/18-da-khoi-phuc.png)

## 11. Công cụ nhà phát triển

Bật "Chế độ nhà phát triển" trong Cài đặt để hiện thêm bốn màn.

Pipeline Inspector: từng lần xử lý với artifact theo giai đoạn (manifest, normalized, chunks, enriched) và nút vô hiệu hoá cache.

![Pipeline Inspector](screenshots/19-pipeline-inspector.png)

Embedding Atlas: chiếu 2D các vector, có đường mật độ, cụm tự động và xem chi tiết điểm đã chọn.

![Embedding Atlas](screenshots/20-embedding-atlas.png)

Thử nghiệm & Eval: tạo bộ câu hỏi kiểm thử, chạy benchmark, đo Recall@K, MRR, nDCG@K và so sánh các báo cáo.

![Thử nghiệm và Eval](screenshots/21-thu-nghiem-eval.png)

Action Log: theo dõi request API và các lời gọi bên trong (embedding, Qdrant, tìm kiếm) để debug.

![Action Log](screenshots/22-action-log.png)

## Chụp lại

Ảnh được chụp tự động bằng [`capture.py`](capture.py) (Playwright, Chromium headless) trên một instance mới, chưa có dữ liệu.

Môi trường lúc chụp: API chạy trực tiếp bằng `tests/e2e/support/local_api.py` (Qdrant trong bộ nhớ, lưu tệp trên ổ đĩa, không có Neo4j), embedding giả lập bằng `tests/e2e/support/embeddings.py`, web chạy `bun run dev`. Vì vậy điểm số và cụm chỉ mang tính minh hoạ.

```bash
# 1. Embedding giả (cổng 8001)
uv run --no-sync python tests/e2e/support/embeddings.py &

# 2. Trang web mẫu để nạp từ URL (cổng 8090)
python3 -m http.server 8090 --bind 127.0.0.1 --directory demo/sample-site &

# 3. API (cổng 8000). WEB_ALLOW_PRIVATE=true để được nạp trang ở 127.0.0.1
DATA_DIR=/tmp/memory-lab-demo EMBEDDING_BASE_URL=http://127.0.0.1:8001/v1 \
EMBEDDING_MODEL=demo-embeddings BLOB_BACKEND=local WEB_ALLOW_PRIVATE=true \
uv run --no-sync uvicorn tests.e2e.support.local_api:create_app --factory --port 8000 &

# 4. Web (cổng 4321)
(cd apps/web && bun install --frozen-lockfile && bun run dev) &

# 5. Chụp. Ảnh ghi vào demo/screenshots/
uv run --no-sync python demo/capture.py
```

Biến môi trường của script: `BASE_URL` (mặc định `http://localhost:4321`), `SITE_URL` (mặc định `http://127.0.0.1:8090/index.html`), `CHROMIUM_PATH` (Chromium có sẵn, nếu không dùng bản Playwright tải về), `DEMO_OUT` (thư mục ảnh).

Tệp PDF, DOCX và HTML tải lên cần Docling. Môi trường chụp không cài Docling nên bộ mẫu chỉ dùng Markdown, TXT và mã Python; trang web vẫn nạp được vì đi qua bộ trích nội dung web.
