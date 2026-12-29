/** "Nguồn đưa vào chỉ mục": the spaces of Tệp, the web sources and Ký ức. */
import { apiFetch, ApiError } from '../core/api';
import { $, esc } from '../core/dom';
import { formatNumber, formatRelativeTime } from '../core/format';
import { links } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi, type Space } from '../core/types';
import { confirmDialog, openDialog } from '../ui/dialog';
import { icon } from '../ui/icons';
import { openMenu, type MenuItem } from '../ui/menu';
import { createSwitch } from '../ui/switch';
import { toast } from '../ui/toast';
import { openWebSheet, type WebSourceRecord } from '../ui/webSheet';

const POLL_MS = 3000;

let sources: WebSourceRecord[] = [];
let spaces: Space[] = [];
let canWrite = true;
let images = false; // the server reads images and scans
let timer: number | undefined;
let seq = 0;
let changed: () => void = () => {};

const busy = (s: WebSourceRecord) => s.status === 'queued' || s.status === 'crawling';

const BADGES: Record<string, [string, string]> = {
  queued: ['neutral', 'Đang chờ'],
  crawling: ['blue', 'Đang tải'],
  failed: ['red', 'Lỗi'],
};

/** `onChange`: files may have changed (crawl progress, indexing switched, source removed). */
export function initSources(onChange: () => void): void {
  changed = onChange;
  $('idx-memory-source').innerHTML = `
    <span class="ml-filetile ml-filetile--md idx-tile">${icon('clock', { size: 18 })}</span>
    <span class="idx-row__text"><span class="ds-text-body-em">Ký ức</span><span class="ds-text-callout ds-fg-secondary">Ghi chú ngắn của nhóm, trích thực thể ngay khi lưu</span></span>
    <a class="ds-btn ds-btn--ghost ds-btn--sm" href="${links.memory()}">Mở</a>`;
  $('web-sources-list').addEventListener('click', onClick);
}

export function renderSpaces(next: Space[], writable: boolean, readsImages: boolean): void {
  images = readsImages;
  spaces = next;
  canWrite = writable;
  const wrap = $('idx-spaces');
  const focused = (document.activeElement as HTMLElement | null)?.closest<HTMLElement>('[data-space]')?.dataset.space;
  wrap.replaceChildren(...spaces.map(spaceRow));
  if (focused !== undefined) wrap.querySelector<HTMLElement>(`[data-space="${CSS.escape(focused)}"] button`)?.focus();
  renderSources();
}

function spaceRow(space: Space): HTMLElement {
  const row = document.createElement('div');
  row.className = 'ml-row';
  row.dataset.space = space.bank_id;
  const sub = space.index_enabled
    ? `Tự lập chỉ mục ${images ? 'tài liệu, ảnh' : 'tài liệu'} và mã nguồn khi tải lên`
    : 'Đang tắt: tệp vẫn xem được nhưng không vào tìm kiếm và Tri thức';
  row.innerHTML = `
    <span class="ml-filetile ml-filetile--md idx-tile">${icon('folder', { size: 18 })}</span>
    <span class="idx-row__text">
      <a class="ds-text-body-em idx-row__link ds-truncate" href="${links.drive()}" title="${esc(space.name)}">Tệp · không gian ${esc(space.name)}</a>
      <span class="ds-text-callout ds-fg-secondary">${sub} · bank ${esc(space.bank_id)}</span>
    </span>`;
  const toggle = createSwitch({
    label: `Lập chỉ mục không gian ${space.name}`,
    checked: space.index_enabled,
    onChange: async (on) => {
      toggle.el.disabled = true;
      try {
        await driveApi.updateSpace(space.bank_id, { index_enabled: on });
        toast(on ? `Đã bật lập chỉ mục cho ${space.name}` : `Đã tắt lập chỉ mục cho ${space.name}`, 'ok');
        refreshSummary();
        changed();
      } catch (err) {
        toggle.set(!on);
        toast(`Không đổi được: ${(err as Error).message}`, 'err');
      }
      toggle.el.disabled = false;
    },
  });
  toggle.el.disabled = !canWrite || space.my_access !== 'edit';
  row.append(toggle.el);
  return row;
}

