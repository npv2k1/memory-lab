# Tệp (Drive): mô hình và API

Tệp là kho file của nhóm, nhận mọi loại tệp. Luồng: **Tệp → Chỉ mục & metadata → Tri thức → Hỏi có trích dẫn**.

Một tệp trong Drive chính là một `Document` đã có: cùng định danh, phiên bản, thùng rác, kho S3 và hạn mức. Drive thêm thư mục, chia sẻ và xem trước.

## Khái niệm

| Khái niệm | Ý nghĩa |
|---|---|
| Không gian | Một memory bank (`bank_id`). Thư mục và tệp luôn thuộc đúng một không gian. |
| Thư mục | `Folder`, lồng nhau qua `parent_id`. `folder_id = null` là gốc không gian. |
| Tệp tìm được | Loại đọc được (PDF, DOCX, Markdown, text, HTML, mã nguồn; thêm ảnh và PDF scan khi đặt `SWIFT_ML_BASE_URL`) và không quá `MAX_INDEX_BYTES`. |
| Chỉ lưu trữ | Mọi tệp khác: có phiên bản, chia sẻ, xem trước, nhưng không vào tìm kiếm. |
| Phiên bản hiện tại | Phiên bản active mới nhất theo `Document.current_since`. Số phiên bản đếm từ 1, cũ đến mới. |

Quy tắc:

- Tải lại nội dung của phiên bản hiện tại vào cùng không gian vẫn là một tệp (định danh theo hash). Nội dung chỉ trùng một phiên bản cũ thì thành tệp mới. Nếu tệp đã có mà người tải không được xem, hệ thống tạo tệp mới với định danh khác, không tiết lộ tệp cũ.
- Phiên bản mới thừa hưởng thư mục, nhãn và quyền của tệp.
- Đổi tên không được đổi phần mở rộng. Thiếu phần mở rộng thì tự thêm.
- Xoá thư mục: mọi tệp bên trong (đệ quy) vào thùng rác, bản ghi thư mục bị xoá. Khôi phục tệp có thư mục đã mất thì tệp về gốc không gian.
- Trang web nạp về nằm trong thư mục “Trang web” của không gian; người dùng chuyển đi thì lần cập nhật sau giữ nguyên chỗ mới.

## Quyền

`AccessPolicy = {everyone: "edit" | "view" | "none", people: {<principal>: "edit" | "view"}}`

- `principal` là chuỗi `actor` của `AuthContext` (API key: `key:{id}:{name}`; JWT: `sub`).
- `access = null` là thừa hưởng: tệp → thư mục → thư mục cha → không gian. Không nơi nào đặt thì mọi người trong tenant có `edit`.
- Tại nơi có chính sách đầu tiên: chủ sở hữu của nơi đó có `edit`; có tên trong `people` thì theo mục đó; còn lại theo `everyone`.
- Chủ sở hữu tệp luôn có `edit` với tệp của mình. Vai trò `admin` luôn có `edit`. Vai trò `viewer` tối đa `view`.
- Không có quyền xem: mọi API trả 404 như tệp không tồn tại, và tệp biến mất khỏi danh sách, tìm kiếm, đoạn trích, thực thể, đồ thị, chủ đề, atlas, run và công cụ MCP. Có `view` mà thử sửa: 403.
- `index_enabled = false` (thư mục hoặc không gian): tệp vẫn xem được nhưng không xuất hiện trong tìm kiếm và Tri thức. `null` ở thư mục là thừa hưởng. Bật lại có hiệu lực ngay, không cần xử lý lại.
- Bản chép lời đi theo quyền của bản ghi: đổi chia sẻ của bản ghi thì bản chép lời đổi theo.
- Xoá thư mục có chia sẻ riêng: chính sách được chép sang từng tệp, nên tệp trong thùng rác hoặc được khôi phục không bị mở rộng quyền.
- Người không phải admin chỉ thấy nhật ký hành động của chính mình.
- `AUTH_MODE=disabled`: mọi người đều là admin, nên quyền được lưu nhưng chưa có tác dụng.

## API

