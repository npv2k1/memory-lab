/** Upload queue of the Drive screen: at most 3 at a time, a progress panel with cancel and retry, dropped folders. */
import { ApiError, apiFetch } from '../core/api';
import { esc } from '../core/dom';
import { formatBytes } from '../core/format';
import { links, navigate } from '../core/router';
import { driveApi, type DriveFile } from '../core/types';
import { icon } from '../ui/icons';
import { toast } from '../ui/toast';
import { processUrl } from './driveActions';
import { KINDS } from './driveView';

const PARALLEL = 3;
const JUNK = ['.DS_Store', 'Thumbs.db', 'desktop.ini'];

export type UploadTarget = { bankId: string; folderId: string | null; name: string };
/** `dirs`: the dropped folders a file sits in, outermost first. */
export type Dropped = { files: { file: File; dirs: string[] }[]; folders: string[][] };

export const picked = (files: Iterable<File>): Dropped => ({ files: [...files].map((file) => ({ file, dirs: [] })), folders: [] });

// ---------- Dropped folders ----------
const entriesOf = (reader: FileSystemDirectoryReader) =>
  new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject));
const fileOf = (entry: FileSystemFileEntry) => new Promise<File>((resolve, reject) => entry.file(resolve, reject));

async function walk(entry: FileSystemEntry, dirs: string[], found: Dropped): Promise<void> {
  if (entry.isFile) {
    if (!JUNK.includes(entry.name)) found.files.push({ file: await fileOf(entry as FileSystemFileEntry), dirs });
    return;
  }
  const path = [...dirs, entry.name];
  found.folders.push(path);
  const reader = (entry as FileSystemDirectoryEntry).createReader();
  // readEntries answers in pages; an empty page is the end.
  for (let page = await entriesOf(reader); page.length; page = await entriesOf(reader)) {
    for (const child of page) await walk(child, path, found);
  }
}

/** Call it directly from the drop event: the transfer is emptied when the handler returns. */
export async function readDrop(data: DataTransfer): Promise<Dropped> {
  const entries = [...data.items].filter((item) => item.kind === 'file').map((item) => item.webkitGetAsEntry?.() ?? null);
  if (entries.some((entry) => !entry)) return picked(data.files);
  const found: Dropped = { files: [], folders: [] };
  for (const entry of entries) await walk(entry!, [], found);
  return found;
}

// ---------- Queue ----------
type Status = 'waiting' | 'uploading' | 'done' | 'exists' | 'error' | 'cancelled';

type Item = {
  name: string;
  size: number;
  loaded: number;
  status: Status;
  note: string;
  refused: boolean; // turned down before sending: trying again cannot help
  target: string; // name shown in the panel header
  controller: AbortController;
  send: (item: Item) => Promise<void>;
  row: HTMLLIElement;
};

/** The one refusal users meet in normal use gets Vietnamese words; others are shown as the server says. */
function reasonOf(err: unknown): string {
  const { message } = err as Error;
  if (message.includes('max_storage_bytes')) return 'Đã hết hạn mức dung lượng. Tệp trong thùng rác vẫn được tính cho đến khi xoá hẳn.';
  return message;
}