export async function loadSources(): Promise<void> {
  const mine = ++seq;
  window.clearTimeout(timer);
  try {
    const next = await apiFetch<WebSourceRecord[]>('/sources');
    if (mine !== seq) return;
    sources = next;
  } catch (err) {
    if (mine !== seq) return;
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) sources = [];
    $('web-sources').hidden = false;
    $('web-sources-list').innerHTML = `<div class="ml-row" role="alert">
      <span class="idx-row__text"><span class="ds-text-body-em">Không thể tải nguồn web</span><span class="ds-text-callout idx-danger">${esc((err as Error).message)}</span></span>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-source-retry>Thử lại</button></div>`;
    return;
  }
  renderSources();
  if (!sources.some(busy)) return;
  timer = window.setTimeout(async () => {
    changed(); // pages appear one by one while the crawl runs
    await loadSources();
    if (!sources.some(busy)) {
      changed();
      refreshSummary();
    }
  }, POLL_MS);
}

/** Another identity, or access was refused: nothing read before may stay on screen. */
export function resetSources(): void {
  stopSources();
  sources = [];
  spaces = [];
  $('idx-spaces').replaceChildren();
  $('web-sources').hidden = true;
  $('web-sources-list').innerHTML = '';
}

/** The screen is closed: drop pending answers and the poller. */
export function stopSources(): void {
  seq++;
  window.clearTimeout(timer);
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function schedule(hours: number | null): string {
  if (!hours) return 'cập nhật khi bấm';
  if (hours === 24) return 'cập nhật hằng ngày';
  if (hours === 168) return 'cập nhật hằng tuần';
  return `cập nhật mỗi ${hours} giờ`;
}

function renderSources(): void {
  const shown = sources.filter((s) => spaces.length !== 1 || s.bank_id === spaces[0].bank_id);
  $('web-sources').hidden = !shown.length;
  const wrap = $('web-sources-list');
  const active = document.activeElement as HTMLElement | null;
  const focus = active && wrap.contains(active) ? { id: active.closest<HTMLElement>('[data-source]')?.dataset.source, act: active.dataset.act } : null;
  wrap.innerHTML = shown.map(sourceRow).join('');
  if (focus?.id) wrap.querySelector<HTMLElement>(`[data-source="${CSS.escape(focus.id)}"] [data-act="${focus.act}"]`)?.focus();
}

/** A source writes into its bank: no changes where that space is view only. */
const canEdit = (s: WebSourceRecord) => canWrite && spaces.find((space) => space.bank_id === s.bank_id)?.my_access !== 'view';

function sourceRow(s: WebSourceRecord): string {
  const meta = [
    `${formatNumber(s.page_count)} trang`,
    s.max_depth ? `sâu ${s.max_depth} cấp` : 'chỉ một trang',
    schedule(s.refresh_interval_hours),
    'lưu thành tệp trong thư mục “Trang web”',
    s.last_crawled_at && `cập nhật lần cuối: ${formatRelativeTime(s.last_crawled_at).toLowerCase()}`,
    spaces.length > 1 && `bank ${s.bank_id}`,
    ...s.tags.map((t) => `#${t}`),
  ].filter(Boolean);
  const badge = BADGES[s.status];
  const host = hostOf(s.root_url);
  return `<div class="ml-row" data-source="${esc(s.id)}">
    <span class="ml-filetile ml-filetile--md idx-tile">${icon('globe', { size: 18 })}</span>
    <span class="idx-row__text">
      <a class="ds-text-body-em idx-row__link ds-truncate" href="${esc(s.root_url)}" target="_blank" rel="noopener noreferrer" title="${esc(s.root_url)}">Web · ${esc(host)}</a>
      <span class="ds-text-callout ds-fg-secondary">${esc(meta.join(' · '))}</span>
      ${s.error ? `<span class="ds-text-callout idx-danger">Lý do: ${esc(s.error)}</span>` : ''}
    </span>
    ${badge ? `<span class="ds-badge ds-badge--${badge[0]} ds-badge--pill" role="status">${badge[1]}</span>` : ''}
    ${canEdit(s) ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-act="refresh" ${busy(s) ? 'disabled' : ''} aria-label="Cập nhật nguồn ${esc(host)}">Cập nhật</button>` : ''}
    <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-act="menu" aria-label="Thao tác nguồn web ${esc(host)}" aria-haspopup="menu">${icon('dots', { size: 16 })}</button>
  </div>`;
}

function onClick(ev: Event): void {
  const button = (ev.target as Element).closest<HTMLButtonElement>('button');
  if (!button) return;
  if (button.hasAttribute('data-source-retry')) {
    loadSources();
    return;
  }
  const source = sources.find((s) => s.id === button.closest<HTMLElement>('[data-source]')?.dataset.source);
  if (!source) return;
  if (button.dataset.act === 'refresh') refresh(source);
  if (button.dataset.act === 'menu') openMenu(button, menuItems(source));
}

function menuItems(source: WebSourceRecord): MenuItem[] {
  const items: MenuItem[] = [
    { label: 'Mở trang web', onSelect: () => window.open(source.root_url, '_blank', 'noopener') },
    { label: 'Các trang đã nạp…', onSelect: () => showPages(source) },
  ];
  if (!canEdit(source)) return items;
  items.push({ label: 'Sửa tuỳ chọn…', onSelect: () => openWebSheet({ source, banks: [], onSaved: loadSources }) });
  if (source.refresh_interval_hours) items.push({ label: 'Tạm dừng tự cập nhật', onSelect: () => pause(source) });
  items.push(
    'divider',
    { label: 'Xoá nguồn, giữ tài liệu', onSelect: () => remove(source, false) },
    { label: 'Xoá nguồn và tài liệu', destructive: true, onSelect: () => remove(source, true) },
  );
  return items;
}

async function refresh(source: WebSourceRecord) {
  try {
    await apiFetch(`/sources/${encodeURIComponent(source.id)}/refresh`, { method: 'POST' });
    toast('Đang cập nhật nguồn web…');
    await loadSources();
  } catch (err) {
    toast(`Không thể cập nhật: ${(err as Error).message}`, 'err');
  }
}

async function pause(source: WebSourceRecord) {
  try {
    await apiFetch(`/sources/${encodeURIComponent(source.id)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_interval_hours: null }),
    });
    toast('Đã tạm dừng tự cập nhật. Bật lại trong “Sửa tuỳ chọn”.', 'ok');
    await loadSources();
  } catch (err) {
    toast(`Không tạm dừng được: ${(err as Error).message}`, 'err');
  }
}