Mọi đường dẫn dùng xác thực và tenant như phần còn lại của API.

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/summary?bank_id=` | viewer | `Summary` (bỏ `bank_id` = mọi không gian) |
| `GET /drive/settings` | viewer | `{transcription: bool, swift_ml: bool, max_upload_bytes, max_index_bytes, backend: "local"\|"s3", auth_enabled: bool, me: Person, my_role}` |
| `GET /drive/spaces` | viewer | `Space[]`; luôn có `default` |
| `PATCH /drive/spaces/{bank_id}` | editor | body `{index_enabled}` → `Space` |
| `GET /drive?bank_id=&folder_id=&recursive=&q=&kind=` | viewer | `Listing`. `q` lọc tên tệp không phân biệt hoa thường và dấu |
| `GET /drive/folders?bank_id=` | viewer | `Folder[]` phẳng, mọi cấp |
| `POST /drive/folders` | editor | body `{name, parent_id?, bank_id}` → 201 `Folder`. Trùng tên trong cùng cấp: 409 |
| `PATCH /drive/folders/{id}` | editor | body một phần `{name?, parent_id?, index_enabled?}` → `Folder`. Chuyển vào chính nó hoặc thư mục con: 422 |
| `DELETE /drive/folders/{id}` | editor | `{deleted: true, trashed_files: n, folders: n}` |
| `POST /documents?folder_id=&bank_id=&tags=` | editor | như cũ, thêm `folder_id` (không gian lấy theo thư mục) |
| `GET /drive/files/{id}` | viewer | `File` + `versions: FileVersion[]` (mới nhất trước) |
| `PATCH /drive/files/{id}` | editor | body một phần `{filename?, folder_id?, tags?}` → `File` |
| `POST /drive/files/{id}/versions` | editor | multipart `file` → 201 `File`; cùng phần mở rộng, khác thì 422 |
| `GET /drive/files/{id}/preview?version=` | viewer | `Preview` |
| `GET /drive/files/{id}/diff?from=&to=` | viewer | `{from, to, rows: [{type: "same"\|"add"\|"del"\|"skip", text, a, b}], truncated}`; tệp không phải text: 422 |
| `GET /drive/files/{id}/activity` | viewer | `Activity[]` mới nhất trước |
| `GET /drive/files/{id}/citations` | viewer | các tìm kiếm **của chính người gọi** có trả về tệp: `[{query, chunk_id, chunk_index, heading, at}]` |
| `POST /drive/files/{id}/extract` | editor | giải nén zip vào thư mục mới cạnh tệp, tối đa 500 tệp mỗi lần → 201 `{folder: Folder, files: n, file_ids: string[], skipped: [{name, reason}]}`. Không có tệp nào mới: 409, không tạo thư mục |
| `POST /drive/files/{id}/transcribe` | editor | 202 job; chưa cấu hình: 409 |
| `GET`, `POST /drive/files/{id}/insights` | viewer, editor | Phân tích tài liệu, xem [bên dưới](#phân-tích-tài-liệu-swift-ml) |
| `/drive/files/{id}/photo`, `/similar`, `/derived/{op}` | viewer, editor | Ảnh: gợi ý chất lượng, ảnh giống, bản tạo thêm; xem [Kho ảnh](#kho-ảnh-swift-ml) |
| `GET /drive/members` | viewer | `Person[]` có `role` |
| `GET /drive/{files\|folders\|spaces}/{id}/access` | viewer | `Sharing` |
| `PUT /drive/{files\|folders\|spaces}/{id}/access` | editor | body `{access: AccessPolicy \| null}` → `Sharing` |
| `POST /drive/trash/empty` | editor | xoá hẳn mọi tệp trong thùng rác mà người gọi được sửa → `{purged: n}` |
| `GET /documents?status=trashed` | viewer | như cũ, thêm `trashed_at`, `chunk_count` |

```ts
type Kind = 'document' | 'code' | 'image' | 'video' | 'audio' | 'sheet' | 'archive' | 'design' | 'other';
type Person = { principal: string; name: string; role?: 'viewer' | 'editor' | 'admin' };

type File = {
  id: string; version: string; filename: string; extension: string; // "pdf", không có dấu chấm
  kind: Kind; mime_type: string; size_bytes: number;
  owner: Person; created_at: string; modified_at: string; modified_by: Person;
  bank_id: string; folder_id: string | null; path: { id: string; name: string }[]; // các thư mục cha, từ gốc
  tags: string[]; source: string; source_uri: string | null;
  version_number: number; version_count: number;
  search: {
    state: 'searchable' | 'processing' | 'failed' | 'not_indexed' | 'storage_only' | 'excluded';
    // not_indexed: đọc được nhưng chưa xử lý; excluded: đã xử lý nhưng index_enabled tắt
    chunk_count: number; entity_count: number; run_id: string | null;
    progress: number; stage: string | null; stages: Record<string, string>;
    error: string | null; updated_at: string | null;
  };
  auto_index: boolean; // client nên gọi /process ngay sau khi tải lên
  my_access: 'edit' | 'view'; shared: boolean; // shared: có chính sách riêng
};
type FileVersion = { version: string; number: number; size_bytes: number; created_at: string; created_by: Person; current: boolean };

