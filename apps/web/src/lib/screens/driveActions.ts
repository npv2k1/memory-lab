/** Menus and dialogs of the Drive screen that change files and folders. */
import { apiFetch, openSource } from '../core/api';
import { esc } from '../core/dom';
import { formatNumber, splitTags } from '../core/format';
import { links, navigate } from '../core/router';
import { driveApi, type DriveFile, type Folder } from '../core/types';
import { confirmDialog, dialogButton, openDialog, promptDialog } from '../ui/dialog';
import { openMenu, type MenuItem } from '../ui/menu';
import { icon } from '../ui/icons';
import { openShareDialog } from '../ui/shareDialog';
import { toast } from '../ui/toast';

export type ActionContext = {
  spaceName: string;
  /** Reload what is shown and the counts. */
  changed: () => void;
  pickVersion: (file: DriveFile) => void;
  info: (fileId: string) => void;
  /** A file or folder is about to leave the list: the screen keeps the focus next to it. */
  leaving: (id: string) => void;
};

const folderIcon = icon('folder', { size: 16 });
const fail = (what: string, err: unknown) => toast(`${what}: ${(err as Error).message}`, 'err');

/** Run a change, then reload. The reason of a failure is shown. */
async function change(failure: string, run: () => Promise<unknown>, ctx: ActionContext, done = ''): Promise<boolean> {
  try {
    await run();
  } catch (err) {
    fail(failure, err);
    return false;
  }
  if (done) toast(done, 'ok');
  ctx.changed();
  return true;
}

export async function copyLink(href: string): Promise<void> {
  const url = location.origin + location.pathname + href;
  try {
    await navigator.clipboard.writeText(url);
    toast('Đã sao chép liên kết', 'ok');
  } catch {
    toast(url, 'info', { title: 'Không sao chép được, liên kết là', duration: 15000 });
  }
}

export function processUrl(file: { id: string; version: string }): string {
  return `/documents/${encodeURIComponent(file.id)}/versions/${encodeURIComponent(file.version)}/process?background=true`;
}

export async function share(type: 'files' | 'folders' | 'spaces', id: string, ctx: ActionContext): Promise<void> {
  if (await openShareDialog(type, id)) ctx.changed();
}

/** Menu at the button, or at the pointer for a right click. */
function showMenu(anchor: HTMLElement, items: MenuItem[], at?: { x: number; y: number }): void {
  openMenu(anchor, items);
  const panel = document.querySelector<HTMLElement>('.ds-menu__panel[popover]');
  if (!at || !panel) return;
  panel.style.left = `${Math.max(8, Math.min(at.x, window.innerWidth - 8 - panel.offsetWidth))}px`;
  panel.style.top = `${Math.max(8, Math.min(at.y, window.innerHeight - 8 - panel.offsetHeight))}px`;
}

// ---------- Files ----------
async function renameFile(file: DriveFile, ctx: ActionContext) {
  const filename = await promptDialog({ title: 'Đổi tên tệp', label: 'Tên tệp', value: file.filename });
  if (!filename || filename === file.filename) return;
  await change('Không đổi được tên', () => driveApi.updateFile(file.id, { filename }), ctx);
}

async function editTags(file: DriveFile, ctx: ActionContext) {
  const form = document.createElement('form');
  form.id = 'drive-tags-form';
  form.className = 'ds-field';
  form.innerHTML = `<label class="ds-field__label" for="drive-tags-input">Nhãn, cách nhau bằng dấu phẩy</label>
    <input id="drive-tags-input" class="ds-input" autocomplete="off" autofocus />`;
  const input = form.querySelector('input')!;
  input.value = file.tags.join(', ');
  const dialog = openDialog({
    title: 'Nhãn',
    subtitle: file.filename,
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), dialogButton('Lưu', { variant: 'primary', type: 'submit', form: form.id })],
  });
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    dialog.close('ok');
  });
  if ((await dialog.closed) !== 'ok') return;
  await change('Không lưu được nhãn', () => driveApi.updateFile(file.id, { tags: splitTags(input.value) }), ctx);
}

async function trashFile(file: DriveFile, ctx: ActionContext) {
  const path = `/documents/${encodeURIComponent(file.id)}`;
  ctx.leaving(file.id);
  try {
    await apiFetch(path, { method: 'DELETE' });
  } catch (err) {
    return fail('Không chuyển được vào thùng rác', err);
  }
  ctx.changed();
  const along = file.has_translation ? ' cùng bản dịch' : '';
  toast(`Đã chuyển “${file.filename}”${along} vào thùng rác`, 'ok', {
    action: { label: 'Hoàn tác', onClick: () => change('Không khôi phục được', () => apiFetch(`${path}/restore`, { method: 'POST' }), ctx) },
  });
}