async function remove(source: WebSourceRecord, withDocuments: boolean) {
  const confirmed = await confirmDialog({
    title: 'Xoá nguồn web?',
    message: withDocuments
      ? `Xoá nguồn ${source.root_url} và chuyển mọi tài liệu đã nạp từ nó vào thùng rác?`
      : `Xoá nguồn ${source.root_url}? Tài liệu đã nạp vẫn được giữ.`,
    confirmLabel: withDocuments ? 'Xoá nguồn và tài liệu' : 'Xoá nguồn',
    destructive: true,
  });
  if (!confirmed) return;
  try {
    await apiFetch(`/sources/${encodeURIComponent(source.id)}?delete_documents=${withDocuments}`, { method: 'DELETE' });
    toast('Đã xoá nguồn web', 'ok');
    refreshSummary();
    await loadSources();
    changed();
  } catch (err) {
    toast(`Không thể xoá: ${(err as Error).message}`, 'err');
  }
}

type SourcePage = { document_id: string; version: string; title: string; error: string | null; fetched_at: string | null };

async function showPages(source: WebSourceRecord) {
  const dialog = openDialog({
    title: 'Các trang đã nạp',
    subtitle: source.root_url,
    body: '<div role="status">Đang tải…</div>',
  });
  dialog.body.addEventListener('click', (ev) => {
    if ((ev.target as Element).closest('a')) dialog.close();
  });
  try {
    const found = await apiFetch<{ pages: Record<string, SourcePage> }>(`/sources/${encodeURIComponent(source.id)}`);
    const rows = Object.entries(found.pages).map(([url, page]) => {
      const name = esc(page.title || url);
      const title = page.document_id
        ? `<a class="ds-text-body-em ds-truncate" href="${esc(links.doc(page.document_id, { v: page.version }))}" title="${name}">${name}</a>`
        : `<span class="ds-text-body-em ds-truncate" title="${name}">${name}</span>`;
      return `<div class="ml-row"><span class="idx-row__text">${title}
        <span class="ds-text-callout ds-fg-secondary ds-truncate" title="${esc(url)}">${esc(url)}</span>
        ${page.error ? `<span class="ds-text-callout idx-danger">${esc(page.error)}</span>` : ''}</span></div>`;
    });
    dialog.body.innerHTML = rows.length
      ? `<div class="ml-group">${rows.join('')}</div>`
      : '<p class="ds-text-body ds-fg-secondary">Chưa nạp được trang nào.</p>';
  } catch (err) {
    dialog.body.innerHTML = `<p class="idx-danger" role="alert">Không thể tải danh sách trang: ${esc((err as Error).message)}</p>`;
  }
}