type Folder = {
  id: string; name: string; bank_id: string; parent_id: string | null; path: { id: string; name: string }[];
  owner: Person; created_at: string;
  file_count: number; kinds: Partial<Record<Kind, number>>; // đệ quy
  index_enabled: boolean; my_access: 'edit' | 'view'; shared: boolean; shared_with: number;
};
type Space = {
  bank_id: string; name: string; description: string; index_enabled: boolean;
  file_count: number; bytes: number; my_access: 'edit' | 'view'; shared: boolean;
};
type Listing = {
  space: Space; folder: Folder | null; folders: Folder[]; files: File[]; // files: sửa gần nhất trước
  usage: { bytes: number; limit_bytes: number | null; trash_bytes: number; backend: 'local' | 's3' };
};
type Summary = {
  files: number; indexed_files: number; storage_only_files: number; processing: number; failed: number;
  chunks: number; entities: number; relations: number; memories: number; trash: number;
  size_unit: 'tokens' | 'chars'; chunk_size: number; overlap: number;
};
type Sharing = {
  target: { type: 'files' | 'folders' | 'spaces'; id: string; name: string; file_count: number };
  owner: Person | null; access: AccessPolicy | null; // null = thừa hưởng
  effective: AccessPolicy; inherited_from: { type: 'folders' | 'spaces'; id: string; name: string } | null;
  people: (Person & { access: 'edit' | 'view' })[]; member_count: number; can_edit: boolean;
};
type Activity = {
  at: string; actor: Person;
  action: 'uploaded' | 'versioned' | 'renamed' | 'moved' | 'tagged' | 'shared' | 'indexed' | 'index_failed' | 'trashed' | 'restored' | 'transcribed';
  detail: string; version: string | null;
};

