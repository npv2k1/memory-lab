# Memory Lab Enterprise SaaS — Kiến trúc & Vận hành Production Quy mô lớn

Bản **Enterprise Production SaaS** ([docker-compose.enterprise.yml](../docker-compose.enterprise.yml)) mở rộng Memory Lab từ công cụ đơn người dùng thành nền tảng **Multi-Tenant SaaS** chịu tải cao, tách bạch tầng xử lý bất đồng bộ, có giám sát tập trung và cô lập dữ liệu tuyệt đối theo từng tổ chức (`tenant_id`).

## 1. Kiến trúc hệ thống (10 thành phần cốt lõi)

```
Internet / HTTPS (HTTP/2 & HTTP/3)
        │
   ┌────▼─────┐
   │  Caddy 2 │  Edge Load Balancer (Round-Robin) + Auto TLS
   └─┬──────┬─┘
     │      │
┌────▼───┐ ┌▼───────────────┐        ┌──────────────────────┐
│ Web x2 │ │ Enterprise API │───────▶│ Redis 7.4 (AOF)      │
│ Nginx  │ │ FastAPI x2+    │        │ Rate Limit + Job Q   │
└────────┘ └──┬───┬───┬───┬─┘        └──────────┬───────────┘
              │   │   │   │                     │ BRPOP
     ┌────────┘   │   │   └────────┐     ┌──────▼──────────────┐
     ▼            ▼   ▼            ▼     │ Async Worker x2+    │
┌──────────┐ ┌──────┐ ┌──────┐ ┌───────┐ │ Docling + Embedding │
│Postgres16│ │Qdrant│ │Neo4j │ │ MinIO │ └─────────────────────┘
│Tenants/  │ │Vector│ │Graph │ │  S3   │
│Keys/Audit│ │Index │ │Store │ │Objects│
└──────────┘ └──────┘ └──────┘ └───────┘
        ▲
        │ scrapes /metrics
┌───────┴──────┐      ┌─────────┐
│ Prometheus   │─────▶│ Grafana │  Pre-provisioned SaaS Dashboard
└──────────────┘      └─────────┘
```

| Tầng | Công nghệ | Vai trò ở quy mô lớn |
|---|---|---|
| **Edge Proxy & LB** | **Caddy 2** (`deploy/enterprise/Caddyfile`) | Cân bằng tải round-robin qua nhiều replica `api` & `web`, tự cấp chứng chỉ Let's Encrypt HTTPS, nén gzip/zstd |
| **Web Frontend** | **Nginx + Astro** (`WEB_REPLICAS=2`) | Giao diện SaaS nhẹ (14 KB gzipped), hỗ trợ nhập `Tenant ID` và `API Key / Bearer JWT` |
| **Stateless API Tier** | **FastAPI + Uvicorn multi-worker** (`API_REPLICAS=2 × UVICORN_WORKERS=2`) | Xác thực JWT/API Key, RBAC (`admin`/`editor`/`viewer`), rate limiting, audit log, MCP, Embedding Atlas |
| **Async Worker Tier** | **Dedicated Worker** (`apps/worker/main.py`, `WORKER_REPLICAS=2`) | Tách toàn bộ tác vụ nặng (parse PDF Docling, chunk, enrich, embed) khỏi luồng HTTP, scale ngang độc lập |
| **Metadata & Audit DB** | **PostgreSQL 16** | Lưu bảng `tenants`, `api_keys` (băm SHA-256), `jobs`, `audit_logs` chuẩn ACID |
| **Cache & Broker** | **Redis 7.4 (AOF)** | Rate limiting phân tán theo tenant (`X-RateLimit-*`) và hàng đợi job `BRPOP` độ trễ thấp |
| **Vector Search** | **Qdrant v1.14.1** | Cô lập collection theo từng tenant (`documents_t_<tenant>_<ns>`) với HNSW + payload filtering |
| **Knowledge Graph** | **Neo4j 5.26** | Lưu và duyệt đồ thị thực thể / quan hệ multi-hop |
| **Object Storage** | **MinIO (S3 API)** | Nhân bản bền vững file gốc PDF/DOCX dung lượng lớn theo khóa `tenants/<tenant_id>/...` (AWS SigV4) |
| **Observability** | **Prometheus + Grafana** | Thu thập `/metrics` (req/s, latency, active tenants, job queue, rate limits) + dashboard tự nạp sẵn |

---

## 2. Khởi chạy Enterprise Stack

```bash
# 1. Tạo cấu hình môi trường và đổi toàn bộ mật khẩu / JWT_SECRET / ADMIN_BOOTSTRAP_KEY
cp .env.enterprise.example .env.enterprise
# Gợi ý tạo secret ngẫu nhiên:
# openssl rand -hex 32

# 2. Khởi chạy toàn bộ 11 services (Caddy, Web x2, API x2, Worker x2, Postgres, Redis, Qdrant, Neo4j, MinIO, Prometheus, Grafana)
docker compose -f docker-compose.enterprise.yml up -d --build --wait

# 3. Kiểm tra trạng thái & readiness
docker compose -f docker-compose.enterprise.yml ps
curl -s http://localhost:8080/api/ready
```

- **SaaS Web UI**: `http://localhost:8080` (hoặc `https://<SITE_ADDRESS>` khi đặt domain thực trong `.env.enterprise`)
- **Grafana Dashboard**: `http://127.0.0.1:3000` (tài khoản cấu hình trong `.env.enterprise`, mở sẵn dashboard **Memory Lab Enterprise SaaS Overview**)
- **Prometheus Metrics**: `/api/metrics`

