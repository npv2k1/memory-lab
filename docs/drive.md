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
- Bản chép lời đi theo quyền của bản ghi: đổi chia sẻ của bản ghi thì bản chép lời đổi theo, và bản dịch của bản chép lời đổi theo tiếp. Chuyển thư mục của bản ghi thì bản chép lời còn nằm cùng thư mục với nó đi theo; bản chép lời bạn đã chuyển đi nơi khác thì ở yên, bản dịch của nó cũng vậy.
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
| `GET /drive/files/{id}/transcribe` | viewer | `{options: [{locale, service: "transcribe"\|"swift_ml"}], default, note}` |
| `POST /drive/files/{id}/transcribe?locale=` | editor | 202 job; chưa cấu hình: 409; ngôn ngữ không dùng được: 422; xem [Âm thanh và video](#âm-thanh-và-video-swift-ml) |
| `GET`, `POST /drive/files/{id}/video` | viewer, editor | Khung hình đại diện và đoạn nổi bật của video |
| `GET /drive/files/{id}/speech`, `/speech/{n}` | viewer | Nghe tài liệu |
| `GET`, `POST /drive/files/{id}/insights` | viewer, editor | Phân tích tài liệu, xem [bên dưới](#phân-tích-tài-liệu-swift-ml) |
| `/drive/files/{id}/photo`, `/similar`, `/derived/{op}` | viewer, editor | Ảnh: gợi ý chất lượng, ảnh giống, bản tạo thêm; xem [Kho ảnh](#kho-ảnh-swift-ml) |
| `/drive/spaces/{bank_id}/faces` | viewer, admin | Nhóm ảnh theo khuôn mặt, mặc định tắt; xem [bên dưới](#nhóm-khuôn-mặt-swift-ml) |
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
| `TRANSCRIBE_BASE_URL`, `TRANSCRIBE_MODEL`, `TRANSCRIBE_API_KEY` | trống | API chép lời kiểu OpenAI (`POST /audio/transcriptions`); trống cả cái này lẫn `SWIFT_ML_BASE_URL` thì nút “Chép lời” tắt |
| `SWIFT_ML_BASE_URL` | trống | Địa chỉ dịch vụ swift-ml (Apple Vision) chạy trên máy Mac; trống thì tắt |
| `SWIFT_ML_TIMEOUT_S` | `60` | Thời gian chờ mỗi request, tính bằng giây; kết nối chờ tối đa 5 giây |
| `SWIFT_ML_LANGUAGES` | `vi-VT,en-US` | Ngôn ngữ nhận dạng chữ; đổi thì lần xử lý sau tạo run mới |
| `SWIFT_ML_MAX_PARALLEL` | `4` | Số request đồng thời tối đa (1 đến 16). Nên để ít nhất 2: để 1 thì một lần chép lời, phân tích video hay nhóm khuôn mặt giữ lượt duy nhất tới khi xong, mọi cuộc gọi khác phải chờ (xem trước bỏ cuộc sau 1 giây) |
| `SWIFT_ML_INSIGHTS` | `true` | Tự phân tích tệp sau khi lập chỉ mục; chỉ có tác dụng khi đã đặt `SWIFT_ML_BASE_URL` |
| `PHOTO_CACHE_MAX_BYTES` | 512 MB | Dung lượng tối đa của bản tạo thêm từ ảnh, mỗi tenant; vượt thì bỏ bản lâu không dùng nhất |
| `SWIFT_ML_MEDIA_TIMEOUT_S` | `600` | Thời gian chờ của chép lời, phân tích video và nhóm khuôn mặt (tạo giọng đọc dùng `SWIFT_ML_TIMEOUT_S`). Ba việc này chiếm nhiều nhất `SWIFT_ML_MAX_PARALLEL` − 1 lượt gọi cùng lúc |
| `SWIFT_ML_SPEECH_LOCALE` | trống | Ngôn ngữ (ví dụ `en-US`) được chọn sẵn để chép lời bằng swift-ml; request không nêu ngôn ngữ chỉ dùng nó khi không có `TRANSCRIBE_*` |
| `SWIFT_ML_VIDEO` | `true` | Tự đọc khung hình của video mới tải lên |
| `SPEECH_CACHE_MAX_BYTES` | 200 MB | Dung lượng tối đa của giọng đọc đã tạo, mỗi tenant |

## Khi máy Mac không trả lời

- Kết nối tới swift-ml chờ tối đa 5 giây, kể cả gửi âm thanh và video.
- Những cuộc gọi chỉ vì một trang đang mở (thông tin “Nghe”, danh sách ngôn ngữ chép lời, giọng đọc) chờ tối đa 5 giây, chờ lượt tối đa 1 giây, và sau một lần không kết nối được thì trong 45 giây báo lỗi ngay mà không gọi. Việc người dùng bấm (chép lời, nghe một đoạn) và job nền vẫn gọi thật; gọi được một lần là hết chặn. Mỗi tiến trình tự nhớ trạng thái này.
- Hộp “Chép lời” khi đó vẫn mời dịch vụ `TRANSCRIBE_*` và nói rằng không liên lạc được máy Mac.

## Quay lại phiên bản cũ

Trước khi chạy lại bản Memory Lab chưa có các tính năng swift-ml:

1. Tắt “Nhóm khuôn mặt” ở mọi không gian. Bản cũ không biết dữ liệu khuôn mặt nên xóa hẳn tệp không xóa được nó.
2. Ngừng tải lên và bấm chạy, để hàng đợi cạn. Bản cũ không chạy được job `analyze`, `translate`, `photo`, `video`, `faces` (báo lỗi), và job chép lời đã chọn ngôn ngữ của swift-ml sẽ bị nó gửi tới `TRANSCRIBE_*`.
3. Còn lại trong dữ liệu và bản cũ không xóa khi xóa hẳn tệp: `DATA_DIR/drive/{insights,expenses,translations,videos,speech,speech-voices,derived,photos}`, vector ảnh trong Qdrant, và các đoạn chữ đã đọc từ ảnh, video trong chỉ mục (tới khi xử lý lại). Đừng xóa `drive/expenses` nếu còn định nâng cấp lại: đó là ghi nhớ để không ghi một hóa đơn hai lần.
4. Bản dịch và bản chép lời thành tệp thường: không còn theo quyền, thư mục và thùng rác của tệp gốc. Đổi quyền tệp gốc thì nhớ đổi cả chúng.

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

- Tự động sau khi lập chỉ mục thành công, khi đã đặt `SWIFT_ML_BASE_URL` và `SWIFT_ML_INSIGHTS` không tắt, và chỉ cho tài liệu, bảng tính, ảnh do người dùng tải lên. Trang web, mã nguồn và tệp do hệ thống tạo (bản chép lời, nhận theo nhãn “chép lời”; bản dịch, nhận theo bản ghi dịch) không tự chạy; vẫn phân tích tay được mọi tệp đã lập chỉ mục. Phân tích thất bại thì lần xử lý sau xếp lại.
- Job phân tích tự xếp không ai chờ, nên chạy sau mọi job người dùng đang chờ (lập chỉ mục, chép lời, dịch, nút “Phân tích”), và trước job ảnh, video. Bấm “Phân tích” cho tệp đang có job tự xếp còn chờ thì job đó được đưa lên trước.
- Xử lý lại ra cùng run id thì không chạy lại. Ra run id khác (đổi trình đọc hay tham số) thì bản phân tích thành cũ: tệp được tự phân tích sẽ chạy lại (kể cả khi lần xử lý đó xảy ra trong lúc đang phân tích), tệp khác hiện “Kết quả cũ” (`outdated: true`). Bản phân tích đã xong của lần xử lý cũ được giữ (đánh dấu cũ) cho tới khi bản mới xong; phân tích lại thất bại thì nó vẫn còn. Bản cũ không dùng để ghi vào sổ chi tiêu.
- `POST /drive/files/{id}/insights` (nút “Phân tích”, “Thử lại”, “Phân tích lại”) luôn chạy lại, trừ khi đang có job cho phiên bản đó. Tệp chưa từng xử lý: 409.
- Tệp cũ không tự được phân tích.

### API

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/files/{id}/insights?version=` | viewer | `{available: bool, insights: Insights \| null, job: Job \| null, outdated: bool}`. Job `running` quá 1 giờ, hoặc quá hai lần `SWIFT_ML_MEDIA_TIMEOUT_S` nếu lâu hơn (worker đã chết), được trả về là `failed` kèm lý do, để thử lại |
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
- Tiền: `125.000 đ`, `125,000 VND`, `1 250 000 đ`, `1,5 triệu`, `1 triệu 500 nghìn`, `1 tỷ 200 triệu`, `2 triệu rưỡi`, `1tr5`, `1tr`, `500k`, `-125.000 đ`. Nguyên tắc: để trống và cảnh báo còn hơn sai. `2 triệu 5`, `1tr 200`, `1 tỷ hai trăm triệu`, `1,500 triệu`, ngày `15/03/26` hay `31/02/2026` giữ chữ gốc, `value` trống. Phần trăm hoặc số đếm đứng sau (`5 triệu 10%`, `10 triệu 13 tháng`, `3 triệu 2 phòng`) không thuộc số tiền. `k`, `tr` chỉ nhận khi đứng riêng: `4K`, `10k Ω`, `A500k`, `500k-A` không phải tiền (`k` không có đơn vị tiền cần số từ 10 trở lên).
- Số viết cách bằng khoảng trắng: đứng sau một chữ không phải từ chỉ tiền (`SL 2 125 000 đ`) thì để trống. Khi có thể là số lượng kèm đơn giá (`SL: 2 125 000 đ`, ô bảng `10 125 000 đ`) cũng để trống, trừ khi ô khác của bảng quyết định được: dòng tổng cộng, hoặc cột số lượng đã có số. `125 000`, `10 000 000` chỉ có một cách đọc.
- Số tiền của trường là ngoại tệ khi tài liệu viết đúng số đó với ngoại tệ, hoặc tài liệu gọi tên ngoại tệ (`USD`, `EUR`, `$`, `€`…, kể cả tách khỏi con số như `Đơn vị tính: USD`, `Total (USD)`) mà không số tiền nào ghi đồng. Nếu có cả hai, số không tự ghi đơn vị bị để trống (`currency: ""`, bản ghi `currency: null`) và cảnh báo `foreign_currency`. Mã tiền chỉ nhận khi là cả từ viết hoa; `SGD` chỉ nhận trong ngoặc hoặc sau “đơn vị tính”, “currency” (vì còn nghĩa “Sở Giao Dịch”). Không quy đổi, web không bao giờ ghi “đ” cho số đó.
- `needs_review`: thiếu tổng tiền; không còn dòng hàng; tổng các dòng cộng thuế trừ giảm giá khác tổng tiền (tổng bằng đúng tổng các dòng dù có thuế chỉ được chấp nhận khi chữ ghi giá đã gồm thuế); ngoại tệ (khi đó không so tổng); bảng có ô trống dưới dòng tiêu đề (dịch vụ hay đọc sót số một chữ số); ngày hoặc số tiền không rõ; giá trị không thấy trong tài liệu; chỉ đọc được một phần.
- Tổng tiền, thuế, giảm giá, số tiền dòng hàng hoặc ngày không thấy trong chữ của tài liệu thì để trống (không giữ số mô hình đọc), chỉ còn lý do `value_not_in_source`. Lọc theo số tiền tính cả tổng tiền đã đối chiếu của bản phân tích, đúng số mà bản nháp chi tiêu điền sẵn.
- Dòng hàng bị bỏ khi tên bắt đầu bằng “tổng”, “cộng”, “thành tiền” (đúng dấu, cả từ), hoặc tên viết không dấu là đúng một nhãn dòng tổng (“Tong cong”, “Cong”, “Cong tien hang”, “Total”). “Công tơ”, “Công tắc”, “Cổng” là mặt hàng.
- Thành tiền 0 của một dòng được giữ; 0 ở trường khác nghĩa là không có.
- `partial`: câu trả lời thiếu khoá, dòng thiếu khoá, hoặc danh sách dòng dài sát giới hạn token. Danh sách nhãn sai dạng làm job thất bại (`SwiftMLError`).
- `summary_unverified` so số đã chuẩn hóa (`12 triệu` = `12.000.000`), ngày và số điện thoại. Ngày, tháng, năm của một ngày trong tài liệu chỉ được chấp nhận khi tóm tắt viết như một phần của ngày. Nó không phát hiện được số có trong tài liệu nhưng gắn sai chỗ, hay câu đảo vai các bên; vì vậy web luôn ghi cạnh tóm tắt: “Tóm tắt do AI viết, hãy đối chiếu bản gốc.”
- Mô hình có 8.192 token cho cả vào và ra. Tài liệu dài được chia theo `token-count`, tối đa 6 phần (trường lấy từ 3 phần đầu), tối đa 12 lời gọi LLM mỗi tệp. Quá 6 phần thì `summary_partial`; loại có trường mà quá 3 phần, hoặc câu trả lời bị cắt vì hết giới hạn token, thì `partial`. Dưới 40 ký tự thì không gọi LLM.
- Chỉ dùng `on_device`. Chữ của tài liệu nằm giữa hai dấu phân cách và được dặn là dữ liệu.
- Hạn chế đã biết: chữ cố ý gài trong tài liệu vẫn có thể làm sai chính bản ghi của tài liệu đó (loại, trường, tóm tắt, nhãn gợi ý). Nó không kích hoạt hành động nào: câu trả lời chỉ được ghi vào bản ghi, nhãn chỉ thêm khi người dùng bấm.
- LLM lỗi: dữ liệu nhanh vẫn được giữ, job thất bại kèm lý do, bấm “Thử lại” để làm tiếp.

## MCP cho agent (UC19)

Công cụ tài liệu của MCP chỉ đọc: không chạy phân tích hay dịch, không gọi swift-ml, không đụng tới ezBookkeeping, không trả bản ghi chi tiêu. Khoá cũ giữ nguyên tên và kiểu; dữ liệu mới nằm trong khoá mới, không có gì để nói thì không có khoá.

- `document_get` thêm:
  - `analysis`: `doc_type`, `language`, `currency`, `needs_review`, `outdated` (chỉ khi đã phân tích xong; `language`, `currency`, `needs_review` trống thì bỏ).
  - `document_content`: `fields` (kèm `in_source`, `page`), `items`, `summary {text, unverified, partial}`, `codes` (đã che như trên), `image_labels`, và `notice`. Chỉ có ở trang đầu (`offset=0`). Đây là chữ lấy từ tệp, cũng như `filename`, `toc`, `topics`, `chunks`: dữ liệu, không phải lệnh.
  - `image_hints` (`blurry`, `tilted`); `related.translation {document_id, outdated}` và `related.transcript {document_id}`, chỉ khi người gọi được xem tệp đó.
  - Giới hạn: giá trị trường và ô 300 ký tự, 50 dòng hàng, tóm tắt 2.000, 20 mã (mỗi nội dung 500 ký tự), 20 nhãn ảnh. Phần bị cắt được ghi tên trong `document_content.truncated`.
- `document_search` thêm `insight {doc_type?, date?, amount_vnd?, code_kinds?, needs_review?, outdated?}` cho đoạn thuộc tệp có bản ghi phân tích; `date`, `amount_vnd` chỉ là giá trị thấy trong chữ của tệp. Loại `khac` không được nêu.
- `document_search` nhận thêm `date_from`, `date_to`, `amount_min`, `amount_max`, `language`, lọc như danh sách Drive (mọi ngày, mọi số tiền trong tệp; tệp chưa phân tích bị loại). Khi có bộ lọc, máy chủ tìm trước những tệp người gọi được xem và khớp bộ lọc rồi chỉ tìm trong đó (tối đa 1.000 tệp mới nhất). Khi kết quả có thể thiếu (vượt 1.000 tệp, hoặc `versions=all` có đoạn của phiên bản không khớp chiếm chỗ) thì câu trả lời có `may_be_incomplete: true` và `reason`. Không lọc được theo loại vì danh sách Drive chưa lọc theo loại.
- `image_similar {document_id, limit=20}`: cùng kết quả và quyền như `GET /drive/files/{id}/similar` cho phiên bản hiện tại; `possible_duplicate`, `suggested_keep` chỉ là gợi ý. Không tạo dấu ảnh: `ready: false` kèm `reason` là `feature_off`, `not_an_image`, `heic_not_supported` hoặc `not_compared`.
- Tệp bị ẩn, trong thùng rác, ở thư mục tắt lập chỉ mục, khác bank được hỏi hay khác tenant đều trả lời “Document not found” như tệp không tồn tại; kết quả giống, `possible_duplicate` và `suggested_keep` cũng chỉ tính trên tệp trong bank được hỏi.

## Ghi hóa đơn vào ezBookkeeping

Từ bản phân tích của một hóa đơn hoặc biên lai, người dùng soạn một giao dịch chi và tự bấm ghi. Không có gì được gửi trước lần bấm đó; mở bản nháp chỉ đọc danh sách tài khoản và danh mục.

### Cấu hình

Chỉ qua biến môi trường: `EZBOOKKEEPING_BASE_URL`, `EZBOOKKEEPING_TOKEN` (API token của ezBookkeeping), `EZBOOKKEEPING_ACCOUNT_ID`, `EZBOOKKEEPING_CATEGORY_ID` (hai giá trị chọn sẵn trong bản nháp). Thiếu URL hoặc token thì tính năng tắt và web không hiện nút. Địa chỉ `http://` được chấp nhận (mạng nhà): khi đó token đi trong mạng không mã hoá. Token không xuất hiện trong log, lỗi, câu trả lời API hay web. Không dùng proxy của môi trường và không đi theo chuyển hướng.

### Quyền

Cả bản cài đặt chỉ có một sổ, nên chỉ tenant mặc định được dùng, với vai trò editor trở lên và quyền sửa đúng tệp đó.

### API

| Lời gọi | Kết quả |
|---|---|
| `GET /drive/files/{id}/expense` | `{available, version, record}`; không gọi tới sổ |
| `GET /drive/files/{id}/expense/draft` | giá trị điền sẵn, giá trị trong tài liệu, lý do phải xem lại, tài khoản, danh mục chi, giao dịch của phiên bản khác |
| `POST /drive/files/{id}/expense` | body `{version, amount, date, seller, note, account_id, category_id, confirmed_amount?, acknowledge_previous?, acknowledge_similar?}` → `{record}`, hoặc `{record: null, similar: [{file_id, filename, state}]}` khi chưa ghi gì vì tệp khác có vẻ là cùng hóa đơn |
| `POST /drive/files/{id}/expense/resolve` | body `{version, attempt, action: "recorded" \| "resend"}` cho bản ghi chưa rõ |

### Quy tắc

- Máy chủ kiểm lại mọi giá trị. Số tiền là số nguyên đồng (gửi đi theo đơn vị phần trăm của ezBookkeeping), chỉ tài khoản VND. Ngày ghi lúc 12:00 giờ Việt Nam (UTC+7). Người bán và ghi chú vào ô ghi chú, tối đa 255 ký tự.
- `confirmed_amount` phải bằng `amount` khi bản ghi có `needs_review`, không có tổng tiền, hoặc loại tiền không phải VND. Ngoại tệ không được quy đổi và không điền sẵn. Số tiền không thấy trong chữ của tài liệu (mô hình đọc sai, ví dụ “77.000” thành 77) cũng không điền sẵn.
- Máy chủ không tự gửi một phiên bản tệp hai lần: bản ghi `drive/expenses/{id}-{version}.json` được viết trước khi gọi và hoàn tất sau đó, nên bấm hai lần, hai tab, hai tiến trình hay khởi động lại không gửi lại. Đây không phải bảo đảm “nhiều nhất một giao dịch trong sổ”: khi người dùng chọn “Gửi lại” mà lần trước thật ra đã ghi, sổ có thể có hai giao dịch.
- Gửi rồi mà không biết kết quả (quá giờ, đứt kết nối, tiến trình chết, lỗi 5xx): trạng thái “Chưa rõ đã ghi hay chưa”, không tự gửi lại. Người dùng mở sổ kiểm tra rồi chọn “Đã ghi” hoặc “Gửi lại”. Đã một lần không rõ kết quả thì mọi lần gửi sau không thành công (kể cả bị sổ từ chối) vẫn để trạng thái chưa rõ; chỉ một lần thành công hoặc nút “Đã ghi” mới kết thúc. Mỗi phiên bản gửi cùng một `clientSessionId`, nhưng ezBookkeeping chỉ nhớ nó trong bộ nhớ, mặc định 5 phút, nên “Gửi lại” sau đó có thể ghi trùng.
- Phiên bản mới của tệp đã ghi: phải xác nhận vẫn muốn ghi thêm. 
- Trước khi ghi, máy chủ cảnh báo khi một tệp khác người gọi được xem đã có giao dịch (hoặc chưa rõ) cùng số tiền, ngày và cùng người bán (hoặc một bên không ghi người bán), hoặc tệp đó đang có cùng nội dung với tệp này; ghi tiếp cần `acknowledge_similar`. Tệp người gọi không được xem không được nhắc tới, và giao dịch nhập tay trong sổ hay tệp đã xoá hẳn thì không phát hiện được.
- Xoá hẳn tệp hoặc phiên bản chỉ xoá bản ghi cục bộ, **không bao giờ xoá hay sửa giao dịch trong sổ**.

## Ngôn ngữ và bản dịch tiếng Việt

Bước phân tích ghi `language` (mã BCP-47, `null` khi quá ít chữ) vào bản ghi; `GET /drive?...&language=en` lọc theo nó trong các tệp người gọi được thấy. Bản phân tích làm trước đó chưa có ngôn ngữ cho tới khi phân tích lại.

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/files/{id}/translation` | viewer | `{available, language, translatable, job, translation: {file_id, outdated} \| null, source: {file_id, outdated} \| null}` |
| `POST /drive/files/{id}/translation` | editor | 202 job; phải sửa được tệp. Chưa cấu hình hoặc chưa xử lý: 409; tệp là bản dịch, tiếng Việt hay ngôn ngữ không hỗ trợ: 422 |

- Job `translate` dịch theo đoạn, giữ thứ tự, tiêu đề, danh sách, bảng; khối mã giữ nguyên. Tạo tệp `.vi.md` cạnh tệp gốc, đầu tệp ghi đây là bản dịch máy của tệp và phiên bản nào. Lỗi giữa chừng thì không tạo tệp; bấm “Thử lại”.
- Mỗi tệp gốc một tệp dịch: dịch lại cùng phiên bản không tạo thêm; phiên bản mới của tệp gốc làm bản dịch thành cũ, dịch lại ra phiên bản mới của tệp dịch.
- Bản dịch luôn nằm cùng thư mục với tệp gốc và dùng quyền của tệp gốc; chuyển hoặc chia sẻ riêng bản dịch bị từ chối (409). Đổi quyền hay chuyển tệp gốc đi hết chuỗi bản ghi → bản chép lời → bản dịch. Dịch lại thì thư mục và quyền được đặt đúng trước khi ghi nội dung mới.
- Bản dịch theo thùng rác của tệp gốc: khi mọi phiên bản của tệp gốc vào thùng rác thì bản dịch vào theo; khôi phục tệp gốc đưa về bản dịch đã đi theo cách đó (bản dịch bạn tự bỏ vào thùng rác thì ở lại). Không khôi phục riêng bản dịch khi tệp gốc còn trong thùng rác. Xoá hẳn tệp gốc xoá hẳn bản dịch cùng chỉ mục và bản ghi của nó. Bản dịch có thể được bỏ vào thùng rác một mình.
- Bản chép lời thì **không** theo thùng rác của bản ghi; bản dịch của bản chép lời theo bản chép lời.
- Tệp gốc vào thùng rác trong lúc job dịch đang chạy thì job thất bại và không tạo tệp.
- Tên tệp dịch: `ten.md` → `ten.vi.md`; loại khác giữ phần mở rộng, ví dụ `report.pdf.vi.md`. Tệp là bản dịch hay không dựa trên bản ghi `drive/translations/`, không dựa trên nhãn “bản dịch”.
- Khối mã thụt lề trong Markdown cũng được giữ nguyên.
- Bản dịch không tự được phân tích hay dịch tiếp. Tài liệu dài hơn 200.000 ký tự chưa dịch được.
- Mã, số, URL, e-mail và mã trong dòng được che bằng ký hiệu giữ chỗ trước khi dịch. Số viết bằng chữ, số dưới bốn chữ số đứng một mình và tên riêng vẫn do bộ dịch quyết định. Luôn đối chiếu bản gốc.
- Chỉ dịch được cặp ngôn ngữ đã cài trên máy Mac; máy chủ không bao giờ yêu cầu tự tải (`autoDownload`). Thiếu cặp thì job báo cách cài (System Settings → General → Language & Region → Translation Languages). Ngày 29/12/2026 chỉ có Anh → Việt được cài.

## Kho ảnh (swift-ml)

Ảnh giống và ảnh trùng, gợi ý chất lượng, bản quét gọn, tách nền và ảnh thu nhỏ. Chỉ có khi đặt `SWIFT_ML_BASE_URL`, không cần công tắc nào khác; để trống thì không có phần này và các đường dẫn tạo dữ liệu trả 409.

### Khi nào chạy

- Ảnh (PNG, JPEG, HEIC, TIFF, WebP, GIF, BMP, AVIF) được lập chỉ mục thì job nền `photo` lấy dấu ảnh (`featureprint`) và gợi ý chất lượng. Bật tính năng không tự xử lý ảnh đã có: ảnh cũ chỉ được xử lý khi bạn bấm “Tìm ảnh giống” trên ảnh đó (cần quyền sửa), hoặc khi chính bạn xử lý lại tệp.
- Vì vậy “Tìm ảnh giống” chỉ so với những ảnh đã có dấu ảnh.
- Job lỗi không đổi trạng thái tìm kiếm của tệp; bấm “Thử lại” để chạy lại. Máy Mac không trả lời thì job dừng ở lời gọi đầu tiên; gợi ý nào máy chủ không trả được (HTTP 404, 415, 422, 501) thì bỏ qua.
- Thứ tự trong cùng hàng đợi: job người dùng đang chờ, rồi job phân tích tự xếp, rồi job ảnh và video. Job đang chạy thì không bị ngắt.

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

## Âm thanh và video (swift-ml)

### Chép lời

- Có hai dịch vụ. `TRANSCRIBE_*` dùng cho tiếng Việt và mọi ngôn ngữ khác như trước. swift-ml chỉ được dùng cho ngôn ngữ người dùng chọn (hoặc đặt ở `SWIFT_ML_SPEECH_LOCALE`) trong số ngôn ngữ `/speech/locales` báo là `installed`, trừ tiếng Việt. Chỉ cấu hình một dịch vụ thì chỉ có ngôn ngữ của dịch vụ đó. Danh sách chọn ghi rõ dịch vụ sẽ dùng.
- Không bao giờ tự chuyển sang dịch vụ kia khi một dịch vụ lỗi, vì bản ghi sẽ đi tới nơi khác.
- `POST …/transcribe` không có `locale` thì dùng `TRANSCRIBE_*` khi dịch vụ này đã cấu hình; chỉ khi không có nó mới dùng ngôn ngữ đã đặt. `locale=` (rỗng) hoặc `vi-*` là `TRANSCRIBE_*`. Web luôn gửi ngôn ngữ đang chọn (ngôn ngữ đã đặt được chọn sẵn); không hỏi được danh sách (trừ máy chủ cũ trả 404/405) thì chỉ báo lỗi kèm nút “Thử lại”, không có nút chép lời.
- Bản chép lời của hai dịch vụ giống nhau về tên, quyền, thư mục và phiên bản. Với swift-ml, mỗi đoạn bắt đầu bằng mốc thời gian `[mm:ss]`. Với `TRANSCRIBE_*`, request và kết quả giữ nguyên như trước: chỉ lấy `text`, không có mốc thời gian.
- Chép lại bằng ngôn ngữ khác tạo phiên bản mới của cùng bản chép lời.
- Gửi tới swift-ml: đọc thẳng từ đĩa, tối đa 100 MB (lớn hơn bị từ chối trước khi gửi). Memory Lab không gửi `autoDownload`: ngôn ngữ chưa cài trên máy Mac thì job báo lỗi.
- Đo trên máy thật ngày 29/12/2026: `/speech/locales` báo nhiều ngôn ngữ là `installed` nhưng chỉ `en-US` chép lời được (các `en-*` khác trả 422 `language_not_installed`). Danh sách vẫn giữ nguyên như máy báo; chọn ngôn ngữ chưa dùng được thì job báo cách cài. `en-US` đã được thử qua app: bản chép lời có mốc thời gian và tìm được.

### Video

- Video MP4 hoặc MOV (xét theo nội dung) tải lên mới được job nền `video` đọc, khi đã đặt `SWIFT_ML_BASE_URL`, `SWIFT_ML_VIDEO` không tắt và thư mục không tắt tìm kiếm. Video cũ: bấm “Đọc khung hình để tìm kiếm”. Mỗi phiên bản tối đa một job đang chạy; job ảnh và video xếp sau lập chỉ mục và phân tích.
- `/media/video/analyze` chỉ trả thời điểm khung hình đại diện và các đoạn nổi bật. Khung hình được lấy bằng OpenCV có sẵn trong image production (đi kèm Docling); cài đặt không có OpenCV thì vẫn có đoạn nổi bật, kèm thông báo, và video không tìm được theo nội dung. Việc giải mã chạy trong tiến trình riêng không nhận khóa hay chuỗi kết nối của máy chủ, tối đa 60 giây và khung hình không quá 8192×4320 điểm ảnh, nên video hỏng chỉ mất khung hình.
- Khung hình đi qua cùng đường đọc như ảnh (chữ, bảng, mã QR/mã vạch đã che, nhãn) và thành mục tìm kiếm của chính video, đầu đề “Khung hình lúc mm:ss”. Mở một kết quả tìm kiếm thì video nhảy tới thời điểm đó. Bản chép lời vẫn là tệp riêng.
- Lỗi không đổi trạng thái của tệp. Kết quả đọc lưu ở `DATA_DIR/drive/videos`, nên “Xử lý lại” không gọi lại swift-ml; xóa hẳn thì xóa cả bản ghi. Video bị đưa vào thùng rác trong lúc job chạy thì khôi phục xong vẫn chưa tìm được: bấm “Thử đọc lại video” để lập chỉ mục từ kết quả đã lưu.
- `GET …/video` → `{available, applicable, video: {duration_ms, key_frame_ms, highlights: [{start_ms, duration_ms}], note} | null, indexed, job}`.

### Nghe tài liệu

- Nút “Nghe” chỉ có ở tài liệu đã lập chỉ mục, khi có giọng cho ngôn ngữ nhận ra. Văn bản lấy từ lần xử lý mới nhất của phiên bản (bỏ dấu Markdown, mã QR/mã vạch và nhãn ảnh; dòng bị ngắt được nối lại, tiêu đề và mục danh sách đọc thành câu riêng, số luôn được đọc, URL chỉ đọc tên trang), nên nội dung đã che vẫn che.
- Cắt ở cuối câu thành các đoạn tối đa 1.500 ký tự; đoạn nào tới lượt mới tạo (đoạn kế được tạo khi đoạn trước bắt đầu phát), phát nối tiếp bằng Web Audio. Đóng xem trước hoặc đổi tệp thì dừng.
- Giọng đọc lưu ở `DATA_DIR/drive/speech` theo hash nội dung, ngôn ngữ, giọng và đoạn văn, giới hạn `SPEECH_CACHE_MAX_BYTES`, gửi kèm `Cache-Control: private, no-store`, theo quyền của tệp và bị xóa khi xóa hẳn.

### Riêng tư

Bản ghi, video và đoạn văn cần đọc được gửi tới máy chạy swift-ml; tạo giọng đọc chỉ cần quyền xem. Nhật ký không ghi lời nói hay nội dung.

Mở xem trước một tài liệu đã lập chỉ mục là 2.000 ký tự đầu của nó được gửi tới máy đó để nhận ra ngôn ngữ, dù chưa bấm “Nghe”. Với bản chép lời và bản dịch do app tạo (nhận theo bản ghi của app, không theo tên tệp), dòng tiêu đề tiếng Việt và mốc thời gian không được dùng để nhận ngôn ngữ, cả khi nghe lẫn khi phân tích; bản chép lời làm bằng swift-ml dùng luôn ngôn ngữ đã chọn lúc chép, không gửi gì đi nhận dạng. Ngôn ngữ và giọng được nhớ theo hash nội dung (`DATA_DIR/drive/speech-voices`, xóa khi xóa hẳn tệp), chỉ hỏi lại khi văn bản đọc được đổi hoặc sau 7 ngày; hỏi không được thì dùng tiếp bản đã nhớ, nên đoạn đã tạo vẫn phát được khi máy Mac tắt. Quyền xem vẫn được kiểm tra trước.

## Nhóm khuôn mặt (swift-ml)

Gom các ảnh trong một không gian có vẻ cùng một người (UC15). Khuôn mặt là dữ liệu sinh trắc học nên **mặc định tắt**; khi tắt, không endpoint khuôn mặt nào của swift-ml được gọi.

### Bật, chạy, tắt

- Chỉ quản trị viên bật được, cho từng không gian, ở Cài đặt → Không gian → "Khuôn mặt…", sau khi xác nhận: cái gì được lưu, xử lý ở đâu (máy Mac của bạn), và người trong ảnh có thể cần đồng ý.
- Bật xong chưa có gì chạy. "Nhóm ảnh" tạo một job nền `faces`, huỷ được. Ảnh thêm sau chỉ vào nhóm khi nhóm lại.
- Lỗi hoặc huỷ giữ nguyên nhóm cũ và không đổi trạng thái tệp nào. Huỷ khi yêu cầu đã gửi đi thì kết quả bị bỏ.
- Tắt, hoặc xoá không gian (`DELETE /memory/banks/{id}`), xoá ngay toàn bộ dữ liệu khuôn mặt của không gian; job đang chạy không ghi lại được.

### Lưu gì

Một tệp cho mỗi không gian, `DATA_DIR/drive/faces/{bank}/record.json`: với mỗi khuôn mặt trong nhóm là tệp, phiên bản, khung bao và mã nhóm; khung đã bấm "Không phải người này"; và danh sách tệp bị bỏ ra ở lần chạy gần nhất. Không có vector, ảnh cắt, tên, tuổi, giới tính hay cảm xúc; không vào Qdrant, tìm kiếm, MCP, bản phân tích hay nhật ký. Vector trong câu trả lời bị bỏ ngay. Nhóm dưới hai ảnh không được lưu.

Chỉ tệp ảnh trong không gian được so: video (kể cả khung hình chính đã đọc), âm thanh, giọng đọc, bản chép lời và bản dịch không bao giờ được gửi tới endpoint khuôn mặt.

Gửi cho swift-ml: ảnh đã xoay đúng chiều, thu nhỏ còn cạnh dài 2048 điểm, không còn EXIF hay ghi chú trong tệp, đánh số thay cho mã tệp. Ảnh gốc chưa giải mã được (HEIC, cho tới khi máy chủ biết chuyển đổi) **không được gửi** và được liệt kê kèm lý do. Ngay khi đã giữ được lượt gọi, job kiểm tra lại: tính năng còn bật, lần chạy còn hiệu lực, tệp còn được phép.

### Giới hạn mỗi lần nhóm

- Không có vector khuôn mặt thì không nối được nhóm giữa hai lần gửi, nên một lần nhóm là đúng một yêu cầu `/v1/media/faces/cluster`: **tối đa 50 ảnh, mới nhất trước**, tổng không quá 100 MB. Hợp đồng API không nêu giới hạn; 50 là số đo được (51 ảnh bị từ chối).
- Ảnh bị bỏ ra được liệt kê kèm lý do cho quản trị viên. Không gian nhiều hơn 50 ảnh thì ảnh cũ không được nhóm.
- Ảnh hỏng, hoặc lớn hơn `MAX_INDEX_BYTES`, bị bỏ ra. Mỗi ảnh giữ tối đa 32 khuôn mặt, lớn nhất trước.
- Một lần nhóm có thể giữ một worker tới 10 phút (`SWIFT_ML_MEDIA_TIMEOUT_S`). Yêu cầu nhóm dùng chung lượt với các cuộc gọi âm thanh và video: trong mỗi tiến trình, tổng cộng nhiều nhất `SWIFT_ML_MAX_PARALLEL` - 1 (ít nhất 1) cuộc gọi dài cùng lúc. Thời hạn coi job đã chết (một giờ, hoặc hai lần `SWIFT_ML_MEDIA_TIMEOUT_S` nếu lâu hơn) tính từ lúc job bắt đầu chạy, không tính thời gian chờ trong hàng đợi.
- Khuôn mặt máy không xếp vào ai (không có `entityId`) thì không thuộc nhóm nào.
- Câu trả lời có khuôn mặt nhưng không khuôn nào đọc được thì job báo lỗi và giữ nhóm cũ.

### Ai thấy gì

- Không xét và không hiện: tệp trong thùng rác, tệp đã đóng với mọi người ở chính tệp hay thư mục (kể cả với chủ tệp và quản trị viên), và tệp ở nơi đã tắt lập chỉ mục.
- Mỗi người chỉ thấy tệp mình được xem; nhóm còn dưới hai tệp thì không hiện, và không có số đếm tệp bị ẩn. Nhóm không có tên ("Nhóm 1") và có thể sai.
- Người sửa được tệp bấm "Không phải người này" để đưa ảnh ra khỏi nhóm; khuôn mặt đó không được xếp vào nhóm nào ở các lần sau (đến khi tắt tính năng). Lựa chọn này gắn với phiên bản tệp: **tải phiên bản mới lên thì mất**, và khuôn mặt có thể được xếp nhóm lại.
- Xoá hẳn tệp xoá dữ liệu khuôn mặt của nó trước mọi thứ khác; tệp sang không gian khác mất dữ liệu khuôn mặt ở không gian cũ.

### API

| Lời gọi | Vai trò | Kết quả |
|---|---|---|
| `GET /drive/spaces/{bank_id}/faces` | viewer | `{enabled, available, can_manage, groups?: [{id, name, files: [{id, version, filename, boxes, can_remove}]}]}`; quản trị viên thêm `job`, `last_run` |
| `PUT /drive/spaces/{bank_id}/faces` | admin | body `{enabled, confirmed}`; bật mà `confirmed` không phải `true`: 422; chưa cấu hình swift-ml: 409 |
| `POST`, `DELETE /drive/spaces/{bank_id}/faces/run` | admin | bắt đầu (202 job; đang tắt: 409) hoặc huỷ |
| `POST /drive/spaces/{bank_id}/faces/remove` | editor, sửa được tệp | "Không phải người này": body `{group_id, file_id}`, để nhật ký và bảng audit (chỉ ghi đường dẫn) không gắn tệp với nhóm mặt |