type Preview = { kind: Kind; mime_type: string; size_bytes: number; filename: string; version: string } & (
  | { type: 'pdf' | 'image' | 'video' | 'audio' }                       // nội dung lấy từ /source
  | { type: 'text'; language: string | null; markdown: boolean; text: string; line_count: number; truncated: boolean }
  | { type: 'sheet'; sheets: { name: string; rows: string[][]; row_count: number; column_count: number }[]; truncated: boolean }
  | { type: 'archive'; entries: { path: string; dir: boolean; size: number }[]; file_count: number; total_size: number; truncated: boolean; extractable: boolean }
  | { type: 'blocks'; blocks: { type: string; text: string }[] }         // DOCX, lấy từ lần đọc gần nhất
  | { type: 'none'; reason: string }
);
```

`GET /documents/{id}/versions/{v}/source` mở trong trình duyệt với PDF, text (trừ HTML), ảnh bitmap, video và âm thanh; hỗ trợ `Range`. SVG và HTML luôn tải về vì có thể chạy script.

## Cấu hình

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `MAX_UPLOAD_BYTES` | 512 MB | Tệp lớn nhất được lưu |
| `MAX_INDEX_BYTES` | 50 MB | Tệp lớn hơn chỉ lưu trữ |
| `TRANSCRIBE_BASE_URL`, `TRANSCRIBE_MODEL`, `TRANSCRIBE_API_KEY` | trống | API chép lời kiểu OpenAI (`POST /audio/transcriptions`); trống thì nút “Chép lời” tắt |
| `SWIFT_ML_BASE_URL` | trống | Địa chỉ dịch vụ swift-ml (Apple Vision) chạy trên máy Mac; trống thì tắt |
| `SWIFT_ML_TIMEOUT_S` | `60` | Thời gian chờ mỗi request, tính bằng giây |
| `SWIFT_ML_LANGUAGES` | `vi-VT,en-US` | Ngôn ngữ nhận dạng chữ; đổi thì lần xử lý sau tạo run mới |
| `SWIFT_ML_MAX_PARALLEL` | `4` | Số request đồng thời tối đa (1 đến 16) |
| `SWIFT_ML_INSIGHTS` | `true` | Tự phân tích tệp sau khi lập chỉ mục; chỉ có tác dụng khi đã đặt `SWIFT_ML_BASE_URL` |
| `PHOTO_CACHE_MAX_BYTES` | 512 MB | Dung lượng tối đa của bản tạo thêm từ ảnh, mỗi tenant; vượt thì bỏ bản lâu không dùng nhất |

## Ảnh, bản scan và mã QR (swift-ml)

Chỉ có khi đặt `SWIFT_ML_BASE_URL`; để trống thì mọi thứ như khi không có tính năng này.

### Tệp nào tìm được thêm

- Ảnh PNG, JPEG, HEIC, TIFF, WebP, GIF, BMP, AVIF (xét theo nội dung tệp), không quá `MAX_INDEX_BYTES`. SVG, ICO, PSD vẫn chỉ lưu trữ.
- Ảnh được đọc chữ, bảng, danh sách và mã QR/mã vạch. Ảnh không có chữ và mã thì lấy nhãn nhận diện vật thể.
- TIFF nhiều trang được đọc từng trang theo thứ tự, mỗi trang có số trang riêng (swift-ml chỉ đọc trang đầu của một tệp nên từng trang được gửi riêng). Thư mục TIFF được đánh dấu là bản thu nhỏ (`NewSubfileType`) không tính là trang, trừ khi tệp chỉ có bản thu nhỏ.
- PDF scan: trang cần OCR là trang gần như không có lớp chữ (dưới 20 ký tự) nhưng có ảnh, hoặc có dưới 200 ký tự (dấu chữ ký, chân trang của máy quét) trong khi một ảnh phủ ít nhất 70% diện tích trang. Khi trình đọc là `auto` và có ít nhất một trang như vậy, cả tệp dùng trình đọc `apple`; trang còn lại vẫn lấy từ lớp chữ. PDF khác, PDF mã hoá hoặc hỏng vẫn dùng Docling.
- Có thể chọn trình đọc `apple` trong Cài đặt hoặc “Xử lý lại với tuỳ chọn”. `apple` chỉ đọc ảnh và PDF, và không dùng được với cách chia đoạn `hybrid` (cách chia `auto` thành `fixed`).
- Khi `apple` là mặc định (đã lưu trong Cài đặt hoặc từ `.env`) thay vì được chọn cho lần xử lý đó, nó được hiểu là `auto` nếu swift-ml đang tắt, tệp không phải ảnh hay PDF, hoặc cách chia được chọn là `hybrid`: DOCX, Markdown, trang web và bản chép lời vẫn xử lý như thường. Chọn rõ `apple` cho một tệp mà nó không đọc được thì vẫn báo lỗi.
- Trình đọc `auto` cùng cách chia `hybrid` nghĩa là Docling, kể cả với ảnh và PDF scan (giống tệp văn bản).

### Kết quả đọc

- Mỗi đoạn đọc bằng Vision có số trang và `bbox` `{l, t, r, b, coord_origin: "TOPLEFT"}` theo trang như khi hiển thị (đã xoay): đơn vị điểm PDF với PDF, pixel với ảnh. `parsed.json` ghi `width`, `height` của từng trang cùng đơn vị, để tô sáng thì chia cho hai số này. Trang PDF đọc từ lớp chữ không có `bbox`.
- `parsed.json` còn có dữ liệu nhận ra trên trang (ngày, tiền, điện thoại, email, địa chỉ…), mã QR/mã vạch và nhãn ảnh.

### Khi máy Mac tắt

Lần xử lý ảnh hoặc PDF scan bị đánh dấu lỗi kèm thông báo; xử lý lại khi máy Mac đã bật. Không tự chuyển sang Docling. Một trang PDF hoặc TIFF lỗi thì cả run lỗi và thông báo ghi số trang. Gọi xử lý đồng bộ qua API trả về 502 kèm thông báo đó. Khi tắt tính năng, ảnh bị lỗi không có nút “Thử lại” (không có gì đọc được nó). Tệp đã lập chỉ mục vẫn tìm được, các loại tệp khác xử lý như thường.

### Giới hạn

- Trình duyệt không hiển thị HEIC và TIFF nên không có xem trước, và do đó không khoanh được đoạn trên ảnh; chữ vẫn tìm được.
- Chỉ một trang scan là cả tệp PDF dùng trình đọc `apple`: các trang còn lại lấy từ lớp chữ, không qua Docling (không có bố cục, bảng của Docling).
- Ảnh (hoặc trang TIFF) vượt giới hạn điểm ảnh của Pillow (khoảng 89 triệu) bị từ chối.
- TIFF hơn 500 trang bị từ chối trước khi gửi trang nào; hãy tách tệp.
- Mật khẩu, khoá in thành chữ trên ảnh không được che; chỉ nội dung mã mới được che.

### Riêng tư

- Ảnh và trang PDF scan được gửi tới máy chạy swift-ml để nhận dạng; chỉ đặt địa chỉ của máy bạn tin cậy, trên mạng nội bộ.
- Mã QR không bao giờ được mở hay tải. Nội dung bắt đầu bằng `otpauth://` hoặc `otpauth-migration://` được lưu là `<scheme>[đã che]` (ví dụ `otpauth://[đã che]`); trong mã `WIFI:`, mật khẩu (`P:`) và khoá (`K:`) được lưu là `[đã che]`, kể cả phần đứng sau mà không phải một trường `WIFI` đã biết (mã viết sai thì che dư còn hơn để lộ).
- Chỉ nội dung mã được che. Mật khẩu in thành chữ trên ảnh vẫn được đọc và tìm được, và tệp gốc vẫn còn nguyên mã QR với người được xem tệp.
- Nội dung đọc ra đi theo quyền, thùng rác và tenant của tệp. Nhật ký hành động không ghi nội dung tài liệu, chữ đọc được hay nội dung mã QR.

