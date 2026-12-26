# Memory Lab web (Astro + TypeScript thuần)

`bun run dev` · `bun run build` · `bunx tsc --noEmit -p .` · `API_PROXY_TARGET` đổi máy chủ API của dev server.

## Cấu trúc (`src/`)
- `pages/index.astro`: head, script đặt theme, import CSS theo thứ tự `app.css` → `ds/{bundle,tokens,memlab}.css` → `screens/*.css`, khung trang.
- `components/Sidebar.astro`; mỗi màn: `components/screens/X.astro` + `lib/screens/x.ts` + `styles/screens/x.css`. Mỗi người chỉ sửa 3 tệp của màn mình.
- `lib/app.ts` (khởi động, đổi màn), `lib/shell.ts` (sidebar, ⌘K, kết nối), `lib/runs.ts`, `lib/reprocess.ts`, `lib/core/`, `lib/ui/`.
- `lib/preview/`: trình xem theo loại tệp của màn `#/tep/xem`.
- `styles/app.css`: phần còn lại của stylesheet cũ (mặc định cho phần tử, class cũ còn trong markup). Không thêm luật mới; màu chỉ lấy từ token, màu chính nằm ở đầu `ds/tokens.css`.

## Màn hình
- Module export `init()` (một lần, gắn sự kiện), `show(route)` (mỗi lần địa chỉ đổi, kể cả cùng màn), `hide()`.
- `show` bất đồng bộ phải bỏ kết quả cũ (đếm `seq` như `screens/ask.ts`). `<section>` gốc có `hidden`.
- Thêm màn: tạo 3 tệp; import trong `index.astro`; thêm vào `ScreenName`, `parseRoute`, `links` (core/router), `SCREENS` (app.ts), mục trong `Sidebar.astro`.
- Route: `#/hoi?q=&pham-vi=tep|ky-uc&tep=&bank=`, `#/tep`, `#/tep/thu-muc/{id}`, `#/tep/xem/{docId}?v=&doan=`, `#/chi-muc`, `#/chi-muc/{docId}?v=&doan=`,
  `#/tri-thuc/{chu-de|do-thi|bang}?thuc-the=`, `#/ky-uc`, `#/thung-rac`, `#/cai-dat`, `#/dev/{pipeline|atlas|eval|logs}`. `doan` = chunk_index, đếm từ 0.
- Link là `<a href={links.…()}>`; trong mã dùng `navigate(href, {replace})`. `#/tep/xem` không có sidebar.
- Giữ nguyên id phần tử đang có (test dùng). Không dùng `confirm/alert/prompt` của trình duyệt. Lỗi phải hiện ra cho người dùng.

## core/
- router: `links.{ask({q,phamVi,tep,bank}), drive(), folder(id), preview(docId,{v,doan}), index(), doc(docId,{v,doan}), explore(view,entity), memory(), trash(), settings(), dev(tool)}`, `navigate`, `currentRoute()`; `Route = {name, folderId?, docId?, view?, query}`.
- api: `apiFetch<T>(path, init)`, `jsonBody(method, body)`, ném `ApiError{status, detail}` (status 0 = mất mạng); `uploadFile(path, file, {onProgress(loaded,total), signal})`;
  `sourceHref(docId, version, download)`, `blobUrl(docId, version)` (có khoá thì trả blob:, nhớ `URL.revokeObjectURL`), `openSource(docId, version, {download, page, filename})`,
  `watchRun(runId, {update, done, error}) → stop()`, `get/setConnection`, `apiBase`, `authHeaders`, `hasAuth`. `<a data-source-link>` tự gửi khoá.
- types: kiểu theo `docs/drive.md` (`File` tên là `DriveFile`); `driveApi.{summary, settings, spaces, updateSpace, listing, folders, createFolder, updateFolder, deleteFolder, upload, file, updateFile,
  uploadVersion, preview, diff, activity, citations, extract, transcribe, members, sharing, setSharing, emptyTrash, trashed}`; `upload(file, {folder_id, bank_id, tags, onProgress, signal})`.