async function moveFile(file: DriveFile, ctx: ActionContext) {
  const target = await pickFolder({ name: file.filename, bankId: file.bank_id, spaceName: ctx.spaceName, current: file.folder_id });
  if (target === undefined) return;
  ctx.leaving(file.id);
  await change('Không di chuyển được', () => driveApi.updateFile(file.id, { folder_id: target }), ctx, `Đã di chuyển “${file.filename}”`);
}

async function download(file: DriveFile, asDownload: boolean) {
  try {
    await openSource(file.id, file.version, { download: asDownload, filename: file.filename });
  } catch (err) {
    fail('Không mở được tệp', err);
  }
}

async function process(file: DriveFile, ctx: ActionContext) {
  await change('Không lập chỉ mục được', () => apiFetch(processUrl(file), { method: 'POST' }), ctx);
}

export function fileMenu(anchor: HTMLElement, file: DriveFile, ctx: ActionContext, at?: { x: number; y: number }): void {
  const canEdit = file.my_access === 'edit';
  const { state } = file.search;
  const items: MenuItem[] = [
    { label: 'Mở', onSelect: () => download(file, false) },
    { label: 'Xem trước', onSelect: () => navigate(links.preview(file.id)) },
    { label: 'Xem thông tin', onSelect: () => ctx.info(file.id) },
    {
      label: 'Hỏi về tệp này',
      disabled: state !== 'searchable',
      onSelect: () => navigate(links.ask({ tep: file.id, phamVi: 'tep', bank: file.bank_id })),
    },
    'divider',
  ];
  if (canEdit) {
    items.push(
      { label: 'Đổi tên', onSelect: () => renameFile(file, ctx) },
      { label: 'Di chuyển', onSelect: () => moveFile(file, ctx) },
      { label: 'Nhãn', onSelect: () => editTags(file, ctx) },
      { label: 'Tải phiên bản mới', onSelect: () => ctx.pickVersion(file) },
    );
    if (file.auto_index && (state === 'failed' || state === 'not_indexed')) {
      items.push({ label: state === 'failed' ? 'Xử lý lại' : 'Lập chỉ mục', onSelect: () => process(file, ctx) });
    }
  }
  items.push(
    { label: 'Sao chép liên kết', onSelect: () => copyLink(links.preview(file.id)) },
    { label: 'Tải xuống', onSelect: () => download(file, true) },
    { label: 'Chia sẻ', onSelect: () => share('files', file.id, ctx) },
  );
  if (canEdit) items.push('divider', { label: 'Chuyển vào thùng rác', destructive: true, onSelect: () => trashFile(file, ctx) });
  showMenu(anchor, items, at);
}

// ---------- Folders ----------
export async function newFolder(bankId: string, parentId: string | null, ctx: ActionContext): Promise<void> {
  const name = await promptDialog({ title: 'Thư mục mới', label: 'Tên thư mục', confirmLabel: 'Tạo' });
  if (!name) return;
  await change('Không tạo được thư mục', () => driveApi.createFolder({ name, parent_id: parentId, bank_id: bankId }), ctx);
}

async function renameFolder(folder: Folder, ctx: ActionContext) {
  const name = await promptDialog({ title: 'Đổi tên thư mục', label: 'Tên thư mục', value: folder.name });
  if (!name || name === folder.name) return;
  await change('Không đổi được tên', () => driveApi.updateFolder(folder.id, { name }), ctx);
}

async function moveFolder(folder: Folder, ctx: ActionContext) {
  const target = await pickFolder({
    name: folder.name,
    bankId: folder.bank_id,
    spaceName: ctx.spaceName,
    current: folder.parent_id,
    moving: folder.id,
  });
  if (target === undefined) return;
  ctx.leaving(folder.id);
  await change('Không di chuyển được', () => driveApi.updateFolder(folder.id, { parent_id: target }), ctx, `Đã di chuyển “${folder.name}”`);
}

async function deleteFolder(folder: Folder, ctx: ActionContext) {
  const files = folder.file_count
    ? `${formatNumber(folder.file_count)} tệp bên trong (kể cả thư mục con) sẽ vào thùng rác và khôi phục được từ đó.`
    : 'Thư mục không có tệp nào.';
  const confirmed = await confirmDialog({
    title: `Xoá thư mục “${folder.name}”?`,
    message: `${files} Thư mục và các thư mục con bị xoá hẳn.`,
    confirmLabel: 'Xoá thư mục',
    destructive: true,
  });
  if (!confirmed) return;
  let trashed = 0;
  ctx.leaving(folder.id);
  try {
    trashed = (await driveApi.deleteFolder(folder.id)).trashed_files;
  } catch (err) {
    return fail('Không xoá được thư mục', err);
  }
  toast(`Đã xoá thư mục. ${formatNumber(trashed)} tệp vào thùng rác.`, 'ok');
  // The folder on screen is gone: go to its parent.
  if (location.hash === links.folder(folder.id)) navigate(folder.parent_id ? links.folder(folder.parent_id) : links.drive(), { replace: true });
  ctx.changed();
}

