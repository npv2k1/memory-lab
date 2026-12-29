# Document processing modules

| Module | Input → output | Trách nhiệm |
|---|---|---|
| `ingestion` | filename + bytes → Document | Nhận dữ liệu, kiểm tra rỗng, dùng storage cho hash/version/raw persistence |
| `web` | URL → Documents | Tải trang an toàn, trích Markdown, đi theo liên kết, cập nhật khi trang đổi |
| `parsers` | raw file → ParsedDocument | Chuyển TXT/Markdown/mã nguồn, Docling hoặc Apple Vision (ảnh, PDF scan, mã QR) thành blocks trung gian; giữ native artifact sau adapter |
| `normalization` | Document + ParsedDocument → NormalizedDocument | Gắn identity/version, kiểm tra block IDs, bảo toàn nội dung và provenance |
| `chunkers` | NormalizedDocument → chunks | Heading/Code/Fixed/Hybrid strategy; giữ source block refs và gắn metadata |
| `enrichment` | chunks → EnrichmentArtifact | Trích xuất non-generative entities, relations, temporal anchors và keywords |
| `indexing` | chunks → embeddings + index | Cache vectors và upsert qua `VectorIndex` protocol (kèm BM25 sparse index) |
| `pipeline` | Document/version + config → manifest | Điều phối stage, run identity, locking, stage invalidation và filtered/hybrid search |

`core/contracts.py` chứa parser/chunker/enrichment/embedding/vector/sparse/graph/memory protocols. `core/models.py` chứa dữ liệu trung lập với provider. Các service dùng storage tại boundary; pipeline không tự xử lý Docling/Qdrant objects.

Artifacts theo run:

- `parsed.json`: native parser artifact cho Hybrid adapter.
- `parsed_blocks.json`: `ParsedDocument` để parse stage chạy độc lập với normalization.
- `normalized.json`, `chunks.json`, `enriched.json`, `vectors.json`, `manifest.json`.

Retry tái sử dụng từng artifact đã hoàn thành, luôn upsert index. Có thể xóa cache một stage và toàn bộ downstream stages bằng `POST /runs/{run_id}/invalidate` (`parse`, `normalize`, `chunk`, `enrich`, `index`). Revision pipeline hiện tại là `4`; tài liệu xử lý bằng revision cũ vẫn tìm được, xử lý lại để có metadata mới.

`parser`/`chunker` = `auto` chọn theo loại file:

| Loại file | Parser | Chunker |
|---|---|---|
| `.py .js .jsx .ts .tsx .go .rs .java` | `text` | `code` |
| `.md` | `text` | `heading` |
| `.html` | `docling` | `heading` |
| `.pdf .docx` | `docling` | `hybrid` |
| `.txt` | `text` | `fixed` |
| Ảnh (cần `SWIFT_ML_BASE_URL`) | `apple` | `fixed` |
| `.pdf` có trang scan (cần `SWIFT_ML_BASE_URL`) | `apple` | `fixed` |

Parser `apple` gọi dịch vụ swift-ml và che mật khẩu Wi-Fi, mã OTP trong mã QR; chi tiết ở [docs/drive.md](../../../docs/drive.md#ảnh-bản-scan-và-mã-qr-swift-ml).

Metadata của mỗi chunk: tài liệu (`document_id`, `version`, `bank_id`, `filename`, `title`, `mime_type`, `tags`, `source`, `created_at`), vị trí (`chunk_index`, `chunk_count`, `char_start/end`, `page_start/end`, `line_start/end`, `heading_path`), nội dung (`element_type`, `language`, `symbol`, `token_count`, `text_sha256`) và cách tạo (`parser`, `parser_version`, `chunker`, `embedding_model`). Trường không áp dụng là `null`. Với `contextual_header`, chuỗi "tên tài liệu > heading" chỉ được thêm vào văn bản đem đi embed, không đổi `text` của chunk.