- format: `formatBytes`, `formatNumber`, `formatRelativeTime(isoHoặcGiây)`, `formatDate/Time/DateTime`, `fileTypeMeta(ext) → {label, tone}`, `extensionOf`, `splitTags`.
- store: `getSpace/setSpace(bankId|null)`, `getSummary()` (số liệu TOÀN kho, không theo không gian đang chọn; có thể null hoặc thiếu trường), `refreshSummary()` (gọi sau khi thêm/xoá dữ liệu), `getSummaryError()`, `subscribe(fn) → bỏ đăng ký`, `isDevMode/setDevMode`.
- Đổi địa chỉ máy chủ, tenant hoặc khoá: `onIdentityChange(fn) → bỏ đăng ký` (api). Màn nào giữ cache phải xoá trong đó; `store` tự xoá số liệu.
  Mất/có lại mạng: `onConnectionChange(fn(ok))`, `probeHealth()`; chấm trạng thái ở sidebar tự cập nhật.
- scroll: `restoreScroll()`: gọi một lần sau khi nội dung của route đã vẽ xong. Chỉ trả lại vị trí cũ khi Back/Forward/tải lại; đi mới thì đã ở đầu trang.
  `history.state` là của chung: ghi phải giữ phần đang có, `history.replaceState({ ...history.state, chon }, '')`.
- Màu chữ: chữ màu chính dùng `var(--keyColor-text)`, chữ trạng thái `--system{Red,Green,Orange,Purple}-text` (đạt WCAG AA); `--keyColor`/`--system*` chỉ để tô nền, icon, chấm.
- theme: `getTheme()`, `setTheme('auto'|'light'|'dark')` (localStorage `mlab_theme`). dom: `$`, `$input`, `$select`, `esc` (bắt buộc với dữ liệu), `delegate(root, type, selector, fn)`, `setSelectValue`.

## ui/
- `openDialog({title, subtitle?, body?: string|Node, footer?: HTMLElement[], id?}) → {el, body, close(result), closed: Promise<string>}`; `dialogButton(label, {variant, type, form, id, onClick})`.
- `confirmDialog({title, message, confirmLabel, cancelLabel?, destructive?}) → Promise<boolean>`; `promptDialog({title, label, value?, placeholder?, confirmLabel?}) → Promise<string|null>`.
- `openMenu(anchor, [{label, onSelect?, href?, destructive?, disabled?} | 'divider']) → close()`; gọi lại cùng anchor thì đóng. Menu đi theo nút khi cuộn/đổi cỡ, đóng khi nút ra khỏi khung nhìn.
- `toast(message, 'info'|'ok'|'err', {title?, action?: {label, onClick}, duration?})`.
- `createSegmented({label, options: {value, label, icon?}[], value, onChange}) → {el, value, set(v)}`; `createSwitch({label, checked, onChange}) → {el, checked, set(on)}`.
- `fileTile(extension, 'sm'|'md')`, `icon(name, {size, className})`, `emptyState({title, description?, iconName?, action?: {label, href}})`, `errorState(title, error, {retry})` (tự gắn `[data-retry]`; 401 hiện "Cần đăng nhập" + link Cài đặt, 403 hiện chữ tiếng Việt, không in `detail`), `skeleton(rows)`: đều trả chuỗi HTML.
- `openShareDialog('files'|'folders'|'spaces', id) → Promise<boolean>`; `openWebSheet({source?, bank?, banks, onSaved})`.
- `mountPipelineBar(container, 'tep'|'chiMuc'|'triThuc'|'hoi')`: gọi một lần trong `init`. `citationLinks(chunk, page)`.
- Xử lý tài liệu: `startProcessing(docId, version, filename, config?)`, `trackRun(runId, docId, version)`, `onRunChange(fn)`; `askReprocessOptions(filename)`.