/** `maxBytes`: the server limit, 0 while unknown. `changed`: something arrived on the server. */
export function createUploader({ maxBytes, changed }: { maxBytes: () => number; changed: () => void }) {
  const items: Item[] = [];
  let running = 0;
  let panel: HTMLElement | null = null;
  let generation = 0; // counts reset(): work started before it stops

  const unfinished = () => items.filter((item) => item.status === 'waiting' || item.status === 'uploading');

  window.addEventListener('beforeunload', (ev) => {
    if (unfinished().length) ev.preventDefault();
  });

  function mount(): HTMLElement {
    if (panel) return panel;
    panel = document.createElement('div');
    panel.id = 'drive-uploads';
    panel.className = 'ml-group ml-uploads';
    panel.setAttribute('role', 'region');
    panel.setAttribute('aria-label', 'Tiến độ tải lên');
    panel.innerHTML = `<div class="ml-row ml-uploads__head">
        <span class="ds-text-body-em ds-truncate" role="status"></span>
        <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-hide>Ẩn</button>
      </div>
      <ul class="ml-uploads__list"></ul>`;
    panel.addEventListener('click', onClick);
    document.body.append(panel);
    return panel;
  }

  function onClick(ev: Event) {
    const button = (ev.target as Element).closest('button');
    if (!button) return;
    if (button.hasAttribute('data-hide')) return hide();
    const item = items.find((one) => one.row.contains(button));
    if (!item) return;
    if (button.hasAttribute('data-cancel')) cancel(item);
    else if (button.hasAttribute('data-retry')) retry(item);
  }

  /** Finished rows are dropped; running uploads go on and are reported by toast. */
  function hide() {
    panel!.hidden = true;
    for (let i = items.length - 1; i >= 0; i--) {
      if (items[i].status === 'waiting' || items[i].status === 'uploading') continue;
      items[i].row.remove();
      items.splice(i, 1);
    }
  }

  /** The connection changed: what is queued belongs to the previous one and must not be sent. */
  function reset() {
    const stopped = unfinished().length;
    generation++;
    for (const item of items.splice(0)) {
      item.controller.abort();
      item.row.remove();
    }
    if (panel) panel.hidden = true;
    if (stopped) toast(`Đã huỷ ${stopped} tệp đang tải lên vì kết nối đã đổi`, 'info');
  }

  function renderHead() {
    const targets = new Set(items.map((item) => item.target));
    const where = targets.size === 1 ? ` vào ${[...targets][0]}` : '';
    const verb = unfinished().length ? 'Tải lên' : 'Kết thúc tải lên';
    mount().querySelector('[role="status"]')!.textContent = `${verb} ${items.length} tệp${where}`;
  }

  function renderRow(item: Item) {
    const { row, status, name } = item;
    const button = (attr: string, label: string, content: string) =>
      `<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" ${attr} aria-label="${esc(label)} ${esc(name)}">${content}</button>`;
    const cancelButton = button('data-cancel', 'Huỷ tải', icon('close', { size: 12 }));
    const retryButton = button('data-retry', 'Thử lại', 'Thử lại');
    const muted = (value: string) => `<span class="ds-text-callout ds-fg-secondary">${value}</span>`;
    const states: Record<Status, string> = {
      waiting: muted('Đang chờ') + cancelButton,
      uploading: `<span class="ds-text-callout ds-fg-secondary" data-bytes></span>${cancelButton}`,
      // Processing goes on in the background and is not followed here, so only the upload is claimed.
      done: item.note ? muted('Đã tải lên') : '<span class="ds-badge ds-badge--green ds-badge--pill">Đã tải lên</span>',
      exists: '<span class="ds-badge ds-badge--neutral ds-badge--pill">Đã có</span>',
      error: `<span class="ds-badge ds-badge--red ds-badge--pill">Lỗi</span>${item.refused ? '' : retryButton}`,
      cancelled: muted('Đã huỷ') + retryButton,
    };
    const hadFocus = row.contains(document.activeElement);
    row.innerHTML = `<span class="ml-uploads__line"><span class="ds-text-body ds-truncate" title="${esc(name)}">${esc(name)}</span><span class="ml-uploads__state">${states[status]}</span></span>
      ${status === 'uploading' ? `<span class="ds-progress" role="progressbar" aria-label="${esc(name)}" aria-valuemin="0" aria-valuemax="100"><span class="ds-progress__bar" style="display:block"></span></span>` : ''}
      ${item.note ? `<span class="ds-text-callout ds-fg-secondary">${esc(item.note)}</span>` : ''}`;
    if (status === 'uploading') renderProgress(item);
    if (hadFocus) (row.querySelector('button') ?? panel!.querySelector<HTMLButtonElement>('[data-hide]'))?.focus();
    renderHead();
  }

  function renderProgress(item: Item) {
    const percent = item.size ? Math.min(100, Math.round((item.loaded / item.size) * 100)) : 0;
    const bytes = item.row.querySelector('[data-bytes]');
    if (bytes) bytes.textContent = `${formatBytes(Math.min(item.loaded, item.size))} / ${formatBytes(item.size)}`;
    item.row.querySelector('[role="progressbar"]')?.setAttribute('aria-valuenow', String(percent));
    item.row.querySelector<HTMLElement>('.ds-progress__bar')?.style.setProperty('--progress-value', `${percent}%`);
  }

  function set(item: Item, status: Status, note = '') {
    if (status !== 'waiting' && !items.includes(item)) return; // dropped by reset()
    item.status = status;
    item.note = note;
    renderRow(item);
  }

  async function start(item: Item) {
    running++;
    set(item, 'uploading');
    try {
      await item.send(item);
    } catch (err) {
      if ((err as Error).name === 'AbortError') set(item, 'cancelled');
      else {
        const reason = reasonOf(err);
        set(item, 'error', reason);
        if (panel!.hidden) toast(`Không tải lên được “${item.name}”: ${reason}`, 'err');
      }
    }
    running--;
    pump();
  }

  function pump() {
    while (running < PARALLEL) {
      const next = items.find((item) => item.status === 'waiting');
      if (!next) return;
      start(next);
    }
  }

  function cancel(item: Item) {
    item.controller.abort();
    if (item.status === 'waiting') set(item, 'cancelled');
  }

  function retry(item: Item) {
    item.controller = new AbortController();
    item.loaded = 0;
    set(item, 'waiting');
    pump();
  }

  function enqueue(file: File, target: string, send: (item: Item) => Promise<void>) {
    const row = document.createElement('li');
    row.className = 'ml-row ml-uploads__row';
    const item: Item = { name: file.name, size: file.size, loaded: 0, status: 'waiting', note: '', refused: false, target, controller: new AbortController(), send, row };
    mount().hidden = false;
    panel!.querySelector('ul')!.append(row);
    items.push(item);
    const limit = maxBytes();
    const refusal = !file.size ? 'Tệp rỗng nên không tải lên được' : limit && file.size > limit ? `Tệp lớn hơn giới hạn ${formatBytes(limit)}` : '';
    item.refused = Boolean(refusal);
    set(item, refusal ? 'error' : 'waiting', refusal);
  }

  const transfer = (item: Item) => ({
    signal: item.controller.signal,
    onProgress: (loaded: number) => {
      item.loaded = loaded;
      renderProgress(item);
    },
  });

  /** After the bytes are stored: start indexing when the server says to, and say what will happen. */
  async function finish(item: Item, fileId: string, existed: boolean) {
    if (item.controller.signal.aborted) return;
    changed();
    let file: DriveFile;
    try {
      file = await driveApi.file(fileId);
      if (file.auto_index && file.search.state === 'not_indexed') await apiFetch(processUrl(file), { method: 'POST' });
    } catch (err) {
      return set(item, 'done', `Đã tải lên nhưng chưa lập chỉ mục được: ${(err as Error).message}`);
    }
    changed();
    if (existed) {
      const where = file.path.length ? file.path[file.path.length - 1].name : 'gốc không gian';
      set(item, 'exists', `Tệp này đã có trong ${where}`);
      return toast(`“${file.filename}” đã có trong Drive`, 'info', {
        action: { label: 'Mở', onClick: () => navigate(links.preview(file.id)) },
      });
    }
    const kind = KINDS.find((one) => one.value === file.kind)!.label;
    const stored = file.search.state === 'storage_only';
    set(item, 'done', stored ? `${file.kind === 'other' ? 'Tệp' : kind} được lưu và xem được; nội dung không đưa vào tìm kiếm.` : '');
  }

  function add({ files, folders }: Dropped, target: UploadTarget) {
    const born = generation;
    const made = new Map<string, Promise<string>>();

    /** The folder for a dropped path below the target, created once; an existing one of that name is reused. */
    function folderFor(dirs: string[]): Promise<string | null> {
      if (!dirs.length) return Promise.resolve(target.folderId);
      const key = dirs.join('/');
      let pending = made.get(key);
      if (!pending) {
        pending = makeFolder(dirs);
        made.set(key, pending);
        pending.catch(() => made.delete(key)); // so that a retry tries again
      }
      return pending;
    }
    async function makeFolder(dirs: string[]): Promise<string> {
      const parent = await folderFor(dirs.slice(0, -1));
      if (born !== generation) throw new DOMException('Đã huỷ tải lên', 'AbortError');
      const name = dirs[dirs.length - 1];
      try {
        return (await driveApi.createFolder({ name, parent_id: parent, bank_id: target.bankId })).id;
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 409)) throw err;
        const all = await driveApi.folders(target.bankId);
        const key = (value: string) => value.normalize('NFC').toLowerCase(); // as the server compares names
        const same = all.find((f) => f.parent_id === parent && key(f.name) === key(name));
        if (!same) throw err;
        return same.id;
      }
    }

    // What the space holds before this batch, to tell the user when a file was already there.
    let known: Promise<Set<string>> | null = null;
    const knownIds = () => {
      known ??= driveApi.listing({ bank_id: target.bankId, recursive: true }).then((l) => new Set(l.files.map((f) => f.id)));
      known.catch(() => (known = null));
      return known;
    };

    for (const { file, dirs } of files) {
      enqueue(file, target.name, async (item) => {
        const folderId = await folderFor(dirs);
        const ids = await knownIds();
        const place = folderId ? { folder_id: folderId } : { bank_id: target.bankId };
        const doc = await driveApi.upload(file, { ...place, ...transfer(item) });
        const existed = ids.has(doc.id);
        ids.add(doc.id);
        await finish(item, doc.id, existed);
      });
    }
    // Folders with no file in them are part of the tree too.
    for (const dirs of folders) {
      folderFor(dirs).then(changed, (err) => {
        if (born === generation) toast(`Không tạo được thư mục “${dirs.join('/')}”: ${err.message}`, 'err');
      });
    }
    pump();
  }

  function addVersion(file: File, target: DriveFile) {
    enqueue(file, target.filename, async (item) => {
      const updated = await driveApi.uploadVersion(target.id, file, transfer(item));
      await finish(item, updated.id, false);
    });
    pump();
  }

  return { add, addVersion, reset };
}