export function folderMenu(anchor: HTMLElement, folder: Folder, ctx: ActionContext, at?: { x: number; y: number }): void {
  const canEdit = folder.my_access === 'edit';
  const items: MenuItem[] = [{ label: 'Mở', onSelect: () => navigate(links.folder(folder.id)) }];
  if (canEdit) {
    items.push(
      { label: 'Đổi tên', onSelect: () => renameFolder(folder, ctx) },
      { label: 'Di chuyển', onSelect: () => moveFolder(folder, ctx) },
    );
  }
  items.push(
    { label: 'Sao chép liên kết', onSelect: () => copyLink(links.folder(folder.id)) },
    { label: 'Chia sẻ', onSelect: () => share('folders', folder.id, ctx) },
  );
  if (canEdit) {
    const on = !folder.index_enabled;
    items.push(
      {
        label: on ? 'Dùng làm nguồn: bật' : 'Dùng làm nguồn: tắt',
        onSelect: () => change('Không đổi được', () => driveApi.updateFolder(folder.id, { index_enabled: on }), ctx, on ? 'Đã bật dùng làm nguồn' : 'Đã tắt dùng làm nguồn'),
      },
      'divider',
      { label: 'Xoá thư mục', destructive: true, onSelect: () => deleteFolder(folder, ctx) },
    );
  }
  showMenu(anchor, items, at);
}

// ---------- Move dialog ----------
/** Folders in tree order with their depth. A folder whose parent is not visible is listed at the top level. */
function tree(folders: Folder[]): { folder: Folder; depth: number }[] {
  const ids = new Set(folders.map((f) => f.id));
  const under = (parent: string | null, depth: number): { folder: Folder; depth: number }[] =>
    folders
      .filter((f) => (f.parent_id && ids.has(f.parent_id) ? f.parent_id : null) === parent)
      .flatMap((folder) => [{ folder, depth }, ...under(folder.id, depth + 1)]);
  return under(null, 0);
}

/** Resolves with the chosen folder id, null for the space root, undefined when dismissed or unchanged. */
async function pickFolder({
  name,
  bankId,
  spaceName,
  current,
  moving = '',
}: {
  name: string;
  bankId: string;
  spaceName: string;
  current: string | null;
  moving?: string;
}): Promise<string | null | undefined> {
  let folders: Folder[];
  try {
    folders = await driveApi.folders(bankId);
  } catch (err) {
    fail('Không tải được cây thư mục', err);
    return undefined;
  }
  const option = (value: string, label: string, depth: number, disabled: boolean) =>
    `<label class="ml-drive__pick" style="--depth:${depth}">
      <input type="radio" name="folder" value="${esc(value)}"${(current ?? '') === value ? ' checked' : ''}${disabled ? ' disabled' : ''} />
      ${folderIcon}
      <span class="ds-truncate" title="${esc(label)}">${esc(label)}</span>
    </label>`;
  const rows = [option('', `${spaceName} (gốc)`, 0, false)];
  for (const { folder, depth } of tree(folders)) {
    // Not into itself or below itself, and not where the caller cannot write.
    const inside = Boolean(moving) && (folder.id === moving || folder.path.some((step) => step.id === moving));
    rows.push(option(folder.id, folder.name, depth + 1, inside || folder.my_access !== 'edit'));
  }
  const form = document.createElement('form');
  form.id = 'drive-move-form';
  form.innerHTML = `<fieldset class="ml-drive__tree"><legend class="ds-sr-only">Chọn thư mục đích</legend>${rows.join('')}</fieldset>`;
  const dialog = openDialog({
    id: 'drive-move',
    title: `Di chuyển “${name}”`,
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), dialogButton('Di chuyển', { variant: 'primary', type: 'submit', form: form.id })],
  });
  let result: string | null | undefined;
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    const chosen = form.querySelector<HTMLInputElement>('input:checked')?.value;
    if (chosen !== undefined && chosen !== (current ?? '')) result = chosen || null;
    dialog.close();
  });
  form.querySelector<HTMLInputElement>('input:checked, input:not(:disabled)')?.focus();
  await dialog.closed;
  return result;
}

// ---------- Trash ----------
export async function emptyTrash(ctx: ActionContext): Promise<void> {
  const confirmed = await confirmDialog({
    title: 'Dọn thùng rác?',
    message: 'Xoá hẳn mọi tệp trong thùng rác mà bạn được sửa. Không khôi phục lại được.',
    confirmLabel: 'Xoá hẳn',
    destructive: true,
  });
  if (!confirmed) return;
  try {
    const { purged } = await driveApi.emptyTrash();
    if (purged) toast(`Đã xoá hẳn ${formatNumber(purged)} tệp`, 'ok');
    else toast('Không có tệp nào được xoá hẳn.', 'err');
  } catch (err) {
    return fail('Không dọn được thùng rác', err);
  }
  ctx.changed();
}
