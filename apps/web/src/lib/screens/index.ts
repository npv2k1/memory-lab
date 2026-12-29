/** "Chỉ mục & metadata": counts, sources and the files that can be searched. */
import { apiFetch, ApiError, onIdentityChange, openSource } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import { fileTypeMeta, formatBytes, formatNumber, formatRelativeTime, toDate } from '../core/format';
import { links, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { getSpace, getSummary, getSummaryError, refreshSummary, subscribe } from '../core/store';
import { driveApi, type DriveFile, type RunManifest, type SearchState, type Space } from '../core/types';
import { askReprocessOptions, type ProcessConfig } from '../reprocess';
import { onRunChange, startProcessing, trackRun, type RunChange } from '../runs';
import { confirmDialog } from '../ui/dialog';
import { icon } from '../ui/icons';
import { openMenu, type MenuItem } from '../ui/menu';
import { mountPipelineBar } from '../ui/pipelineBar';
import { emptyState, errorState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { openWebSheet } from '../ui/webSheet';
import { initSources, loadSources, renderSpaces, resetSources, stopSources } from './indexSources';
import { dismissUpload, initUploads, openUploadSheet, setImageUploads, uploadFiles, uploads } from './indexUpload';

type LiveManifest = RunManifest & { stage_details?: { chunk?: { chunk_count?: number } } };

const PAGE = 100;

const STATE_FILTERS: { value: '' | SearchState; label: string }[] = [
  { value: '', label: 'Tất cả' },
  { value: 'searchable', label: 'Sẵn sàng' },
  { value: 'processing', label: 'Đang xử lý' },
  { value: 'failed', label: 'Lỗi' },
  { value: 'not_indexed', label: 'Chưa xử lý' },
  { value: 'excluded', label: 'Tắt tìm kiếm' },
];

const FAILED_AT: Record<string, string> = {
  queued: 'Chờ xử lý',
  parse: 'Đọc',
  normalize: 'Chuẩn hoá',
  chunk: 'Chia đoạn',
  enrich: 'Trích thực thể',
  index: 'Vector',
};

let visible = false;
let seq = 0;
let files: DriveFile[] | null = null; // indexable files of the space(s) shown
let spaces: Space[] = [];
let canWrite = true;
let editableBanks: string[] = []; // spaces the user may add to
let shows = 0;
let loadError: unknown = null;
let loadedSpace: string | null = null;
let query = '';
let stateFilter: '' | SearchState = '';
let sourceFilter: '' | 'upload' | 'web' = '';
let selecting = false;
let limit = PAGE;
let images = false; // the server reads images and scans
const selected = new Set<string>();

// ---------- Data ----------
async function load(): Promise<void> {
  const mine = ++seq;
  const space = getSpace();
  loadedSpace = space;
  try {
    const [all, settings] = await Promise.all([driveApi.spaces(), driveApi.settings()]);
    const shown = space ? all.filter((s) => s.bank_id === space) : all;
    const banks = space ? [space] : all.map((s) => s.bank_id);
    const listings = await Promise.all(banks.map((bank_id) => driveApi.listing({ bank_id, recursive: true })));
    if (mine !== seq) return;
    spaces = shown;
    canWrite = settings.my_role !== 'viewer';
    images = Boolean(settings.swift_ml);
    setImageUploads(images);
    editableBanks = canWrite ? all.filter((s) => s.my_access === 'edit').map((s) => s.bank_id) : [];
    files = listings.flatMap((l) => l.files).filter((f) => f.search.state !== 'storage_only');
    loadError = null;
    for (const f of files) {
      if (f.search.state === 'processing' && f.search.run_id) trackRun(f.search.run_id, f.id, f.version);
    }
    for (const id of selected) if (!files.some((f) => f.id === id)) selected.delete(id);
    renderSpaces(spaces, canWrite, images);
  } catch (err) {
    if (mine !== seq) return;
    loadError = err;
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) forget(); // no access: keep nothing of the old answer
  }
  render();
}

/** Drop everything read for the previous identity or access. */
function forget(): void {
  files = null;
  spaces = [];
  editableBanks = [];
  images = false;
  setImageUploads(false);
  selecting = false;
  selected.clear();
  resetSources();
}

function onRun({ docId, version, manifest, finished }: RunChange): void {
  if (!visible) return;
  if (finished) {
    load();
    return;
  }
  const file = files?.find((f) => f.id === docId && f.version === version);
  if (!file || !manifest) return;
  file.search = {
    ...file.search,
    state: 'processing',
    progress: manifest.progress ?? file.search.progress,
    stage: manifest.current_stage ?? file.search.stage,
    stages: manifest.stages ?? file.search.stages,
    // The count of a running run is in the details of its chunk stage.
    chunk_count: manifest.chunk_count ?? (manifest as LiveManifest).stage_details?.chunk?.chunk_count ?? file.search.chunk_count,
  };
  render();
}

// ---------- Rendering ----------
const fold = (text: string) => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/đ/gi, 'd').toLowerCase();
const updatedAt = (f: DriveFile) => toDate(f.search.updated_at || f.modified_at).getTime() || 0;

