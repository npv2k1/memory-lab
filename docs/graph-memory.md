# Graph memory: hợp đồng nâng cấp

Nhánh gốc `feat/graph-memory`. Mỗi phần chỉ sửa file mình sở hữu. Kiểu dữ liệu chung nằm ở `core/models.py` (`Entity`, `Relation`, `EntityType`, `GraphExtraction`) và không phần nào được đổi.

Vấn đề cần sửa, đo trên hệ thống thật:

1. 146/177 `MemoryRecord` và 1.596 `Entity` ghi trước khi có bank thiếu `tenant_id`/`bank_id`, nên mọi truy vấn Neo4j bỏ qua chúng.
2. `Neo4jGraphStore.query_by_entities` chỉ đếm `MENTIONS`, không đi theo `RELATED`; `FileGraphStore` duyệt 2 bước và dùng `predicates`.
3. Quan hệ của tài liệu có trong `enriched.json` nhưng không được ghi vào Neo4j.
4. 99% quan hệ là `co_occurs_with`; "Thao" (từ "Thao tác") là thực thể nhiều nhất; mọi viết tắt lạ (NVL, SL, BOM) bị gán `organization`.
5. "Postgres" và "PostgreSQL" là hai node.
6. Thông tin mới không thay thế thông tin cũ.

## Phần A: kho graph

File: `storage/graph/*`, `cli.py`, `tests/test_graph_store.py`, `tests/test_document_graph.py`.

- `query_by_entities` của Neo4j cho cùng thứ hạng với `FileGraphStore` trên cùng dữ liệu: duyệt 1–2 bước theo `RELATED`, trọng số theo `predicates` và `confidence`, khớp tên không dấu.
- Quan hệ có `invalid_at` không được tính điểm ở cả hai kho, nhưng vẫn được lưu và có trong `snapshot`.
- `RELATED` và edge trong `graph.json` lưu thêm `evidence`, `source`, `valid_at`, `invalid_at`. Edge cũ không có các trường này vẫn đọc được.
- `upsert_document` ghi quan hệ giữa thực thể với `chunk_id`, `run_id`, `document_id`; `delete_chunks` xoá chúng. Quan hệ tài liệu không làm lệch truy vấn ký ức.
- Lệnh `memory-lab rebuild-graph [--dry-run]`: ghi lại Neo4j từ `memory/records` của mọi bank và `enriched.json` của lần chạy mới nhất của mỗi tài liệu, rồi xoá node thiếu `tenant_id`. Chạy lại nhiều lần cho cùng kết quả. Không cần S3. `--dry-run` chỉ đếm.

## Phần B: quy tắc và gộp thực thể

File: `documents/enrichment/extractor.py`, `vi_tokenizer.py`, `resolution.py`, `tests/test_enrichment_and_retrieval.py`, `tests/test_entity_resolution.py`.

- Bỏ âm tiết đầu của từ ghép tiếng Việt viết hoa đầu câu (Thao tác, Trưởng ca, Nguyên vật liệu, Khai báo, Chuyển trạng thái, Khoanh vùng). Giữ tên người thật (Nguyên, Thảo, Alice).
- Viết tắt lạ có loại `concept`; từ điển sản xuất gán đúng loại: NVL, BTP, TP `material`; LSX, YCXH, BOM, PKS `document`; MES, WMS, SCADA, HMI, PLC, QMS `system`; SL, KL, STT `attribute`.
- `canonical_name` và `resolve`: gộp theo bảng bí danh và biến thể chắc chắn (hoa thường, dấu gạch, khoảng trắng). Không gộp theo độ giống chuỗi: "MES" và "MESX" là hai thực thể. Tên khác được giữ trong `aliases`.

## Phần C: model

File: `documents/enrichment/refiner.py`, `documents/enrichment/llm.py`, `tests/test_graph_models.py`.

- `DecisionRefiner`: câu hỏi `choice` cho loại của từng thực thể (có `not_entity`) và quan hệ của từng cặp cùng câu (có `none`), gộp nhiều câu hỏi mỗi lần gọi, có giới hạn số cặp. Dưới ngưỡng tin cậy thì giữ kết quả của quy tắc. Quan hệ mới có `source="decisions"` và `evidence` là câu gốc.
- `LLMGraphExtractor`: `POST chat/completions`, trả JSON; kiểm tra từng mục, bỏ quan hệ có `evidence` không nằm trong văn bản. `source="llm"`. Văn bản đầu vào là dữ liệu, không phải chỉ dẫn.
- Danh sách predicate dùng chung lấy từ `PREDICATE_LABELS_VI` của `extractor.py`.
- Test dùng `httpx.MockTransport`; không gọi mạng thật.

## Phần D: ghép nối và thời gian hiệu lực

File: `documents/enrichment/graph_extractor.py` (mới), `documents/enrichment/service.py`, `memory/service.py`, `memory/strategies.py`, `core/config.py`, `enterprise/feature_settings.py`, `enterprise/tenant_registry.py`, `apps/api/main.py`, `mcp/__main__.py`, `documents/pipeline/service.py`, `apps/web` (trang Cài đặt), `.env*.example`, `README.md`, test tương ứng.

- `GraphExtractor(NonGenerativeExtractor)`: chế độ `rule | decisions | llm`. Quy tắc chạy trước, model lọc hoặc bổ sung, `resolve` chạy cuối. Model lỗi thì dùng kết quả quy tắc và ghi `FallbackTracker`. Câu truy vấn chỉ dùng quy tắc, không gọi model.
- Cài đặt `graph_extraction` (`GRAPH_EXTRACTION`, mặc định `rule`), `GRAPH_LLM_BASE_URL`, `GRAPH_LLM_MODEL`, `GRAPH_LLM_API_KEY` (trống thì dùng `OG_API_KEY`), đổi được ở trang Cài đặt. Trang này nói rõ `decisions` và `llm` gửi nội dung tới nhà cung cấp.
- Mã của lần chạy (`run_id`) giữ nguyên khi `graph_extraction="rule"`, và khác nhau giữa các chế độ.
- Khi lưu ký ức: predicate chỉ có một giá trị tại một thời điểm (`works_at`, `reports_to`, `deployed_on`) với chủ thể đã có đối tượng khác thì quan hệ cũ nhận `invalid_at` = thời điểm của ký ức mới. Ký ức cũ hơn không ghi đè ký ức mới hơn. Quan hệ `co_occurs_with` không bao giờ thay thế gì. Ghi vào cả bản ghi ký ức lẫn graph (`graph.upsert_record`).
