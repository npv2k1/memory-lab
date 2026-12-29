/** "Thùng rác": restore, delete for good, or empty it. */
import { apiFetch, onIdentityChange } from '../core/api';
import { $, esc } from '../core/dom';
import { extensionOf, formatBytes, formatNumber, formatRelativeTime } from '../core/format';
import { links, navigate, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { refreshSummary } from '../core/store';
import { driveApi, type Listing } from '../core/types';
import { confirmDialog } from '../ui/dialog';
import { fileTile } from '../ui/fileTile';
import { icon } from '../ui/icons';
import { emptyState, errorState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';

type Trashed = Awaited<ReturnType<typeof driveApi.trashed>>[number] & { my_access?: 'edit' | 'view'; has_translation?: boolean };
/** One file of the trash with every version of it that is there. */
type Entry = { id: string; filename: string; bank_id: string; versions: Trashed[] };

const DAY_MS = 86_400_000;

let entries: Entry[] = [];
let canWrite = false;
let seq = 0;
let shows = 0;
let busy = false;

/** Restoring and deleting for good need edit access to every version that is here. */
const editable = (entry: Entry) => canWrite && entry.versions.every((v) => v.my_access !== 'view');

function group(records: Trashed[]): Entry[] {
  const found = new Map<string, Entry>();
  for (const r of records) {
    const entry = found.get(r.id);
    if (entry) entry.versions.push(r);
    else found.set(r.id, { id: r.id, filename: r.filename, bank_id: r.bank_id, versions: [r] });
  }
  const newest = (e: Entry) => e.versions.reduce((at, v) => Math.max(at, Date.parse(v.trashed_at ?? '') || 0), 0);
  return [...found.values()].sort((a, b) => newest(b) - newest(a));
}

async function load(): Promise<void> {
  const mine = ++seq;
  try {
    const [records, settings] = await Promise.all([driveApi.trashed(), driveApi.settings()]);
    if (mine !== seq) return;
    entries = group(records);
    canWrite = settings.my_role !== 'viewer';
    render();
  } catch (err) {
    if (mine !== seq) return;
    entries = [];
    $('tr-count').textContent = 'Thùng rác';
    $('btn-empty-trash').hidden = $('tr-warning').hidden = true;
    $('trash-list').innerHTML = errorState('Không thể tải thùng rác', err, { retry: true });
    return;
  }
  loadQuota(mine);
}

/** How much of the storage the trash still takes. */
async function loadQuota(mine: number) {
  let usage: Listing['usage'];
  try {
    ({ usage } = await driveApi.listing());
  } catch (err) {
    if (mine === seq) $('tr-quota').textContent = `Không đọc được dung lượng đang dùng: ${(err as Error).message}`;
    return;
  }
  if (mine !== seq) return;
  const limit = usage.limit_bytes ? ` trong hạn mức ${formatBytes(usage.limit_bytes)}` : '';
  $('tr-quota').textContent = `Tệp trong thùng rác vẫn tính vào dung lượng lưu trữ: thùng rác đang chiếm ${formatBytes(usage.trash_bytes)}, tổng đã dùng ${formatBytes(usage.bytes)}${limit}.`;
}

/** The server decides how long the trash keeps files; say the number its records show. */
function keepDays(): number | null {
  const record = entries.flatMap((e) => e.versions).find((v) => v.trashed_at && v.purge_after);
  return record ? Math.round((Date.parse(record.purge_after!) - Date.parse(record.trashed_at!)) / DAY_MS) : null;
}

function daysLeft(entry: Entry): number | null {
  const due = entry.versions.map((v) => Date.parse(v.purge_after ?? '')).filter(Boolean);
  return due.length ? Math.max(0, Math.ceil((Math.min(...due) - Date.now()) / DAY_MS)) : null;
}

const KINDS: [RegExp, string][] = [
  [/^(pdf|docx?|odt|rtf|md|txt|html?|pptx?)$/, 'Tài liệu'],
  [/^(py|js|jsx|ts|tsx|go|rs|java|c|h|cpp|cs|rb|php|sh|json|ya?ml|toml|sql|css)$/, 'Mã nguồn'],
  [/^(png|jpe?g|gif|webp|svg|heic|bmp|tiff?|avif)$/, 'Ảnh'],
  [/^(mp4|mov|webm|mkv|avi)$/, 'Video'],
  [/^(mp3|m4a|wav|ogg|flac|aac)$/, 'Âm thanh'],
  [/^(xlsx?|csv|ods)$/, 'Bảng tính'],
  [/^(zip|tar|gz|tgz|rar|7z)$/, 'Tệp nén'],
  [/^(fig|sketch|psd|ai|xd)$/, 'Thiết kế'],
];

const kindOf = (ext: string) => KINDS.find(([pattern]) => pattern.test(ext))?.[1] ?? 'Tệp khác';

function row(entry: Entry): string {
  const first = entry.versions[0];
  const ext = first.extension || extensionOf(entry.filename);
  const trashedAt = first.trashed_at ? formatRelativeTime(first.trashed_at).toLowerCase() : '';
  const left = daysLeft(entry);
  const chunks = entry.versions.reduce((sum, v) => sum + (v.chunk_count ?? 0), 0);
  const meta = [
    trashedAt && `Xoá ${trashedAt}`,
    left === null ? '' : left ? `còn ${left} ngày` : 'sắp xoá hẳn',
    kindOf(ext),
    formatBytes(entry.versions.reduce((sum, v) => sum + v.size_bytes, 0)),
    chunks ? `${formatNumber(chunks)} đoạn` : '',
    entry.versions.length > 1 ? `${entry.versions.length} phiên bản` : '',
    entry.bank_id,
    editable(entry) ? '' : 'chỉ xem',
  ].filter(Boolean);
  const name = esc(entry.filename);
  const id = esc(entry.id);
  return `<div class="ml-row">
    ${fileTile(ext, 'md')}
    <span class="tr-row__text">
      <span class="ds-text-body-em ds-truncate" title="${name}">${name}</span>
      <span class="ds-text-callout ds-fg-secondary">${esc(meta.join(' · '))}</span>
    </span>
    ${
      editable(entry)
        ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-trash-restore="${id}" aria-label="Khôi phục ${name}">Khôi phục</button>
           <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-trash-purge="${id}" aria-label="Xoá hẳn ${name}" title="Xoá hẳn">${icon('trash', { size: 15 })}</button>`
        : ''
    }
  </div>`;
}

function render(): void {
  const days = keepDays();
  $('tr-subtitle').textContent = `Tệp đã xoá bị ẩn khỏi Tệp, chỉ mục và tìm kiếm, ${days === null ? 'rồi tự xoá hẳn khi hết thời hạn lưu giữ' : `tự xoá hẳn sau ${days} ngày`}.`;
  $('tr-count').textContent = entries.length ? `${formatNumber(entries.length)} tệp` : 'Thùng rác';
  $('btn-empty-trash').hidden = !entries.some(editable);
  $('tr-warning').hidden = !entries.length;
  $('trash-list').innerHTML = entries.length
    ? `<div class="ml-group">${entries.map(row).join('')}</div>`
    : emptyState({ title: 'Thùng rác trống', description: 'Tệp bạn xoá sẽ nằm ở đây cho đến khi hết thời hạn lưu giữ.', iconName: 'trash' });
}

/** Run one change with every button off, then show what is left. */
async function change(work: () => Promise<void>, failure: string): Promise<void> {
  if (busy) return;
  busy = true;
  const buttons = () => document.querySelectorAll<HTMLButtonElement>('#screen-trash button');
  buttons().forEach((b) => (b.disabled = true));
  try {
    await work();
  } catch (err) {
    toast(`${failure}: ${(err as Error).message}`, 'err');
  }
  busy = false;
  refreshSummary();
  await load();
  buttons().forEach((b) => (b.disabled = false));
  // The button that was pressed is gone or was disabled: keep the keyboard on this screen.
  if (document.activeElement === document.body) {
    document.querySelector<HTMLElement>('#trash-list [data-trash-restore]')?.focus();
  }
}

function restore(entry: Entry): Promise<void> {
  return change(async () => {
    await apiFetch(`/documents/${encodeURIComponent(entry.id)}/restore`, { method: 'POST' });
    const indexed = entry.versions.some((v) => v.chunk_count);
    toast(`${entry.filename} đã về lại Tệp${indexed ? ' và chỉ mục' : ''}.`, 'ok', {
      title: 'Đã khôi phục',
      action: { label: 'Xem', onClick: () => navigate(links.preview(entry.id)) },
    });
  }, `Không khôi phục được “${entry.filename}”`);
}

/** The server purges the translation with a file that goes for good. */
const translated = (entry: Entry) => entry.versions.some((v) => v.has_translation);

async function purge(entry: Entry): Promise<void> {
  const confirmed = await confirmDialog({
    title: 'Xoá hẳn?',
    message: `Xoá hẳn “${entry.filename}”? Không khôi phục lại được.${translated(entry) ? ' Bản dịch tiếng Việt của tệp cũng bị xoá hẳn.' : ''}`,
    confirmLabel: 'Xoá hẳn',
    destructive: true,
  });
  if (!confirmed) return;
  await change(async () => {
    // Only the versions in the trash: without `version` the server would delete live ones too.
    for (const v of entry.versions) {
      await apiFetch(`/documents/${encodeURIComponent(entry.id)}?purge=true&version=${encodeURIComponent(v.version)}`, { method: 'DELETE' });
    }
    toast(`Đã xoá hẳn “${entry.filename}”`, 'ok');
  }, `Không xoá được “${entry.filename}”`);
}

async function emptyTrash(): Promise<void> {
  const mine = entries.filter(editable).length;
  const others = entries.length - mine;
  const along = entries.some((e) => editable(e) && translated(e)) ? ' Bản dịch của những tệp này cũng bị xoá hẳn.' : '';
  const kept = others ? ` ${formatNumber(others)} tệp bạn chỉ được xem vẫn ở lại.` : '';
  const confirmed = await confirmDialog({
    title: 'Dọn sạch thùng rác?',
    message: `Xoá hẳn ${formatNumber(mine)} tệp trong thùng rác mà bạn được sửa? Không khôi phục lại được.${along}${kept}`,
    confirmLabel: 'Dọn sạch',
    destructive: true,
  });
  if (!confirmed) return;
  await change(async () => {
    const { purged } = await driveApi.emptyTrash();
    if (purged) toast(`Đã xoá hẳn ${formatNumber(purged)} tệp`, 'ok');
    else toast('Không có tệp nào được xoá hẳn.', 'err');
  }, 'Không dọn được thùng rác');
}

export function init() {
  onIdentityChange(() => {
    seq++;
    entries = [];
    canWrite = false;
    if ($('screen-trash').hidden) return;
    $('trash-list').innerHTML = skeleton(2);
    load();
  });
  $('btn-empty-trash').addEventListener('click', emptyTrash);
  $('trash-list').addEventListener('click', (ev) => {
    const button = (ev.target as Element).closest<HTMLButtonElement>('button');
    if (!button) return;
    if (button.hasAttribute('data-retry')) {
      load();
      return;
    }
    const id = button.dataset.trashRestore ?? button.dataset.trashPurge;
    const entry = entries.find((e) => e.id === id);
    if (!entry) return;
    if (button.dataset.trashRestore) restore(entry);
    else purge(entry);
  });
}

export function show(_route: Route) {
  if (!entries.length) {
    $('tr-count').textContent = 'Đang tải…';
    $('trash-list').innerHTML = skeleton(2);
  }
  const shown = ++shows;
  load().then(() => {
    if (shown === shows) restoreScroll();
  });
}

export function hide() {
  shows++;
  seq++;
}
