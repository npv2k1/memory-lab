# Memory Lab

[![CI and images](https://github.com/npv2k1/memory-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/npv2k1/memory-lab/actions/workflows/ci.yml)

Nền tảng R&D xử lý tài liệu, trực quan hóa kho tri thức (Embedding Atlas, đồ thị, bảng), bộ nhớ dài hạn cho agent và đánh giá truy xuất (đã triển khai đầy đủ Phase 1–4).

## Chạy Production ngay lập tức (Docker Compose + GHCR)

> **Yêu cầu:** Docker Compose **v2.24+** (hỗ trợ cú pháp `env_file` có `required: false`). Các giới hạn RAM mặc định trong `docker-compose.prod.yml`: `API_MEM_LIMIT=4g`, `QDRANT_MEM_LIMIT=2g`, `WEB_MEM_LIMIT=256m`, `NEO4J_MEM_LIMIT=2g`.

Không cần build code — kéo thẳng image public từ GitHub Container Registry và chạy:

```bash
# 1. (Tùy chọn) Tạo cấu hình môi trường nếu muốn cấu hình Embedding API / Neo4j / Domain TLS
cp .env.prod.example .env.prod

# 2. Khởi chạy ngay stack production (Web Nginx :4321 + FastAPI/Docling + Qdrant)
docker compose -f docker-compose.prod.yml up -d --wait

# Tùy chọn bật thêm Neo4j Graph Store:
# docker compose -f docker-compose.prod.yml --profile graph up -d --wait

# Tùy chọn lưu file gốc vào kho S3 Garage đi kèm (xem mục "Kho S3" bên dưới):
# docker compose --env-file .env.prod -f docker-compose.prod.yml --profile s3 up -d --wait

# Tùy chọn bật thêm HTTPS tự động với Caddy (điền DOMAIN=... trong .env.prod):
# docker compose -f docker-compose.prod.yml --profile tls up -d --wait
```

Mở giao diện SaaS tại **http://localhost:4321** · API docs tại `/api/docs`.
Bạn có thể đổi **Embedding Provider** trực tiếp trong giao diện (trang **Cài đặt** — hỗ trợ preset 1-click cho Ollama `bge-m3` khuyên dùng cho tiếng Việt/Anh, `multilingual-e5-large`, `nomic-embed-text`, OpenAI, LM Studio hoặc custom endpoint) mà **không cần restart container**.

## Khởi chạy Local Build / Development

Yêu cầu Docker Compose (`>= 2.24` cho bản prod), hoặc Python 3.12+ (`uv`) và Bun `1.4.4`. Embedding endpoint phải hỗ trợ OpenAI `/v1/embeddings` (các chiến lược `sparse`, `zero_token` và `graph` chạy được không cần embedding server).

```bash
cp .env.example .env
# Điền EMBEDDING_BASE_URL, EMBEDDING_MODEL và EMBEDDING_API_KEY nếu dùng dense/vector.
docker compose up --build
```

Web: http://localhost:4321 · API docs: http://localhost:8000/docs.
Trong Docker, dùng `host.docker.internal` để truy cập embedding server trên máy host. Trong chế độ dev, dùng `localhost`.
Docling tải model lần đầu; cần mạng và có thể mất vài phút. Image backend lớn vì bao gồm Docling/PyTorch.

Chạy development:

```bash
uv sync --locked --extra dev --extra e2e
# Nếu cần parse PDF/DOCX bằng Docling:
# uv sync --locked --extra docling --extra dev
docker compose up -d qdrant
uv run uvicorn apps.api.main:create_app --factory --reload
# Terminal khác:
cd apps/web
bun install --frozen-lockfile
bun run dev
```

Chạy MCP server qua stdio cho agent:

```bash
uv run --no-sync python -m memory_lab.mcp
```

Kiểm tra trong virtualenv:

```bash
uv run --no-sync pytest
```

## Sử dụng

Luồng chính: **Tệp → Chỉ mục & metadata → Tri thức → Hỏi có trích dẫn**.

- **Hỏi**: một ô tìm cho tài liệu và ký ức; lọc theo thời gian, bank, nhãn, loại tệp hoặc từng tệp; bấm kết quả để đọc đoạn trích và mở tệp nguồn.
- **Tệp**: kho file của nhóm, nhận mọi loại tệp. Thư mục, tải lên (kéo thả được cả thư mục), phiên bản, chia sẻ; xem trước PDF, ảnh, video, âm thanh, văn bản, mã nguồn, bảng tính, tệp nén; giải nén zip; chép lời âm thanh và video.
- **Chỉ mục & metadata**: trạng thái xử lý của từng tệp, bật/tắt nguồn theo không gian, nạp trang web. Mở một tài liệu để xem mục lục, đoạn, chủ đề, thực thể và xử lý lại.
- **Tri thức**: bản đồ chủ đề, đồ thị quanh một thực thể, bảng thực thể kèm câu trích dẫn.
- **Ký ức**: ghi nhanh một ký ức, xem theo dòng thời gian, lọc theo phiên, nhãn, thực thể và bank.
- **Thùng rác**: khôi phục hoặc xoá hẳn.
- **Cài đặt**: kết nối API, embedding (preset Ollama `bge-m3`, `multilingual-e5-large`, `nomic-embed-text`, OpenAI, LM Studio hoặc tự nhập; **Kiểm tra kết nối** rồi **Lưu và áp dụng**, không cần restart), chiến lược tìm kiếm, ký ức, xử lý tài liệu và kho tệp gốc.
- **Chế độ nhà phát triển** (bật trong Cài đặt): Pipeline Inspector (artifact từng stage, `Invalidate`), Embedding Atlas, Thử nghiệm & Eval (`Recall@K`, `MRR`, `nDCG@K`, so sánh báo cáo), Action Log.

## Tệp (Drive)

Mô hình, API và cấu trúc dữ liệu đầy đủ: [docs/drive.md](docs/drive.md).

- Lưu được mọi loại tệp tới `MAX_UPLOAD_BYTES` (512 MB; `apps/web/nginx.conf` đặt `client_max_body_size` theo số này, đổi thì sửa cả hai).
- Đọc vào tìm kiếm: PDF, DOCX, Markdown, text, HTML và mã nguồn, không quá `MAX_INDEX_BYTES` (50 MB). Tệp khác là **Chỉ lưu trữ**: vẫn có phiên bản, chia sẻ, xem trước.
- `SWIFT_ML_BASE_URL` (dịch vụ swift-ml trên máy Mac): đọc thêm ảnh, PDF scan và mã QR; để trống thì tắt. Cấu hình và lưu ý riêng tư: [docs/drive.md](docs/drive.md#ảnh-bản-scan-và-mã-qr-swift-ml).
- `TRANSCRIBE_BASE_URL`, `TRANSCRIBE_MODEL`, `TRANSCRIBE_API_KEY`: API chép lời kiểu OpenAI (`POST /audio/transcriptions`); để trống thì tắt.
- Quyền: tệp thừa hưởng từ thư mục rồi không gian, không nơi nào đặt thì mọi người trong tenant được sửa. Chủ sở hữu tệp và `admin` luôn sửa được, `viewer` chỉ xem. Không có quyền xem thì API trả `404` và tệp vắng khỏi tìm kiếm, đoạn trích, Tri thức và MCP; có quyền xem mà sửa thì `403`.
- `AUTH_MODE=disabled`: mọi người đều là admin, quyền được lưu nhưng **chưa có tác dụng**.

## API chính

### Documents, Pipeline & Retrieval (Phase 1, 3, 4)

- `POST /documents` multipart `file` (mọi loại tệp, quá `MAX_UPLOAD_BYTES` trả `413`); optional `document_id` UUID (nhóm version), `folder_id` (không gian lấy theo thư mục), `bank_id` (hoặc header `X-Memory-Bank`, mặc định `default`), `tags=a&tags=b`. Tải lại đúng nội dung đã có thì trả về tài liệu cũ, tags giữ nguyên. Vượt hạn mức của tenant (`max_documents` tính theo tài liệu, không theo version; `max_storage_bytes` mặc định 10 GB) thì trả `429`; nạp trang web cũng tính vào hạn mức này.
- `GET /documents` danh sách các document version; `?status=trashed` xem thùng rác.
- `DELETE /documents/{id}?version=...` chuyển tài liệu (hoặc 1 version) vào thùng rác: ẩn khỏi tìm kiếm và danh sách, tự xoá hẳn sau `DOCUMENT_TRASH_DAYS` ngày (mặc định 30). `?purge=true` xoá hẳn ngay cùng các run, Qdrant, BM25 và file gốc. Tài liệu trong thùng rác vẫn tính vào hạn mức.
- `POST /documents/{id}/restore?version=...` lấy lại từ thùng rác. Tải lên lại đúng file đó cũng khôi phục. Trang web bạn bỏ vào thùng rác thì nguồn web không tải lại chừng nào nó còn ở đó; muốn bỏ hẳn thì xoá nguồn.
- `GET /storage/usage` dung lượng, số tài liệu và số đoạn của tenant, chia theo bank, loại tệp và nguồn.
- `GET /documents/{id}/versions/{version}/source` mở file gốc, hỗ trợ `Range`: PDF (`#page=N` nhảy tới trang), văn bản, ảnh bitmap, video và âm thanh xem ngay trong trình duyệt; HTML, SVG và loại khác thì tải xuống; `?download=true` luôn tải xuống; `?presign=true` chuyển hướng tới link S3 có chữ ký (khi dùng S3).
- `POST /documents/{id}/versions/{version}/process` JSON `{"parser":"auto|docling|apple|text","chunker":"auto|fixed|hybrid|heading|code","size_unit":"tokens|chars","chunk_size":512,"overlap":64,"enrich":true,"contextual_header":true}`, trường nào bỏ trống thì lấy từ trang Cài đặt; gửi `chunk_size` hoặc `overlap` mà không có `size_unit` thì tính theo ký tự như trước; đoạn không đổi so với lần xử lý gần nhất của tài liệu thì dùng lại vector (`reused_vectors` trong manifest); hỗ trợ `?background=true` (trả `202` + chạy nền cập nhật tiến độ) và `?async_mode=true` (đẩy vào worker queue).
- `POST /sources/web` JSON `{"url","max_depth":0,"max_pages":20,"refresh_interval_hours":null,"bank_id","tags"}` nạp một trang web, trả `202 {source, job}`; tải trang chạy trong worker. Gửi lại cùng URL và bank thì cập nhật tuỳ chọn và tải lại.
- `GET /sources`, `GET /sources/{id}` (kèm từng trang và lỗi nếu có), `PATCH /sources/{id}`, `POST /sources/{id}/refresh`, `DELETE /sources/{id}?delete_documents=true`.
- `GET /runs`, `GET /runs/{id}/{manifest|normalized|chunks|enriched}`, `GET /runs/{id}/events` (SSE tiến độ 5 bước), `DELETE /runs/{id}`.
- `POST /runs/{id}/invalidate` JSON `{"stages":["parse"|"normalize"|"chunk"|"enrich"|"index"]}`.
- `GET /search?q=...&limit=5&mode=dense|sparse|hybrid|graph&dedupe=true&document_id=...&version=...&pipeline_run_id=...`; lọc thêm theo `bank_id`, `mime_type`, `tag`, `element_type`, `language`. `mode=graph` trả các đoạn nhắc tới thực thể có tên trong câu hỏi (cần xử lý với `enrich`). Không truyền `bank_id` thì tìm trên mọi bank. Mặc định chỉ trả version mới nhất đã xử lý xong của mỗi tài liệu; `versions=all` trả cả version cũ (truyền `version` hoặc `pipeline_run_id` thì không áp giới hạn này). Mỗi kết quả có `source_url` (file gốc, kèm trang) và `origin_url` (địa chỉ trang web, nếu nạp từ URL).

### Cài đặt bật/tắt chiến lược

UI: **Cài đặt**, các nhóm Tìm kiếm, Ký ức và Chỉ mục & metadata. API:

- `GET /settings/features` giá trị đang dùng, mặc định từ `.env`, và các mục đã ghi đè.
- `PUT /settings/features` chỉ đổi các trường được gửi, có hiệu lực ngay, lưu ở `{DATA_DIR}/settings/features.json` theo từng tenant.
- `DELETE /settings/features` về lại mặc định của `.env`.

| Trường | Giá trị | Mặc định (`.env`) |
|---|---|---|
| `reranker` | `none` (tắt), `feature`, `cross_encoder` | `DEFAULT_RERANKER` |
| `memory_classifier` | `off` (tắt), `rule`, `decisions` | `MEMORY_CLASSIFIER` |
| `search_mode` | `hybrid`, `dense`, `sparse`, `graph` | `DEFAULT_SEARCH_MODE` |
| `graph_extraction` | `rule`, `decisions`, `llm` (hai chế độ sau gửi nội dung tới nhà cung cấp); tài liệu phải xử lý lại mới đổi | `GRAPH_EXTRACTION` |
| `memory_strategy` | `hybrid`, `zero_token`, `graph`, `vector` | `DEFAULT_MEMORY_STRATEGY` |
| `rerank_top_n`, `mmr_lambda` | số; `mmr_lambda=null` là tắt | `RERANK_TOP_N`, `MMR_LAMBDA` |
| `parser`, `chunker` | dùng cho lần xử lý tài liệu tiếp theo | `DEFAULT_PARSER`, `DEFAULT_CHUNKER` |
| `size_unit`, `chunk_size`, `overlap` | `tokens` (512/64) hoặc `chars` (1200/150); đếm token bằng tiktoken nếu cài `memory-lab[tokens]`, không thì 4 ký tự là 1 token | `DEFAULT_SIZE_UNIT`, `DEFAULT_CHUNK_SIZE`, `DEFAULT_CHUNK_OVERLAP` |
| `contextual_header`, `enrich` | `true`, `false` | `CONTEXTUAL_HEADER`, `ENRICH_DOCUMENTS` |

`graph_extraction` chạy luật trước; `decisions` để Decisions API (`DECISIONS_*`) lọc nhiễu và gán quan hệ, `llm` bổ sung bằng `POST {GRAPH_LLM_BASE_URL}/chat/completions` (cần `GRAPH_LLM_MODEL`; URL trống là `{OG_BASE_URL}/v1`, key trống là `OG_API_KEY`). Model lỗi thì giữ kết quả của luật, đếm ở `GET /settings/providers`; xử lý lại tài liệu sẽ gọi model lại. Câu tìm kiếm chỉ dùng luật. Trong ký ức, `works_at`, `reports_to` và `deployed_on` chỉ có một giá trị tại một thời điểm: ký ức mới hơn đặt `invalid_at` cho quan hệ cũ, xoá ký ức mới thì quan hệ cũ có hiệu lực lại.

Tham số gửi thẳng trong một request luôn thắng cài đặt đã lưu. MCP server chạy qua stdio chỉ đọc cài đặt đã lưu lúc khởi động.

### Bảo trì hằng ngày

Worker (hoặc API khi không có worker) mỗi ngày một lần cho từng tenant: xoá hẳn tài liệu hết hạn trong thùng rác, xoá file gốc mồ côi quá 24 giờ, và tìm tài liệu mất file gốc. Kết quả ở `{DATA_DIR}/maintenance/report.json`; `GET /ready` trả `missing_originals` và `degraded` khi có tài liệu mất file.

### Dựng lại đồ thị

`memory-lab rebuild-graph [--dry-run] [--reextract]` ghi lại Neo4j (cần `NEO4J_URL`) từ ký ức của mọi bank và lần chạy mới nhất của mỗi tài liệu trong `DATA_DIR`, rồi xoá node cũ thiếu `tenant_id`. Chạy lại nhiều lần vẫn an toàn; `--dry-run` chỉ đếm, không ghi. Khi có lỗi hoặc không tìm thấy dữ liệu thì không xoá gì trong Neo4j.

`--reextract` trước đó chạy lại luật hiện hành (không bao giờ gọi model) để bỏ thực thể nhiễu và loại sai do luật cũ: ghi lại thực thể, quan hệ và thời gian hiệu lực của ký ức, `enriched.json` của các lần chạy ở chế độ `rule`, `graph.json` và phân cấp thời gian của từng bank, rồi xoá thực thể không còn được nhắc tới. Ký ức và lần chạy có kết quả từ `decisions` hoặc `llm` được giữ nguyên (riêng thời gian hiệu lực của ký ức vẫn được tính lại trong cả bank). Chỉ mục vector và BM25 không lấy gì từ `enriched.json` nên không phải dựng lại.

Không cần dừng hay khởi động lại API: API tự đọc lại file ký ức đã đổi. API phải đang chạy cùng phiên bản mã (nếu không, ký ức mới vẫn theo luật cũ); việc lưu ký ức vào một bank phải chờ trong lúc bank đó đang được ghi lại. Với Docker: `docker compose --env-file .env.prod -f docker-compose.prod.yml exec api memory-lab rebuild-graph --reextract --dry-run`, xem số đếm rồi chạy lại không có `--dry-run`.

### Kho S3 cho file gốc

File gốc, metadata và kết quả xử lý (manifest, parsed, chunks) lưu vào S3; ổ đĩa máy chủ chỉ giữ cache file gốc (`BLOB_CACHE_MAX_BYTES`) và dữ liệu làm việc. Dùng được với mọi dịch vụ nói giao thức S3, chỉ cần đổi `.env`:

| Kho | `S3_ENDPOINT_URL` | `S3_REGION` |
|---|---|---|
| Garage đi kèm (`--profile s3`) | `http://garage:3900` | `garage` |
| Cloudflare R2 | `https://<account_id>.r2.cloudflarestorage.com` | `auto` |
| MinIO | `http://minio:9000` | `us-east-1` |

1. Điền `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`. Với Garage đi kèm, tạo key theo lệnh ghi trong `.env.prod.example` và điền thêm `GARAGE_RPC_SECRET`; bucket được tạo tự động.
2. Khởi động lại rồi kiểm tra: `GET /settings/storage` (hoặc thẻ **Kho tệp gốc** trong Cài đặt) trả `ok: true`.
3. Đưa tài liệu cũ trên ổ đĩa lên S3: `docker compose --env-file .env.prod -f docker-compose.prod.yml exec api memory-lab migrate-blobs`. Chạy lại nhiều lần vẫn an toàn. Thêm `--delete-local` để xoá bản trên ổ đĩa sau khi đã tải lên.
4. Mất danh mục tài liệu trên ổ đĩa: `memory-lab reindex-catalog` dựng lại từ S3, sau đó xử lý lại tài liệu để tìm kiếm được.

`BLOB_BACKEND=auto` dùng S3 khi đủ 4 biến ở bước 1; `local` hoặc `s3` để ép. Link có chữ ký dùng `S3_PUBLIC_ENDPOINT_URL` nếu trình duyệt không truy cập được endpoint nội bộ. S3 lỗi thì `/ready` báo `degraded` và upload trả `503`.


#### Nạp trang web

- Đi theo liên kết cùng host tới `max_depth` cấp (tối đa 3) và `max_pages` trang (tối đa 200). Mỗi trang là một tài liệu có `source_uri`, `source_id`, `fetched_at`.
- Chỉ nhận HTML, PDF, Markdown, text; tối đa 5 MB mỗi trang, 1 request/giây/host, chờ 20 giây, tôn trọng `robots.txt`. Không chạy JavaScript.
- Nội dung chính được trích ra Markdown bằng `trafilatura` (`uv sync --extra web`, image production đã có). Thiếu gói này thì lưu nguyên HTML cho Docling xử lý.
- Cập nhật: trang không đổi thì bỏ qua, trang đổi tạo version mới, trang trả 404/410 hai lần liên tiếp thì xoá tài liệu. `refresh_interval_hours` (từ 1) đặt lịch tự cập nhật, quét 10 phút một lần.
- Bảo mật: chỉ `http`/`https`, không gửi cookie, chặn địa chỉ mạng nội bộ và kiểm tra lại sau mỗi lần chuyển hướng (tối đa 5). `WEB_ALLOW_PRIVATE=true` tắt việc chặn, chỉ dùng khi mọi người dùng đều đáng tin. Kết nối đi thẳng, không qua `HTTP_PROXY`/`HTTPS_PROXY`.
- `EMBEDDED_WORKER=auto` chạy job và lịch ngay trong API khi không có Redis; `on`/`off` để ép. `WEB_USER_AGENT` đổi tên crawler.

### Action Log (debug)

Mọi request API và các lời gọi bên trong (`embedding`, `qdrant`, `memory`, `search`, `pipeline`, `mcp`) được ghi kèm `request_id` (lấy từ header `X-Request-ID` hoặc tự sinh, trả về trong response header), tenant, thời gian xử lý và lỗi. Log nằm trong ring buffer bộ nhớ và file `DATA_DIR/logs/actions.jsonl` (tự xoay vòng sang `.1`); text dài bị cắt ở 300 ký tự, khoá bí mật bị mask.

- `GET /logs/actions?kind=&status=ok|error&request_id=&q=&limit=200` — mới nhất trước, lọc theo tenant hiện tại.
- `DELETE /logs/actions` — xoá log của tenant hiện tại (role `editor`).
- UI: bật Developer Mode trong Cài đặt → **Action Log** (lọc, tự làm mới 3s, bấm `request_id` để xem cả chuỗi lời gọi của một request).
- Cấu hình: `ACTION_LOG_ENABLED=true`, `ACTION_LOG_MAX_ENTRIES=5000`, `ACTION_LOG_FILE_MAX_MB=20`.

### Runtime Embedding Provider Settings

- `GET /settings/embedding` xem cấu hình hiện tại (API key luôn được mask), namespace và danh sách presets.
- `PUT /settings/embedding` lưu & hot-swap provider/base_url/model/api_key theo từng tenant ngay tại runtime (không cần restart).
- `POST /settings/embedding/test` kiểm tra kết nối endpoint embedding, trả về `dimension` và `latency_ms`.

#### Thứ tự ưu tiên cấu hình

- **Embedding:** cấu hình lưu từ UI (`PUT /settings/embedding`) nằm ở `{DATA_DIR}/settings/embedding.json` (trong Docker là `/data/settings/embedding.json`) và **ghi đè toàn bộ** `EMBEDDING_BASE_URL`, `EMBEDDING_MODEL`, `EMBEDDING_API_KEY` trong `.env`, kể cả sau khi restart. Sửa `.env` sẽ không có tác dụng khi file này còn tồn tại. Muốn quay về `.env`: xoá file đó rồi restart. `GET /settings/embedding` trả `source` là `persisted` hoặc `env`; UI Cài đặt hiện nguồn này cạnh cấu hình đang dùng.
- **Bật/tắt classifier, reranker và chiến lược:** cài đặt lưu từ UI ghi đè `.env` theo từng trường (xem bảng ở trên).
- **Kết nối provider (`DECISIONS_*`, `RERANKER_*`, `OG_*`) và kho S3 (`BLOB_BACKEND`, `S3_*`):** chỉ đọc từ biến môi trường / `.env`, không có bản lưu từ UI. `DECISIONS_API_KEY` và `RERANKER_API_KEY` để trống thì dùng `OG_API_KEY`; `DECISIONS_BASE_URL` để trống thì dùng `{OG_BASE_URL}/decision/v1`, `RERANKER_BASE_URL` để trống thì dùng `{OG_BASE_URL}/rerank/v1`.
- Biến môi trường của tiến trình thắng giá trị trong file `.env` (mặc định của pydantic-settings).

### Provider fallback

- Nếu không cấu hình được embedding hoặc provider embedding lỗi khi xử lý tài liệu, BM25 và đồ thị (khi bật enrich) vẫn lập chỉ mục. Run hoàn tất có `sparse_status=completed` và `dense_status=unavailable` kèm `dense_error`; tìm kiếm hybrid hạ cấp về sparse, còn dense cần provider. Xử lý lại tài liệu sau khi provider hoạt động để tạo vector; với nguồn web, lần refresh tiếp theo thử lại. Đổi model/namespace vẫn cần xử lý lại tài liệu trong namespace mới.
- Khi provider lỗi (thiếu key, key bị từ chối, sai URL, timeout), classifier dùng rules và reranker `cross_encoder` dùng `feature`, store/search vẫn chạy. Mỗi tiến trình ghi **một** warning cho mỗi thành phần (logger `memory_lab.providers`), lần sau chỉ đếm.
- `GET /settings/providers` (role `viewer`): backend đang dùng, `key_configured`, `fallback_count`, `last_fallback_reason`, `last_fallback_at`, `degraded`.
- `GET /ready` có thêm `provider_degraded`: danh sách thành phần đang chạy fallback vì lỗi (không chứa lý do chi tiết).

### Agent Memory & MCP (Phase 2, 3)

- `POST /memory/store` lưu raw trace và index memory record.
- `POST /memory/search` & `GET /memory/search?q=...&strategy=hybrid|zero_token|graph|vector&limit=5&session_id=...&temporal_bucket=...`.
- `GET /memory/records`, `GET /memory/records/{id}`, `DELETE /memory/records/{id}`.
- `GET /memory/traces` danh sách raw interaction traces bất biến.
- `GET /memory/temporal` phân cấp thời gian `year → month → day → session`.
- `GET /memory/graph?entity=...` snapshot đồ thị thực thể/quan hệ.
- `POST /mcp` JSON-RPC 2.0 MCP endpoint (`initialize` với protocol negotiation `2024-11-05`/`2025-03-26`/`2025-06-18`, `tools/list`, `tools/call`). Tool ký ức: `memory_store`, `memory_search`, `memory_get`, `memory_delete`, `memory_bank_list`. Tool tài liệu (role `viewer`):
  - `document_search` `{query, limit=8, mode=hybrid, bank, mime_type, tag, element_type, document_id, versions}` trả đoạn văn kèm tên file, tiêu đề, trang, điểm và `source_url` để trích dẫn. Lọc thêm được theo `date_from`, `date_to`, `amount_min`, `amount_max`, `language`.
  - `image_similar` `{document_id, limit, bank}` liệt kê ảnh giống; `document_get`, `document_search` kèm dữ liệu phân tích khi có ([chi tiết](docs/drive.md#mcp-cho-agent-uc19)).
  - `document_chunk` `{chunk_id}` trả một đoạn kèm đoạn trước và sau.
  - `document_list` `{bank, mime_type, tag, limit, offset}`; `document_get` `{document_id, version, limit, offset}` đọc mục lục, chủ đề và nội dung theo từng trang.
  - `document_ingest_url` `{url, max_depth, max_pages, refresh_interval_hours, bank, tags}` nạp trang web như `POST /sources/web` (role `editor`).
  - `bank` bỏ trống thì lấy từ header `X-Memory-Bank`; không có cả hai thì dùng mọi bank.

### Knowledge Visualization & Unified Search (Bảng, Đồ thị & Tìm kiếm)

- `GET /knowledge/overview` thống kê tổng quan kho tri thức (tài liệu, chunks, ký ức, thực thể, quan hệ, mốc thời gian).
- `GET /knowledge/atlas?source=all|documents|memory&n_clusters=...` chiếu embedding 2D (`SVD + kNN`), tự động phân cụm & gắn nhãn, mật độ KDE contours, Top-5 nearest neighbors và facet lọc chéo theo phong cách Apple Embedding Atlas.
- `GET /knowledge/table?view=entities|relations|chunks|memories|timeline&q=...&source=all|documents|memory` API bảng dữ liệu có lọc & phân trang.
- Đồ thị tài liệu cập nhật sau bước index khi `enrich` bật, và được dọn khi xoá run hoặc tài liệu. Dùng Neo4j thì xử lý lại các tài liệu cũ một lần để đưa vào đồ thị. Neo4j lỗi thì tìm kiếm dùng bản lưu file, còn lỗi ghi nằm ở `graph_error` trong manifest.
- `GET /knowledge/graph?entity=...&source=all|documents|memory&include_cooccurrence=true` đồ thị tri thức hợp nhất từ cả tài liệu và bộ nhớ agent; khi có `entity`, `chunks` là các đoạn tài liệu nhắc tới thực thể đó.
- `GET /knowledge/search?q=...&scope=all|documents|memory&doc_mode=hybrid&memory_strategy=hybrid` tìm kiếm hợp nhất trả về tài liệu, ký ức, thực thể và quan hệ liên quan. Tài liệu lọc được theo `bank_id`, `mime_type`, `tag`, `element_type`, `language`, `versions=latest|all`; `bank_id` cũng chọn bank ký ức.

### Experimentation (Phase 4) & Admin Security

- `GET /experiments/datasets`, `POST /experiments/datasets`, `GET /experiments/datasets/{id}`.
- `POST /experiments/run` chạy benchmark và lưu `config_snapshot` + `dataset_hash`.
- `GET /experiments/reports`, `GET /experiments/reports/{id}`.
- `GET /experiments/compare?ids=id1,id2,...` so sánh metrics và delta theo baseline.
- `GET /health` kiểm tra liveness của tiến trình API.
- `PATCH /admin/tenants/{id}` JSON `{"max_documents","max_memories","max_storage_bytes","rate_limit_rpm"}` đổi hạn mức, trường nào gửi mới đổi.
- Các endpoint `/admin/*` luôn bị khóa `403` khi `AUTH_MODE=disabled` (trừ khi truyền đúng `X-Admin-Secret` khớp `ADMIN_BOOTSTRAP_KEY`).

## Boundaries

| Module | Trách nhiệm |
|---|---|
| `apps/api` | HTTP adapter, MCP HTTP endpoint và dependency composition; `drive.py`, `drive_access.py`, `drive_content.py` là các endpoint của Tệp |
| `apps/web` | Web Astro + TypeScript: Hỏi, Tệp, Chỉ mục & metadata, Tri thức, Ký ức, Thùng rác, Cài đặt, công cụ nhà phát triển ([README](apps/web/README.md)) |
| `drive` | Thư mục, quyền truy cập (`access.py`), phiên bản, hoạt động, xem trước, diff, giải nén zip, chép lời |
| `core` | Models, protocols, environment settings |
| `documents/ingestion` | Nhận bytes, kiểm tra dữ liệu đầu vào và gọi raw storage |
| `documents/web` | Tải trang web an toàn (chặn mạng nội bộ, robots, giới hạn tốc độ), trích nội dung chính, đi theo liên kết và cập nhật |
| `documents/parsers` | Docling/text/Apple Vision adapter → `ParsedDocument`; giữ page, bbox, heading và source refs |
| `documents/normalization` | Gắn identity/version và kiểm tra block IDs |
| `documents/chunkers` | Chia đoạn theo heading, code, cửa sổ ký tự hoặc Docling HybridChunker; gắn metadata cho từng chunk |
| `documents/enrichment` | Non-generative entity, relation, temporal và keyword extraction (không gọi LLM) |
| `documents/indexing` | Cache embeddings và upsert qua `VectorIndex` protocol |
| `documents/pipeline` | Điều phối các stage, manifest, retry, stage invalidation và filtered/hybrid search |
| `memory` | `TraceStore`, `TemporalHierarchy`, `VectorMemory`, `GraphMemory`, `ZeroTokenMemory`, `HybridMemory`, `MemoryService` |
| `mcp` | MCP JSON-RPC 2.0 adapter (stdio + HTTP) cho `memory_*` và `document_*` |
| `experiments` | Datasets với `dataset_hash`, `Recall@K`/`MRR`/`nDCG@K`, config snapshots và comparison |
| `retrieval` | Embedding provider, Okapi BM25 sparse index và Reciprocal Rank Fusion (RRF) |
| `storage/filesystem` | Source of truth: raw data, metadata, atomic artifacts, traces, records và locks |
| `storage/blob` | `BlobStore` S3 (SigV4, multipart, presign) và cách đặt khoá cho file gốc, kết quả xử lý |
| `storage/qdrant` | Rebuildable dense index có metadata payload filtering |
| `storage/graph` | `FileGraphStore` mặc định và `Neo4jGraphStore` HTTP adapter tùy chọn, cho ký ức và `(:Document)-[:HAS_CHUNK]->(:Chunk)-[:MENTIONS]->(:Entity)` |

## Trạng thái các Phase

1. **Phase 1 — Foundation + Document Core (đã hoàn tất):** contracts → ingestion/raw → parsers → normalization → chunking → artifacts → embeddings/Qdrant → API/web.
2. **Phase 2 — Memory Foundation (đã hoàn tất):** interaction schema/raw traces → `MemoryStrategy` → `VectorMemory`/`GraphMemory` (`FileGraphStore` + optional `Neo4jGraphStore`) → `MemoryService` → MCP adapter (`memory_store/search/get/delete` qua stdio & HTTP).
3. **Phase 3 — Advanced Memory (đã hoàn tất):** non-generative enrichment extractor → Okapi BM25 sparse retrieval + RRF evidence fusion → `TemporalHierarchy` (`year → month → day → session`) → `ZeroTokenMemory` và `HybridMemory` (tự động hạ cấp mượt khi không có embedding server).
4. **Phase 4 — Experimentation (đã hoàn tất):** stage cache & invalidation API → search filters (`document_id`/`version`/`pipeline_run_id`) → dataset/config snapshots → `Recall@K`/`MRR`/`nDCG@K` → Comparison UI.

Chi tiết hợp đồng và ranh giới xử lý dữ liệu: [documents modules](src/memory_lab/documents/README.md).
Hướng dẫn tích hợp vào LLM & AI Agent (MCP, REST API, Tool Calling, Python SDK): [LLM integration guide](docs/llm-integration.md).
Bản **Enterprise Production SaaS** (Multi-tenant, RBAC/JWT, Rate Limit, Async Workers, PostgreSQL, Redis, Qdrant, Neo4j, MinIO S3, Prometheus & Grafana): [Enterprise SaaS guide](docs/enterprise.md) · [`docker-compose.enterprise.yml`](docker-compose.enterprise.yml).

## Benchmark trên Google Colab

So sánh trực tiếp 4 chiến lược của Memory Lab (`ZeroToken`, `Graph`, `Vector`, `Hybrid`) với `Naive-Recency`, `RankBM25`, `FAISS-FlatIP`, `ChromaDB` và tùy chọn `Mem0-OSS` bằng notebook [`notebooks/memory_benchmark_colab.ipynb`](notebooks/memory_benchmark_colab.ipynb):

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/npv2k1/memory-lab/blob/main/notebooks/memory_benchmark_colab.ipynb)

## Docker, CI/CD và E2E

[Hướng dẫn delivery](docs/delivery.md): Compose có healthchecks, frontend Nginx proxy `/api`, GitHub Actions integration/browser tests, publish GHCR và manual deploy trên self-hosted runner.