/** Files matching the search box and the source chips; the state chips count these. */
function matching(): DriveFile[] {
  const words = fold(query).split(/\s+/).filter(Boolean); // "so tay" also finds "so-tay.md"
  return (files ?? []).filter((f) => {
    if (sourceFilter && (f.source === 'web') !== (sourceFilter === 'web')) return false;
    const text = fold(`${f.filename} ${f.tags.map((t) => `#${t}`).join(' ')} ${f.source_uri ?? ''}`);
    return words.every((word) => text.includes(word));
  });
}

function sorted(list: DriveFile[]): DriveFile[] {
  const by = $select('idx-sort').value;
  const compare: Record<string, (a: DriveFile, b: DriveFile) => number> = {
    updated: (a, b) => updatedAt(b) - updatedAt(a),
    name: (a, b) => a.filename.localeCompare(b.filename, 'vi'),
    chunks: (a, b) => b.search.chunk_count - a.search.chunk_count,
    entities: (a, b) => b.search.entity_count - a.search.entity_count,
  };
  return [...list].sort(compare[by]);
}

function render(): void {
  const root = $('docs-list-view');
  const active = document.activeElement as HTMLElement | null;
  const focus = active && root.contains(active) && active.dataset.key ? `[data-key="${CSS.escape(active.dataset.key)}"]` : '';
  renderStats();
  renderList();
  if (focus && !active!.isConnected) root.querySelector<HTMLElement>(focus)?.focus();
}

function stat(label: string, value: string, note: string, unit = ''): string {
  return `<div class="ds-stat"><span class="ds-stat__label">${label}</span>
    <span class="ds-text-title-1-em">${esc(value)}${unit ? ` <span class="ds-text-title-3 ds-fg-secondary idx-stat__unit">${esc(unit)}</span>` : ''}</span>
    <span class="ds-text-callout ds-fg-secondary">${esc(note)}</span></div>`;
}

function renderStats(): void {
  const s = getSummary();
  const error = getSummaryError();
  const n = (value: number | undefined) => (value === undefined ? (error ? '–' : '…') : formatNumber(value));
  const sizes = s?.chunk_size ? `${s.size_unit === 'chars' ? 'Ký tự' : 'Token'} · ${s.chunk_size} · chồng ${s.overlap}` : '';
  $('idx-stats').innerHTML = [
    stat('Tệp đã lập chỉ mục', n(s?.indexed_files), error ? 'Không tải được số liệu' : `${n(s?.storage_only_files)} tệp chỉ lưu trữ`, `/ ${n(s?.files)}`),
    stat('Đoạn', n(s?.chunks), sizes),
    stat('Thực thể &amp; quan hệ', `${n(s?.entities)} · ${n(s?.relations)}`, 'Xem ở Tri thức'),
    stat('Hàng đợi', n(s?.processing), !s ? '' : s.failed ? `${n(s.failed)} tệp lỗi cần xem` : 'Không có tệp lỗi', 'đang chạy'),
  ].join('');
}

function renderList(): void {
  const attention = $('idx-attention');
  const rows = $('idx-rows');
  const label = $('idx-list-label');
  $('idx-toolbar').hidden = !files?.length;
  renderHeadActions();
  if (selecting && !hasEditable()) selecting = false;

  if (!files) {
    attention.hidden = !uploads.length;
    $('idx-attention-rows').innerHTML = uploads.map(uploadRow).join('');
    rows.innerHTML = loadError ? errorState('Không thể tải danh sách tài liệu', loadError, { retry: true }) : skeleton(4);
    return;
  }

  const found = matching();
  renderFilters(found);
  const list = sorted(stateFilter ? found.filter((f) => f.search.state === stateFilter) : found);
  const urgent = stateFilter ? [] : list.filter((f) => f.search.state === 'processing' || f.search.state === 'failed');
  const rest = list.filter((f) => !urgent.includes(f));

  attention.hidden = !urgent.length && !uploads.length;
  $('idx-attention-rows').innerHTML = uploads.map(uploadRow).join('') + urgent.map(row).join('');

  const narrowed = Boolean(query.trim() || stateFilter || sourceFilter);
  label.textContent = narrowed ? `Kết quả (${formatNumber(list.length)})` : $select('idx-sort').value === 'updated' ? 'Mới vào chỉ mục' : 'Trong chỉ mục';
  $('idx-main').hidden = !rest.length && Boolean(urgent.length || uploads.length);

  const stale = loadError ? `<p class="ds-text-callout idx-danger idx-note" role="alert">Không tải lại được: ${esc((loadError as Error).message)} <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-retry>Thử lại</button></p>` : '';
  if (!files.length) {
    rows.innerHTML = stale + emptyState({
      title: 'Chưa có tệp nào trong chỉ mục',
      description: `Tải ${images ? 'tài liệu, ảnh' : 'tài liệu'} hoặc mã nguồn lên, hoặc thêm một trang web để bắt đầu xây dựng kho tri thức.`,
      iconName: 'list',
    });
  } else if (!rest.length) {
    rows.innerHTML = stale + emptyState({ title: 'Không có tệp nào khớp', description: 'Thử đổi từ khoá hoặc bỏ bộ lọc.', iconName: 'searchOff' });
  } else {
    const more = rest.length > limit ? `<button type="button" class="ds-btn ds-btn--secondary idx-more" data-more data-key="more">Hiện thêm ${formatNumber(Math.min(PAGE, rest.length - limit))} tệp</button>` : '';
    rows.innerHTML = `${stale}<div class="ml-group">${rest.slice(0, limit).map(row).join('')}</div>${more}`;
  }
  renderBulk();
}

const hasEditable = () => canWrite && Boolean(files?.some((f) => f.my_access === 'edit'));

/** Adding needs a space the user may edit; until that is known the buttons wait. */
function renderHeadActions(): void {
  const known = files !== null;
  for (const id of ['btn-pick-files', 'btn-toggle-web-form']) {
    const button = $<HTMLButtonElement>(id);
    button.hidden = known ? !editableBanks.length : Boolean(loadError);
    button.disabled = !known;
  }
}

/** The bank a sheet or a drop starts with: the chosen space, else one that can be written. */
function startBank(): string {
  const space = getSpace();
  return editableBanks.includes(space ?? 'default') ? (space ?? '') : (editableBanks[0] ?? '');
}

function renderFilters(found: DriveFile[]): void {
  $('idx-state-filter').innerHTML = STATE_FILTERS.map(({ value, label }) => {
    const total = value ? found.filter((f) => f.search.state === value).length : found.length;
    if (value && !total && value !== stateFilter) return '';
    return `<button type="button" class="ml-pill-btn" data-state="${value}" data-key="state:${value}" aria-pressed="${value === stateFilter}">${label} <span class="idx-chip__count">${formatNumber(total)}</span></button>`;
  }).join('');
  const web = files!.some((f) => f.source === 'web');
  if (!web) sourceFilter = '';
  $('docs-source-filter').hidden = !web;
  for (const chip of document.querySelectorAll<HTMLElement>('[data-docs-source]')) {
    chip.setAttribute('aria-pressed', String(chip.dataset.docsSource === sourceFilter));
  }
}

function uploadRow(u: (typeof uploads)[number]): string {
  const percent = u.total ? Math.round((u.loaded / u.total) * 100) : 0;
  const status = u.error
    ? `<span class="ds-text-callout idx-danger">Không tải lên được: ${esc(u.error)}</span>`
    : `<span class="ds-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-label="Đang tải lên ${esc(u.name)}"><span class="ds-progress__bar" style="inline-size:${percent}%"></span></span>
       <span class="ds-text-callout ds-fg-secondary">Đang tải lên · ${percent}%</span>`;
  return `<div class="ml-row">
    <span class="ml-filetile ml-filetile--md">${icon('upload', { size: 16 })}</span>
    <span class="idx-row__text"><span class="ds-text-body-em ds-truncate" title="${esc(u.name)}">${esc(u.name)}</span>${status}</span>
    ${u.error ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-dismiss="${u.key}" data-key="dismiss:${u.key}">Bỏ qua</button>` : ''}
  </div>`;
}

function stageBadges({ search }: DriveFile): string {
  const tone = (...names: string[]) => {
    const states = names.map((name) => search.stages[name] ?? 'pending');
    if (states.includes('failed')) return 'red';
    if (states.includes('running')) return 'blue';
    if (states.every((s) => s === 'completed')) return 'green';
    return states.includes('completed') ? 'blue' : 'neutral';
  };
  const badges: [string, string][] = [
    ['Đọc', tone('parse', 'normalize')],
    [search.stages.chunk === 'completed' && search.chunk_count ? `Chia đoạn · ${search.chunk_count}` : 'Chia đoạn', tone('chunk')],
    ...(search.stages.enrich === 'skipped' ? [] : [['Metadata & thực thể', tone('enrich')] as [string, string]]),
    ['Vector', tone('index')],
  ];
  return `<span class="idx-stages">${badges.map(([label, color]) => `<span class="ds-badge ds-badge--${color}">${esc(label)}</span>`).join('')}<span class="ds-text-callout ds-fg-secondary">${Math.round(search.progress)}%</span></span>`;
}

function labels(f: DriveFile): string[] {
  return [
    ...(f.tags.length ? [f.tags.map((t) => `#${t}`).join(' ')] : []),
    ...(f.version_count > 1 ? [`phiên bản ${f.version_number}`] : []),
    ...(spaces.length > 1 ? [`bank ${f.bank_id}`] : []),
  ];
}