## Phân tích tài liệu (swift-ml)

Mỗi phiên bản tệp đã xử lý có thể được phân tích một lần: dữ liệu nhanh (ngày, tiền, điện thoại, email, địa chỉ, mã), loại tài liệu và các trường, tóm tắt và nhãn gợi ý. Việc này chạy trong job nền `analyze`, không chạy trong request, và không đổi trạng thái tìm kiếm của tệp.

### Khi nào chạy

- Tự động sau khi lập chỉ mục thành công, khi đã đặt `SWIFT_ML_BASE_URL` và `SWIFT_ML_INSIGHTS` không tắt, và chỉ cho tài liệu, bảng tính, ảnh do người dùng tải lên. Trang web, mã nguồn và tệp do hệ thống tạo (bản chép lời, nhận theo nhãn “chép lời”) không tự chạy; vẫn phân tích tay được mọi tệp đã lập chỉ mục. Phân tích thất bại thì lần xử lý sau xếp lại.
- Xử lý lại ra cùng run id thì không chạy lại. Ra run id khác (đổi trình đọc hay tham số) thì bản phân tích thành cũ: tệp được tự phân tích sẽ chạy lại (kể cả khi lần xử lý đó xảy ra trong lúc đang phân tích), tệp khác hiện “Kết quả cũ” (`outdated: true`).
- `POST /drive/files/{id}/insights` (nút “Phân tích”, “Thử lại”, “Phân tích lại”) luôn chạy lại, trừ khi đang có job cho phiên bản đó. Tệp chưa từng xử lý: 409.
- Tệp cũ không tự được phân tích.