---

## 3. Quy trình Onboarding Tenant & Phân quyền RBAC

1. **Tạo tổ chức (Tenant) mới** với hạn mức riêng (`max_documents`, `max_memories`, `rate_limit_rpm`):

```bash
curl -X POST http://localhost:8080/api/admin/tenants \
  -H "X-Admin-Secret: $ADMIN_BOOTSTRAP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"id":"acme-corp","name":"Acme Corporation","max_documents":50000,"max_memories":500000,"rate_limit_rpm":1200}'
```

2. **Cấp API Key theo vai trò (`admin`, `editor`, `viewer`)**:

```bash
curl -X POST http://localhost:8080/api/admin/api-keys \
  -H "X-Admin-Secret: $ADMIN_BOOTSTRAP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"tenant_id":"acme-corp","name":"prod-agent-writer","role":"editor"}'
```

3. **Đổi API Key lấy JWT ngắn hạn (tùy chọn cho Web/Mobile)**:

```bash
curl -X POST http://localhost:8080/api/auth/token \
  -H "X-API-Key: mlab_..."
```

4. **Đẩy tác vụ xử lý PDF lớn vào Async Worker (`202 Accepted`)**:

```bash
curl -X POST "http://localhost:8080/api/documents/<doc_id>/versions/<version>/process?async_mode=true" \
  -H "X-API-Key: mlab_..." \
  -H "Content-Type: application/json" \
  -d '{"parser":"docling","chunker":"hybrid","enrich":true}'

# Theo dõi tiến độ job:
curl -s http://localhost:8080/api/jobs/<job_id> -H "X-API-Key: mlab_..."
```

5. **Kiểm tra nhật ký kiểm toán (`Audit Logs`)**:

```bash
curl -s http://localhost:8080/api/admin/audit \
  -H "X-Admin-Secret: $ADMIN_BOOTSTRAP_KEY" \
  -H "X-Tenant-ID: acme-corp"
```

---

## 4. Mở rộng quy mô ngang (Horizontal Scaling)

Khi lượng người dùng hoặc khối lượng PDF tăng mạnh:

```bash
# Tăng lên 4 API replicas và 6 Docling Worker replicas không cần dừng dịch vụ:
docker compose -f docker-compose.enterprise.yml up -d --scale api=4 --scale worker=6 --no-recreate
```

> **Lưu ý khi scale đa máy chủ (Multi-Node / Kubernetes)**: thay named volume `shared_artifacts` bằng storage chia sẻ RWX (NFS / EFS / CephFS) hoặc chuyển hoàn toàn sang đọc/ghi trực tiếp qua MinIO/S3 (`S3ObjectMirror`), chạy Qdrant ở chế độ distributed cluster, và cấu hình PostgreSQL Primary + Read Replica.

## Workspace nhiều team

Mỗi tenant là một team. Người dùng đăng nhập qua OIDC, có một vai trò riêng cho từng team. Người tạo tổ chức có thể tạo team trong tổ chức đó. Quyền truy cập tài liệu, memory, jobs và MCP HTTP được kiểm tra theo team trong từng request. API key và JWT cấp từ key giữ phạm vi team, kể cả key có vai trò admin. Hãy chuyển tích hợp quản lý toàn nền tảng sang bootstrap secret ở phía server trước khi nâng cấp.

Khai báo `WORKSPACE_URL` là origin HTTPS của giao diện, cùng `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` và một `JWT_SECRET` ngẫu nhiên dùng chung giữa các replica. Đăng ký callback `https://<host>/api/auth/oidc/callback` tại IdP. Tài khoản nhận lời mời cần claim email đã xác minh. Cấu hình SMTP STARTTLS qua các biến trong `.env.enterprise.example`.

1. Đăng nhập ở thanh bên. Tạo tổ chức đầu tiên hoặc mở liên kết mời. Trong “Tổ chức và team”, chọn một tổ chức mình sở hữu để tạo thêm team.
2. Trong “Quản trị team”, admin mời thành viên, gửi lại hoặc hủy lời mời, sửa vai trò và gỡ thành viên. Lời mời hết hạn sau 7 ngày. Team phải giữ ít nhất một admin sau khi đã có admin cá nhân.
3. Chọn team ở thanh bên. URL giữ team của từng tab. Session cá nhân hết hạn sau 8 giờ. Các lời gọi phía server bằng API key vẫn dùng header như trước.
4. Dashboard quản trị đếm phiên bản tài liệu, memory và byte file nguồn hiện tại. Số job chạy gồm job đang chờ hủy. Platform operator đặt giới hạn qua `PUT /workspace/job-limit` với `{"limit":2}` hoặc `PUT /workspace/storage-limit` với `{"bytes":1073741824}`, kèm bootstrap secret và team đích. Mặc định mỗi team có 2 suất worker và không giới hạn byte nguồn. `POST /jobs/{id}/cancel` hủy ngay job đang xếp hàng. Job đang chạy giữ suất đến khi bước xử lý kết thúc. `POST /jobs/{id}/retry` xếp lại job đã hủy hoặc lỗi.

Khi nâng cấp, sao lưu metadata DB. Migration tự ánh xạ từng tenant hiện có vào một tổ chức riêng, giữ nguyên ID, API key và đường dẫn dữ liệu. Admin có thể mời người quản trị đầu tiên của team cũ qua API bằng key quản trị của team. Các nhãn Neo4j mới tách theo team; bản sao đồ thị trên filesystem lưu dữ liệu cũ.