function webAddress(url: string): string {
  return url.replace(/^https?:\/\//, '').replace(/\/$/, '');
}

function metaLine(f: DriveFile): string {
  const { state, chunk_count: chunks, entity_count: entities } = f.search;
  if (state === 'failed') {
    const at = FAILED_AT[f.search.stage ?? ''] ?? Object.entries(f.search.stages).find(([, s]) => s === 'failed')?.[0] ?? 'xử lý';
    return `Dừng ở bước ${at}: ${f.search.error || 'Lỗi không xác định'}. Tệp vẫn nằm trong Tệp.`;
  }
  const parts = state === 'not_indexed'
    ? [formatBytes(f.size_bytes)]
    : [`${formatNumber(chunks)} đoạn`, ...(entities ? [`${formatNumber(entities)} thực thể`] : [])];
  if (f.source_uri) parts.push(webAddress(f.source_uri));
  const when = formatRelativeTime(f.search.updated_at || f.modified_at);
  return [...parts, ...labels(f), ...(when ? [when.toLowerCase()] : [])].join(' · ');
}

function statusBadge(f: DriveFile): string {
  const pill = (tone: string, text: string, title = '') =>
    `<span class="ds-badge ds-badge--${tone} ds-badge--pill"${title ? ` title="${esc(title)}"` : ''}>${text}</span>`;
  switch (f.search.state) {
    case 'searchable':
      return f.search.error ? pill('orange', 'Lần xử lý mới lỗi', f.search.error) : pill('green', 'Sẵn sàng');
    case 'excluded':
      return pill('neutral', 'Tắt tìm kiếm', 'Đã xử lý nhưng thư mục hoặc không gian đang tắt lập chỉ mục');
    case 'not_indexed':
      return pill('neutral', 'Chưa xử lý');
    case 'failed':
      return pill('red', 'Lỗi');
    default:
      return `<span class="ds-spinner ds-spinner--sm" role="status" aria-label="Đang xử lý, ${Math.round(f.search.progress)}%"></span>`;
  }
}

function row(f: DriveFile): string {
  const web = f.source === 'web';
  const tile = web ? { label: 'WEB', tone: 'key' } : fileTypeMeta(f.extension);
  const editable = canWrite && f.my_access === 'edit';
  const name = esc(f.filename);
  const id = esc(f.id);
  const state = f.search.state;
  const retry = state === 'failed' && (images || f.kind !== 'image'); // no reader for images while swift-ml is off
  const action = !editable ? '' : retry ? 'Thử lại' : state === 'not_indexed' && f.auto_index ? 'Xử lý' : '';
  const check = !selecting
    ? ''
    : `<input type="checkbox" class="ds-checkbox" data-select="${id}" data-key="select:${id}" aria-label="Chọn ${name}" ${selected.has(f.id) ? 'checked' : ''} ${editable ? '' : 'disabled'} />`;
  return `<div class="ml-row doc-row" data-file="${id}">
    ${check}
    <a class="doc-main" href="${esc(links.doc(f.id, { v: f.version }))}" data-key="open:${id}">
      <span class="ml-filetile ml-filetile--md ml-tone-${tile.tone}" aria-hidden="true">${esc(tile.label)}</span>
      <span class="idx-row__text">
        <span class="ds-text-body-em ds-truncate" title="${name}">${name}</span>
        ${state === 'processing' ? stageBadges(f) : `<span class="ds-text-callout ds-fg-secondary idx-row__meta">${esc(metaLine(f))}</span>`}
      </span>
    </a>
    <span class="idx-row__end">
      ${statusBadge(f)}
      ${action ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-process="${id}" data-key="process:${id}">${action}</button>` : ''}
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-menu="${id}" data-key="menu:${id}" aria-label="Thao tác với ${name}" aria-haspopup="menu">${icon('dots', { size: 16 })}</button>
    </span>
  </div>`;
}

// ---------- Actions ----------
function menuItems(f: DriveFile): MenuItem[] {
  const editable = canWrite && f.my_access === 'edit';
  const items: MenuItem[] = [
    { label: 'Xem chỉ mục và đoạn', href: links.doc(f.id, { v: f.version }) },
    { label: 'Xem trong Tệp', href: links.preview(f.id, { v: f.version }) },
    { label: 'Tải xuống', onSelect: () => download(f) },
  ];
  const uri = f.source_uri;
  if (uri && /^https?:/i.test(uri)) items.push({ label: 'Mở trang web', onSelect: () => window.open(uri, '_blank', 'noopener') });
  if (!editable) return items;
  items.push(
    'divider',
    { label: 'Xử lý lại', disabled: f.search.state === 'processing', onSelect: () => startProcessing(f.id, f.version, f.filename) },
    { label: 'Xử lý lại với tuỳ chọn…', disabled: f.search.state === 'processing', onSelect: () => reprocess([f], true) },
    'divider',
    { label: 'Chuyển vào thùng rác', destructive: true, onSelect: () => trash(f) },
  );
  return items;
}

function download(f: DriveFile): void {
  openSource(f.id, f.version, { download: true, filename: f.filename }).catch((err) => toast(`Không tải xuống được: ${err.message}`, 'err'));
}

async function reprocess(targets: DriveFile[], withOptions: boolean): Promise<void> {
  if (!targets.length) return;
  let config: ProcessConfig | object = {};
  if (withOptions) {
    const chosen = await askReprocessOptions(targets);
    if (!chosen) return;
    config = chosen;
  }
  setSelecting(false);
  for (const f of targets) await startProcessing(f.id, f.version, f.filename, config);
}

async function trash(f: DriveFile): Promise<void> {
  const confirmed = await confirmDialog({
    title: 'Chuyển vào thùng rác?',
    message: `Chuyển “${f.filename}” vào thùng rác? Tệp bị ẩn khỏi Tệp, chỉ mục và tìm kiếm cho đến khi khôi phục.${f.has_translation ? ' Bản dịch tiếng Việt của tệp cũng vào thùng rác.' : ''}`,
    confirmLabel: 'Chuyển vào thùng rác',
    destructive: true,
  });
  if (!confirmed) return;
  try {
    await apiFetch(`/documents/${encodeURIComponent(f.id)}`, { method: 'DELETE' });
  } catch (err) {
    toast(`Không thể xoá: ${(err as Error).message}`, 'err');
    return;
  }
  toast(`Đã chuyển “${f.filename}” vào thùng rác`, 'ok', { action: { label: 'Hoàn tác', onClick: () => restore(f) } });
  refreshSummary();
  await load();
}

async function restore(f: DriveFile): Promise<void> {
  try {
    await apiFetch(`/documents/${encodeURIComponent(f.id)}/restore`, { method: 'POST' });
    toast(`Đã khôi phục “${f.filename}”`, 'ok');
    refreshSummary();
    if (visible) await load();
  } catch (err) {
    toast(`Không khôi phục được: ${(err as Error).message}`, 'err');
  }
}

// ---------- Selection ----------
const selectable = () => [...$('docs-list').querySelectorAll<HTMLInputElement>('[data-select]:not(:disabled)')];

function setSelecting(on: boolean): void {
  selecting = on;
  if (!on) selected.clear();
  renderList();
}

function renderBulk(): void {
  $('idx-select').hidden = !hasEditable();
  $('idx-select').textContent = selecting ? 'Xong' : 'Chọn';
  $('idx-select').setAttribute('aria-pressed', String(selecting));
  $('idx-bulk').hidden = !selecting;
  $('idx-bulk-count').textContent = `Đã chọn ${formatNumber(selected.size)}`;
  $<HTMLButtonElement>('idx-bulk-run').disabled = $<HTMLButtonElement>('idx-bulk-options').disabled = !selected.size;
}

const chosen = () => (files ?? []).filter((f) => selected.has(f.id) && f.search.state !== 'processing');

// ---------- Events ----------
function onListClick(ev: Event): void {
  const target = ev.target as Element;
  const button = target.closest<HTMLButtonElement>('button');
  if (!button) return;
  if (button.hasAttribute('data-retry')) {
    loadError = null;
    render();
    load();
    return;
  }
  if (button.hasAttribute('data-more')) {
    limit += PAGE;
    return renderList();
  }
  if (button.dataset.dismiss) return dismissUpload(Number(button.dataset.dismiss));
  const file = files?.find((f) => f.id === (button.dataset.menu ?? button.dataset.process));
  if (!file) return;
  if (button.dataset.menu) openMenu(button, menuItems(file));
  else {
    button.disabled = true;
    startProcessing(file.id, file.version, file.filename);
  }
}

function initDrop(): void {
  const screen = $('screen-docs');
  const hasFiles = (ev: DragEvent) => editableBanks.length > 0 && Boolean(ev.dataTransfer?.types.includes('Files'));
  screen.addEventListener('dragover', (ev) => {
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    screen.classList.add('is-dragover');
  });
  screen.addEventListener('dragleave', (ev) => {
    if (!screen.contains(ev.relatedTarget as Node)) screen.classList.remove('is-dragover');
  });
  screen.addEventListener('drop', (ev) => {
    screen.classList.remove('is-dragover');
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    if (ev.dataTransfer!.files.length) uploadFiles(Array.from(ev.dataTransfer!.files), startBank());
  });
}

export function init() {
  onRunChange(onRun);
  mountPipelineBar($('idx-pipeline'), 'chiMuc');
  initSources(() => {
    if (visible) load();
  });
  initUploads((reload) => {
    if (!visible) return;
    if (reload) load();
    else renderList();
  });
  initDrop();
  subscribe(() => {
    if (!visible) return;
    renderStats();
    if (getSpace() !== loadedSpace) {
      files = null;
      render();
      load();
    }
  });

  onIdentityChange(() => {
    seq++;
    forget();
    loadError = null;
    if (!visible) return;
    render();
    load();
    loadSources();
  });
  $('btn-pick-files').addEventListener('click', () => openUploadSheet(startBank(), editableBanks));
  $('btn-toggle-web-form').addEventListener('click', () =>
    openWebSheet({ bank: startBank(), banks: editableBanks, onSaved: () => loadSources() }),
  );
  $('docs-list').addEventListener('click', onListClick);
  $('docs-list').addEventListener('change', (ev) => {
    const box = (ev.target as Element).closest<HTMLInputElement>('[data-select]');
    if (!box) return;
    if (box.checked) selected.add(box.dataset.select!);
    else selected.delete(box.dataset.select!);
    renderBulk();
  });
  $input('idx-search').addEventListener('input', () => {
    query = $input('idx-search').value;
    limit = PAGE;
    renderList();
  });
  $select('idx-sort').addEventListener('change', () => renderList());
  $('idx-state-filter').addEventListener('click', (ev) => {
    const chip = (ev.target as Element).closest<HTMLElement>('[data-state]');
    if (!chip) return;
    stateFilter = chip.dataset.state as typeof stateFilter;
    limit = PAGE;
    render();
  });
  for (const chip of document.querySelectorAll<HTMLElement>('[data-docs-source]')) {
    chip.addEventListener('click', () => {
      sourceFilter = chip.dataset.docsSource as typeof sourceFilter;
      limit = PAGE;
      renderList();
    });
  }
  $('idx-select').addEventListener('click', () => setSelecting(!selecting));
  $('idx-bulk-all').addEventListener('click', () => {
    for (const box of selectable()) {
      box.checked = true;
      selected.add(box.dataset.select!);
    }
    renderBulk();
  });
  $('idx-bulk-run').addEventListener('click', () => reprocess(chosen(), false));
  $('idx-bulk-options').addEventListener('click', () => reprocess(chosen(), true));
}

export function show(_route: Route) {
  visible = true;
  if (getSpace() !== loadedSpace) files = null;
  render();
  const shown = ++shows;
  // The sources sit above the list: the saved position only holds once both are there.
  Promise.all([load(), loadSources()]).then(() => {
    if (visible && shown === shows) restoreScroll();
  });
}

export function hide() {
  visible = false;
  seq++;
  stopSources();
  $('screen-docs').classList.remove('is-dragover');
}