### API

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/files/{id}/insights?version=` | viewer | `{available: bool, insights: Insights \| null, job: Job \| null, outdated: bool}`. Job `running` quá 1 giờ (worker đã chết) được trả về là `failed` kèm lý do, để thử lại |
| `POST /drive/files/{id}/insights` | editor | 202 job; phải sửa được tệp. Chưa cấu hình hoặc tệp chưa xử lý: 409 |
| `GET /drive?...&date_from=&date_to=&amount_min=&amount_max=` | viewer | `Listing` chỉ còn các tệp có ngày trong khoảng và có số tiền (đồng) trong khoảng. Ngày dạng `YYYY-MM-DD` |

Quyền, thùng rác và tenant theo tệp. Xoá hẳn một phiên bản thì xoá bản ghi của nó.

Khi đang lọc theo ngày hoặc số tiền, web tìm cả trong thư mục con và ẩn thư mục, như khi tìm theo tên. Bộ lọc chỉ xét dữ liệu nhanh của phiên bản hiện tại; tệp chưa phân tích bị loại khỏi kết quả. Mỗi request lọc tốn một `stat` cho mỗi tệp còn lại sau các bộ lọc khác; mỗi bản ghi chỉ được đọc lại khi nó thay đổi (bộ nhớ đệm trong tiến trình, tối đa 20.000 bản ghi).

### Bản ghi

`drive/insights/{id}-{version}.json`, `schema: 1`. Thêm trường mới không cần đổi `schema`.

```ts
type Insights = {
  schema: 1; document_id: string; version: string; job_id: string | null;
  run_id: string | null;  // lần xử lý mà bản ghi được đọc từ đó
  quick: null | {
    dates: Entry<string>[]; money: (Entry<number> & { currency: string | null })[];
    phones: Entry<string>[]; emails: Entry<string>[]; addresses: Entry<string>[];
    codes: { symbology: string; payload: string; page: number | null }[];  // đã che như ở trên
  };
  doc_type: 'hoa_don' | 'hop_dong' | 'bien_lai' | 'khac' | null;
  currency: string | null;  // 'VND', hoặc ngoại tệ của các số tiền; null khi loại không có trường
  fields: Record<string, Field>;
  items: Record<'name' | 'quantity' | 'amount', Field>[];  // chỉ hóa đơn; dòng thiếu cột thì thiếu khoá
  needs_review: ('missing_total' | 'missing_lines' | 'total_mismatch' | 'foreign_currency' | 'empty_cell'
    | 'unclear_date' | 'unclear_amount' | 'value_not_in_source' | 'partial')[];
  summary: string | null; summary_partial: boolean;
  summary_unverified: boolean;  // tóm tắt có số, ngày hoặc số điện thoại không thấy trong tài liệu
  suggested_tags: string[];  // chỉ là gợi ý; nhãn của tệp chỉ đổi khi người dùng bấm
  analyzed_at: string | null;  // null: chưa xong
};
type Entry<T> = { text: string; value: T | null; page: number | null };  // value null = mơ hồ
type Field = {
  value: string | number | null;  // ngày là ISO `YYYY-MM-DD`; null = không có giá trị chắc chắn
  in_source: boolean; page: number | null;
  raw?: string | null;  // chữ đã đọc khi không có value
  currency?: string;  // số tiền ngoại tệ: value null, raw giữ con số
  verified?: boolean;  // quantity, amount của dòng: thấy đúng trên dòng có tên hàng
};
```

Trường theo loại:

- `hoa_don`: `invoice_number`, `date`, `seller`, `buyer`, `total`, `tax`, `discount`, kèm `items`.
- `bien_lai`: `receipt_number`, `date`, `payer`, `payee`, `total`, `description`.
- `hop_dong`: `contract_number`, `subject`, `party_a`, `party_b`, `signed_date`, `effective_date`, `end_date`, `total`.

### Cách đọc

- Mọi khối chữ, kể cả chữ OCR, được đọc bằng biểu thức chính quy. Trang đọc bằng Vision được thêm những gì chỉ bộ nhận dạng của Apple thấy (địa chỉ chỉ có từ đây); mỗi giá trị ghi một lần cho mỗi trang. Ngày hiểu là ngày/tháng/năm.
- Tiền: `125.000 đ`, `125,000 VND`, `1 250 000 đ`, `1,5 triệu`, `1 triệu 500 nghìn`, `1 tỷ 200 triệu`, `2 triệu rưỡi`, `-125.000 đ`. Nguyên tắc: để trống và cảnh báo còn hơn sai. `2 triệu 5`, `1 tỷ hai trăm triệu`, `1,500 triệu`, ngày `15/03/26` hay `31/02/2026`, và số viết cách bằng khoảng trắng đứng sau một chữ không phải từ chỉ tiền (`SL 2 125 000 đ`) giữ chữ gốc, `value` trống. `1tr5`, `500k` không được nhận.
- Số tiền của trường là ngoại tệ khi tài liệu viết đúng số đó với ngoại tệ, hoặc cả tài liệu chỉ có ngoại tệ. Không quy đổi, web không bao giờ ghi “đ” cho số đó.
- `needs_review`: thiếu tổng tiền; không còn dòng hàng; tổng các dòng cộng thuế trừ giảm giá khác tổng tiền (tổng bằng đúng tổng các dòng dù có thuế chỉ được chấp nhận khi chữ ghi giá đã gồm thuế); ngoại tệ (khi đó không so tổng); bảng có ô trống dưới dòng tiêu đề (dịch vụ hay đọc sót số một chữ số); ngày hoặc số tiền không rõ; giá trị không thấy trong tài liệu; chỉ đọc được một phần.
- Dòng hàng có tên bắt đầu bằng “tổng”, “cộng”, “thành tiền” (không phân biệt dấu, hoa thường) bị bỏ. Hạn chế: mặt hàng tên “Công tơ…”, “Công tắc…” cũng bị bỏ, khi đó `total_mismatch` hoặc `missing_lines` báo để xem lại.
- Thành tiền 0 của một dòng được giữ; 0 ở trường khác nghĩa là không có.
- `partial`: câu trả lời thiếu khoá, dòng thiếu khoá, hoặc danh sách dòng dài sát giới hạn token. Danh sách nhãn sai dạng làm job thất bại (`SwiftMLError`).
- `summary_unverified` so số đã chuẩn hóa (`12 triệu` = `12.000.000`), ngày và số điện thoại. Nó không phát hiện được số có trong tài liệu nhưng gắn sai chỗ.
- Mô hình có 8.192 token cho cả vào và ra. Tài liệu dài được chia theo `token-count`, tối đa 6 phần (trường lấy từ 3 phần đầu), tối đa 12 lời gọi LLM mỗi tệp. Quá 6 phần thì `summary_partial`; loại có trường mà quá 3 phần, hoặc câu trả lời bị cắt vì hết giới hạn token, thì `partial`. Dưới 40 ký tự thì không gọi LLM.
- Chỉ dùng `on_device`. Chữ của tài liệu nằm giữa hai dấu phân cách và được dặn là dữ liệu.
- Hạn chế đã biết: chữ cố ý gài trong tài liệu vẫn có thể làm sai chính bản ghi của tài liệu đó (loại, trường, tóm tắt, nhãn gợi ý). Nó không kích hoạt hành động nào: câu trả lời chỉ được ghi vào bản ghi, nhãn chỉ thêm khi người dùng bấm.
- LLM lỗi: dữ liệu nhanh vẫn được giữ, job thất bại kèm lý do, bấm “Thử lại” để làm tiếp.

## Kho ảnh (swift-ml)

Ảnh giống và ảnh trùng, gợi ý chất lượng, bản quét gọn, tách nền và ảnh thu nhỏ. Chỉ có khi đặt `SWIFT_ML_BASE_URL`, không cần công tắc nào khác; để trống thì không có phần này và các đường dẫn tạo dữ liệu trả 409.

### Khi nào chạy

- Ảnh (PNG, JPEG, HEIC, TIFF, WebP, GIF, BMP, AVIF) được lập chỉ mục thì job nền `photo` lấy dấu ảnh (`featureprint`) và gợi ý chất lượng. Bật tính năng không tự xử lý ảnh đã có: ảnh cũ chỉ được xử lý khi bạn bấm “Tìm ảnh giống” trên ảnh đó (cần quyền sửa), hoặc khi chính bạn xử lý lại tệp.
- Vì vậy “Tìm ảnh giống” chỉ so với những ảnh đã có dấu ảnh.
- Job lỗi không đổi trạng thái tìm kiếm của tệp; bấm “Thử lại” để chạy lại. Máy Mac không trả lời thì job dừng ở lời gọi đầu tiên; gợi ý nào máy chủ không trả được (HTTP 404, 415, 422, 501) thì bỏ qua.
- Job ảnh xếp sau mọi job khác (lập chỉ mục, phân tích) đang chờ trong cùng hàng đợi. Job đang chạy thì không bị ngắt.

### API

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/files/{id}/photo?version=` | viewer | `{available, applicable, comparable, analyzed, hints: ("blurry"\|"tilted")[], job}` |
| `POST /drive/files/{id}/photo?version=` | editor, được sửa tệp | 202 job; chưa cấu hình: 409; không phải ảnh: 422 |
| `GET /drive/files/{id}/similar?version=` | viewer | `{ready, best, items: [{id, version, filename, size_bytes, score, duplicate, best, hints}]}`; `ready: false` khi ảnh chưa có dấu ảnh |
| `GET /drive/files/{id}/derived/{scan\|cutout\|thumbnail}?version=&download=` | viewer | tệp ảnh; không làm được: 422 kèm lý do; máy Mac tắt: 502 |

### Ảnh giống và ảnh trùng

- Tối đa 20 ảnh, gần nhất trước, không gồm chính nó. Kết quả được lọc theo quyền, thùng rác, tenant và thư mục đã tắt tìm kiếm ngay lúc hỏi; không có số đếm hay dấu hiệu nào về tệp ẩn. Chỉ phiên bản hiện tại của mỗi tệp.
- Điểm là cosine giữa hai dấu ảnh (768 số, lưu ở collection Qdrant riêng `<collection>_photos`). Từ 0,85 thì được liệt kê là “Tương tự”, từ 0,99 có thể được gắn “Có thể trùng” (xem [điều kiện về chữ](#khi-nào-là-có-thể-trùng)). Trong nhóm trùng, ảnh không bị mờ và có điểm `aesthetics` cao nhất được đánh dấu. Đây chỉ là gợi ý: không gì bị xóa hay gộp.
- Ảnh có cạnh dài hơn 360 px được thu về 360 px trước khi lấy dấu; gửi nguyên cỡ thì bản đổi cỡ của một ảnh có thể thấp điểm hơn ảnh khác hẳn. Ảnh nhỏ hơn giữ nguyên cỡ: đã đo, phóng to lên 360 px không khớp tốt hơn. Vì vậy bản thu rất nhỏ khớp kém (cạnh 240 px: 0,78–0,92; 120 px: 0,63–0,86) và có thể không được liệt kê.
- **HEIC không được so sánh**: ở đây không giải mã được HEIC để đưa về cùng cỡ, nên không lấy dấu ảnh. Job vẫn chạy để có gợi ý chất lượng; giao diện ghi “Chưa so sánh được ảnh HEIC”.
- Ngưỡng đo trên ảnh tổng hợp (24 ảnh gốc), chưa phải ảnh thật:

| So với ảnh gốc | Thấp nhất | Ghi chú |
|---|---|---|
| Đổi cỡ 50% | 0,975 | hình phẳng thấp nhất; cảnh và giấy tờ ≥ 0,997 |
| Nén JPEG 35 | 0,990 | |
| Đổi cỡ 25% | 0,878 | thường không được gắn “trùng” với hình phẳng và giấy tờ |
| Cắt 3% / 8% | 0,952 / 0,933 | thường chỉ là “giống” với giấy tờ |
| Ảnh khác nhau | cao nhất 0,987 | hai trang chữ khác nội dung |

#### Khi nào là “Có thể trùng”

Dấu ảnh không phân biệt được hai tờ cùng mẫu (hai hóa đơn chỉ khác số tiền đạt trên 0,999), nên ngoài điểm từ 0,99 còn so chữ đã lập chỉ mục của hai phiên bản hiện tại (chỉ của tệp người gọi được xem):

- Cả hai không có chữ (ảnh chụp): chỉ theo dấu ảnh.
- Cả hai có chữ: mọi con số phải giống nhau, đúng số lần, và phần chữ (bỏ hoa thường, dấu câu, khung bảng) giống từ 0,98 (tỉ lệ ký tự chung theo `difflib`, tìm theo từng từ rồi chỉ so ký tự ở chỗ khác nhau; dài quá 20.000 ký tự thì phải bằng hẳn). Mỗi lần hỏi chỉ dành 2 giây để so chữ: cặp chưa kịp so, hoặc chữ lặp lại vài từ hàng nghìn lần, chỉ là “Tương tự”. Chữ có phần `[đã che]` thì không coi là trùng.
- Chữ của một bên chưa có (chưa lập chỉ mục, đang xử lý lại): không coi là trùng, kể cả khi bên kia đã biết là không có chữ, cho đến khi cả hai đã đọc xong.
- Không đạt thì chỉ là “Tương tự”.

Đo trên hóa đơn tiếng Việt tổng hợp đọc qua swift-ml: bản nén JPEG hoặc đổi cỡ 50% đạt 0,984–0,988; đổi tên người mua hoặc tên mặt hàng còn 0,96–0,97; khác tổng tiền, địa chỉ hay số hóa đơn bị loại nhờ con số. Hai hạn chế:

- Tên chỉ khác một, hai ký tự (“Mẫu” và “Mậu”) đạt 0,99: không tách được khỏi lỗi đọc chữ. Hãy mở cả hai để so sánh trước khi xóa.
- Ngược lại, nhiều bản sao thật chỉ được ghi “Tương tự”: khi đổi cỡ 75%, 40%, 30% OCR đã sót chữ số đứng một mình trong bảng, và cắt 3% còn 0,95.

### Gợi ý chất lượng

“Ảnh có thể bị mờ” khi `lens-smudge` ≥ 0,9; “Ảnh có thể bị nghiêng” khi góc đường chân trời từ 3 đến 45 độ. Máy chủ không đưa ra giá trị thì không hiện gì. Gợi ý không chặn thao tác nào. `lens-smudge` đo ống kính bẩn nên có thể sót ảnh mờ hoặc báo nhầm ảnh nhiều nhiễu.

### Bản tạo thêm

- Làm khi được yêu cầu: `scan` (`document-scan`), `cutout` (`foreground`, PNG trong suốt), `thumbnail` (hình vuông tối đa 320 px quanh chủ thể theo `saliency`; không làm được cho HEIC). Ảnh lớn hơn `MAX_INDEX_BYTES` không được xử lý.
- Cache ở `DATA_DIR/drive/derived`, theo hash nội dung của phiên bản và loại, giới hạn `PHOTO_CACHE_MAX_BYTES`; tệp tạm bỏ lại quá 5 phút được dọn. Trình duyệt không được lưu (`Cache-Control: private, no-store`). Nhiều request cùng lúc cho một bản chỉ gọi API một lần. Câu trả lời “không có chủ thể” hoặc “không thấy trang giấy” cũng được nhớ.
- Ảnh gốc không bao giờ bị sửa hay thay. Bản tạo thêm theo đúng quyền của tệp gốc, gửi kèm `nosniff`.

### Xóa, thùng rác và dựng lại

- Vào thùng rác thì ảnh biến khỏi kết quả; xóa hẳn thì xóa cả dấu ảnh, bản ghi và bản tạo thêm. Dấu ảnh được xóa trước tiên: Qdrant không xóa được thì lần xóa hẳn đó báo lỗi và chưa có gì thay đổi, chỉ cần xóa lại. “Dọn thùng rác” không báo lỗi theo từng tệp: cả lần gọi báo lỗi, các tệp chưa xóa vẫn ở thùng rác.
- Dấu ảnh cũng được lưu trong `DATA_DIR/drive/photos`, nên mất Qdrant không phải gọi lại API: collection thiếu, hoặc lần điền trước dừng giữa chừng, được điền lại ở lần dùng tiếp theo; hoặc chạy `memory-lab rebuild-photos`.
- Với S3, `reindex-catalog` **không** khôi phục được dấu ảnh (chúng chỉ nằm trong `DATA_DIR`): sau đó phải bấm lại trên từng ảnh.
