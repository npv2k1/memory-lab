/** Tệp: one space or folder of the team's Drive, with search, filters, upload and the info panel. */
import { ApiError, onIdentityChange } from '../core/api';
import { $, $input, delegate, esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { links, navigate, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { getSpace, refreshSummary, setSpace, subscribe } from '../core/store';
import { driveApi, type DriveFile, type DriveSettings, type Folder, type Kind, type Listing, type ListingRange, type SearchState, type Sharing, type Space } from '../core/types';
import { icon } from '../ui/icons';
import { openMenu } from '../ui/menu';
import { mountPipelineBar } from '../ui/pipelineBar';
import { createSegmented } from '../ui/segmented';
import { rangeDialog, rangeLabel } from './driveRange';
import { emptyState, errorState } from '../ui/states';
import { createSwitch } from '../ui/switch';
import { toast } from '../ui/toast';
import { emptyTrash, fileMenu, folderMenu, newFolder, share, type ActionContext } from './driveActions';
import { createThumbs } from './driveThumbs';
import { createUploader, picked, readDrop, type Dropped, type UploadTarget } from './driveUpload';
import {
  KINDS, NEAR_QUOTA, SORTS, STATE_FILTERS,
  avatar, crumbsHtml, emptyFolderHtml, fold, foldersHtml, gridHtml, initials, neutralAvatar, panelHtml, skeletonHtml, sortFiles, tableHtml, usageHtml,
  type Sort, type SortKey,
} from './driveView';

const VIEW_KEY = 'mlab_drive_view';
const POLL_MS = 2000;
/** What the server indexes, to start a sentence. */
const indexedKinds = () => (data?.settings.swift_ml ? 'Tài liệu, ảnh' : 'Tài liệu');
const hint = () => `${indexedKinds()} và mã nguồn đi tiếp vào Chỉ mục; các tệp khác chỉ lưu trữ, vẫn xem trước và tải về được.`;
const subtitle = () => `Drive của nhóm, nhận mọi loại tệp. ${indexedKinds()} và mã nguồn được đưa vào chỉ mục để hỏi có trích dẫn.`;
const phone = window.matchMedia('(max-width: 719.98px)');

type View = 'list' | 'grid';
type Data = { listing: Listing; spaces: Space[]; settings: DriveSettings; allFolders: Folder[] };

let folderId: string | null = null;
let data: Data | null = null;
let visible = false;
let query = '';
let kind: Kind | '' = '';
let status: SearchState | '' = '';
let range: ListingRange = {}; // by the dates and amounts read from each file; the server applies it
let sort: Sort = { key: 'modified', desc: true };
let view: View = localStorage.getItem(VIEW_KEY) === 'grid' ? 'grid' : 'list';
let largest = false;
let selected: string | null = null;
let tileClick: { id: string; at: number } | null = null;

let seq = 0;
let pollTimer = 0;
let searchTimer = 0;
let changeTimer = 0;
let dragTimer = 0;
let processing = false;
let pollFailed = false;
/** Sharing of the current place and of selected files, by "type/id". A string is why it could not be loaded. */
const sharings = new Map<string, Sharing | string | null>();
/** Last HTML written into each container: unchanged parts keep their nodes, focus and animation. */
const written = new Map<string, string>();
const thumbs = createThumbs(() => [$('drive-body'), $('drive-panel')]);
let versionTarget: DriveFile | null = null;
/** Counts connection changes: answers asked for by an earlier one are dropped. */
let identity = 0;
/** What the next drawing of this visit still owes: focus after opening a folder, the saved scroll. */
let focusOnArrival = false;
let scrollOnArrival = false;
/** A row about to go, and the rows that may take the focus then: those after it, else before it. */
let leavingRow: { id: string; next: string[] } | null = null;
let uploader: ReturnType<typeof createUploader>;
let sourceSwitch: ReturnType<typeof createSwitch>;

const bank = () => getSpace() ?? 'default';
const ranged = () => Object.keys(range).length > 0;
const filtered = () => Boolean(query || kind || status || ranged());

function canWrite(): boolean {
  if (!data || data.settings.my_role === 'viewer') return false;
  return (data.listing.folder ?? data.listing.space).my_access === 'edit';
}

/** Where the listing is, as a sharing target. */
function placeTarget(): { type: 'folders' | 'spaces'; id: string } {
  const { folder, space } = data!.listing;
  return folder ? { type: 'folders', id: folder.id } : { type: 'spaces', id: space.bank_id };
}

function context(): ActionContext {
  return {
    spaceName: data!.listing.space.name,
    changed,
    pickVersion: (file) => {
      versionTarget = file;
      const input = $input('drive-version-input');
      input.accept = file.extension ? `.${file.extension}` : '';
      input.click();
    },
    info: (id) => select(id),
    leaving,
  };
}

// ---------- Focus ----------
const rowKeys = () => [...$('drive-body').querySelectorAll<HTMLElement>('a[data-fk]')].map((a) => a.dataset.fk!);
const inBody = (key: string) => $('drive-body').querySelector<HTMLElement>(`[data-fk="${CSS.escape(key)}"]`);
const focusLost = () => !document.activeElement || document.activeElement === document.body;

/** The title of the place. The grid has none: there the first thing in it, else the list itself. */
function focusPlace() {
  const title = $('drive-title');
  const target = title.offsetParent
    ? title
    : ($('drive-body').querySelector<HTMLElement>('a[data-fk], button') ?? $('drive-view-slot').querySelector<HTMLElement>('[aria-checked="true"]'));
  target?.focus({ preventScroll: true });
}

function leaving(id: string) {
  const keys = rowKeys();
  const at = keys.findIndex((key) => key.endsWith(`:${id}`));
  if (at >= 0) leavingRow = { id, next: [...keys.slice(at + 1), ...keys.slice(0, at).reverse()] };
}

/** Once the row has gone from the drawing, its neighbour takes the focus it held. */
function refocus() {
  if (!leavingRow || rowKeys().some((key) => key.endsWith(`:${leavingRow!.id}`))) return;
  const { next } = leavingRow;
  leavingRow = null;
  if (!focusLost()) return; // the user is somewhere else by now
  const neighbour = next.map(inBody).find(Boolean);
  if (neighbour) neighbour.focus();
  else focusPlace();
}

/** The place of this visit is drawn (or cannot be). */
function arrived() {
  if (focusOnArrival) {
    focusOnArrival = false;
    if (focusLost() || document.activeElement!.closest('#drive-body, #drive-crumbs, #drive-bar-crumbs')) focusPlace();
  }
  if (scrollOnArrival) {
    scrollOnArrival = false;
    restoreScroll();
  }
}

/** Something changed on the server. */
function changed() {
  sharings.clear();
  refreshSummary();
  if (visible) load({ silent: true });
}

/** For the upload queue: a large drop reports every file, so reloads are gathered. */
function changedSoon() {
  changeTimer ||= window.setTimeout(() => {
    changeTimer = 0;
    changed();
  }, 300);
}

// ---------- Loading ----------
function write(id: string, html: string): boolean {
  if (written.get(id) === html) return false;
  written.set(id, html);
  const root = $(id);
  const focused = (document.activeElement as HTMLElement | null)?.closest<HTMLElement>('[data-fk]');
  const key = focused && root.contains(focused) ? focused.dataset.fk! : '';
  root.innerHTML = html;
  if (id === 'drive-body' || id === 'drive-panel') thumbs.sync(); // boxes came or went
  if (key) root.querySelector<HTMLElement>(`[data-fk="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
  return true;
}

/** Drop the listing and everything drawn from it. */
function clearPlace(body: string) {
  data = null;
  write('drive-body', body);
  write('drive-panel', '');
  write('drive-alert', '');
  $('drive-panel').hidden = true;
  $('screen-drive').classList.remove('has-panel');
  $('drive-content-search').hidden = true;
}

const showSkeleton = () => clearPlace(skeletonHtml());

/** `silent` keeps what is on screen until the answer is there. */
async function load({ silent = false } = {}) {
  const request = ++seq;
  window.clearTimeout(pollTimer);
  if (!silent || !data) showSkeleton();
  const place = folderId ? { folder_id: folderId } : { bank_id: bank() };
  let next: Data;
  try {
    const [listing, spaces, settings] = await Promise.all([
      driveApi.listing({ ...place, ...range, q: query, recursive: Boolean(query) || ranged() || largest }),
      driveApi.spaces(),
      data?.settings ?? driveApi.settings(),
    ]);
    const allFolders = query ? await driveApi.folders(listing.space.bank_id) : [];
    next = { listing, spaces, settings, allFolders };
  } catch (err) {
    if (request !== seq) return;
    return loadFailed(err, silent);
  }
  if (request !== seq) return;
  pollFailed = false;
  data = next;
  // A folder link may lead into another space: the rest of the app follows.
  if (folderId && next.listing.space.bank_id !== bank()) setSpace(next.listing.space.bank_id);
  render();
  arrived();
  loadPlaceSharing();
  schedulePoll();
}

function loadFailed(err: unknown, silent: boolean) {
  // Refused: what is on screen may belong to someone else by now, so it does not stay.
  const refused = err instanceof ApiError && (err.status === 401 || err.status === 403);
  if (silent && data && !refused) {
    if (!pollFailed) toast(`Không cập nhật được danh sách: ${(err as Error).message}`, 'err');
    pollFailed = true;
    pollTimer = window.setTimeout(() => load({ silent: true }), POLL_MS * 3);
    return;
  }
  sharings.clear();
  resetHead();
  const missing = folderId && err instanceof ApiError && err.status === 404;
  clearPlace(
    missing
      ? emptyState({ title: 'Không tìm thấy thư mục', description: 'Thư mục đã bị xoá hoặc bạn không có quyền xem.', iconName: 'folder', action: { label: 'Về Tệp', href: links.drive() } })
      : errorState('Không tải được danh sách tệp', err, { retry: true }),
  );
  arrived();
}

/** These act on a listing; without one, filters and view switches are hidden too. */
function enableHead(on: boolean) {
  for (const id of ['drive-search', 'drive-share', 'drive-sort']) $<HTMLButtonElement>(id).disabled = !on;
  $('screen-drive').classList.toggle('no-listing', !on);
}

/** Nothing is known about the place: the title and actions of the previous one must not stay. */
function resetHead() {
  for (const id of ['drive-crumbs', 'drive-bar-crumbs']) write(id, '');
  $('drive-title').textContent = 'Tệp';
  $('drive-title').title = '';
  $('drive-subtitle').textContent = '';
  for (const id of ['drive-space', 'drive-source', 'drive-members']) $(id).hidden = true;
  for (const id of ['drive-upload', 'drive-new-folder']) $<HTMLButtonElement>(id).disabled = true;
  enableHead(false);
}

/** Endpoint, tenant or key changed: nothing read or queued for the previous one may stay. */
function forget() {
  identity++;
  seq++;
  for (const timer of [pollTimer, searchTimer, changeTimer]) window.clearTimeout(timer);
  changeTimer = 0;
  uploader.reset();
  sharings.clear();
  processing = pollFailed = largest = false;
  query = kind = status = '';
  range = {};
  selected = null;
  versionTarget = leavingRow = null;
  $input('drive-search').value = '';
  showSkeleton();
  resetHead();
  if (visible) load();
}

function schedulePoll() {
  const running = data!.listing.files.some((file) => file.search.state === 'processing');
  if (processing && !running) refreshSummary(); // the chunk and entity counts changed
  processing = running;
  if (!running) return;
  pollTimer = window.setTimeout(function tick() {
    if (document.hidden) pollTimer = window.setTimeout(tick, POLL_MS);
    else load({ silent: true });
  }, POLL_MS);
}

async function loadSharing(type: 'files' | 'folders' | 'spaces', id: string, then: () => void) {
  const key = `${type}/${id}`;
  if (sharings.has(key)) return then();
  sharings.set(key, null);
  const asked = identity;
  let answer: Sharing | string;
  try {
    answer = await driveApi.sharing(type, id);
  } catch (err) {
    answer = (err as Error).message;
  }
  if (asked !== identity) return;
  sharings.set(key, answer);
  if (visible && data) then();
}

function loadPlaceSharing() {
  const { type, id } = placeTarget();
  loadSharing(type, id, renderMembers);
}

// ---------- Rendering ----------
function render() {
  if (!data) return;
  const { listing, spaces } = data;
  const { space, folder } = listing;
  const root = $('screen-drive');
  root.dataset.view = view;
  root.classList.toggle('in-folder', Boolean(folder));
  // The grid has no title block: the view switch moves to the top bar, the rest next to the filters.
  const grid = view === 'grid';
  $(grid ? 'drive-grid-view' : 'drive-head-view').prepend($('drive-view-controls'));
  $(grid ? 'drive-bar-view' : 'drive-head-view').append($('drive-view-slot'));

  write(
    'drive-space',
    `<span class="ml-drive__space-mark" aria-hidden="true">${esc(initials(space.name))}</span><span class="ds-truncate" title="${esc(space.name)}">Không gian ${esc(space.name)}</span>${icon('chevronDown', { size: 10 })}`,
  );
  $('drive-space').hidden = !spaces.length;
  write('drive-crumbs', crumbsHtml(space, folder, { withRoot: true }));
  write('drive-bar-crumbs', crumbsHtml(space, folder));
  const title = $('drive-title');
  title.textContent = folder ? folder.name : 'Tệp';
  title.title = folder ? folder.name : '';
  $('drive-subtitle').textContent = folder
    ? `${formatNumber(folder.file_count)} tệp, kể cả thư mục con${folder.shared_with ? ` · chia sẻ với ${formatNumber(folder.shared_with)} người` : ''}`
    : subtitle();

  const writable = canWrite();
  for (const id of ['drive-upload', 'drive-new-folder']) {
    const button = $<HTMLButtonElement>(id);
    button.disabled = !writable;
    button.title = writable ? '' : 'Bạn chỉ có quyền xem';
  }
  enableHead(true);
  $('drive-source').hidden = false;
  sourceSwitch.set((folder ?? space).index_enabled);
  (sourceSwitch.el as HTMLButtonElement).disabled = !writable;
  $('drive-source').title = `${indexedKinds()} và mã nguồn trong ${folder ? 'thư mục' : 'không gian'} này được dùng cho tìm kiếm và trả lời`;
  const current = SORTS.find((item) => item.key === sort.key)!;
  write('drive-sort', `Sắp xếp: ${esc(current.label)} ${icon('chevronDown', { size: 10 })}`);

  renderFilters();
  renderBody();
  renderMembers();
  renderPanel();
  renderContentSearch();
  refocus();
}

function renderFilters() {
  const chip = (value: Kind | '', label: string) =>
    `<button type="button" class="ml-pill-btn" data-kind="${value}" data-fk="kind:${value}" aria-pressed="${kind === value}">${label}</button>`;
  const state = STATE_FILTERS.find((item) => item.value === status);
  write(
    'drive-filters',
    chip('', 'Tất cả') +
      KINDS.map((item) => chip(item.value, item.label)).join('') +
      `<button type="button" class="ml-pill-btn ml-drive__state${state ? ' is-on' : ''}" data-state-filter data-fk="state-filter" aria-haspopup="menu">Tìm kiếm: ${state ? state.label : 'Tất cả'} ${icon('chevronDown', { size: 10 })}</button>` +
      (data!.settings.swift_ml || ranged()
        ? `<button type="button" class="ml-pill-btn ml-drive__state${ranged() ? ' is-on' : ''}" data-range-filter data-fk="range-filter" aria-haspopup="dialog">${esc(rangeLabel(range))}</button>`
        : ''),
  );
}

function shownFiles(): DriveFile[] {
  const files = data!.listing.files.filter((f) => (!kind || f.kind === kind) && (!status || f.search.state === status));
  return sortFiles(files, largest ? { key: 'size', desc: true } : sort);
}

function shownFolders(): Folder[] {
  if (status || largest || ranged()) return []; // a folder has no dates or amounts of its own
  const wanted = fold(query);
  const current = data!.listing.folder?.id;
  const folders = query
    ? data!.allFolders.filter((f) => fold(f.name).includes(wanted) && (!current || f.path.some((step) => step.id === current)))
    : data!.listing.folders;
  return kind ? folders.filter((f) => f.kinds[kind as Kind]) : folders;
}

function filesHtml(files: DriveFile[]): string {
  const label = largest ? 'Tệp lớn nhất' : `Tệp · ${formatNumber(files.length)}`;
  const note = largest
    ? '<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-largest-close data-fk="largest-close">Đóng danh sách tệp lớn nhất</button>'
    : `<span class="ds-text-callout ds-fg-secondary">${hint()}</span>`;
  return `<section class="ml-drive__section" aria-labelledby="drive-files-label">
    <div class="ml-drive__section-head"><h2 class="ml-section-label" id="drive-files-label">${label}</h2>${note}</div>
    ${view === 'grid' ? gridHtml(files) : tableHtml(files, largest ? { key: 'size', desc: true } : sort, Boolean(query) || ranged() || largest)}
  </section>`;
}

function renderBody() {
  const { listing } = data!;
  const { space, folder, usage } = listing;
  const files = shownFiles();
  const folders = shownFolders();
  const parts: string[] = [];
  if (folders.length) parts.push(foldersHtml(folders));
  if (files.length) parts.push(filesHtml(files));
  else if (filtered()) {
    if (!folders.length || status) {
      parts.push(`<div class="ds-empty">
        <span class="ds-empty__icon">${icon('searchOff', { size: 24 })}</span>
        <div class="ds-empty__title">Không có tệp nào khớp</div>
        <p class="ds-empty__desc">Thử từ khoá khác hoặc bỏ bộ lọc.</p>
        <button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-clear data-fk="clear">Bỏ bộ lọc</button>
      </div>`);
    }
  } else parts.push(emptyFolderHtml(folder?.name ?? space.name, space, (folder ?? space).index_enabled, canWrite()));

  const near = Boolean(usage.limit_bytes) && usage.bytes / usage.limit_bytes! >= NEAR_QUOTA;
  write('drive-alert', near ? usageHtml(usage) : '');
  if (!near) parts.push(usageHtml(usage));
  if (write('drive-body', parts.join(''))) markSelected();
}

function renderMembers() {
  if (!data) return;
  const { type, id } = placeTarget();
  const sharing = sharings.get(`${type}/${id}`);
  const group = $('drive-members');
  // Without the answer there is nothing true to show; "Chia sẻ" reports the reason.
  if (!sharing || typeof sharing === 'string') {
    group.hidden = true;
    return;
  }
  const people = sharing.people.length ? sharing.people : sharing.owner ? [sharing.owner] : [];
  const count = sharing.effective.everyone === 'none' ? people.length : sharing.member_count;
  const shown = (people.length ? people : [data.settings.me]).slice(0, 3);
  const rest = count - shown.length;
  group.hidden = false;
  group.setAttribute('aria-label', `${formatNumber(Math.max(count, shown.length))} người có quyền`);
  group.title = sharing.effective.everyone === 'none' ? shown.map((p) => p.name).join(', ') : 'Mọi thành viên trong nhóm';
  write('drive-members', shown.map(avatar).join('') + (rest > 0 ? neutralAvatar(`+${rest}`) : ''));
}

const selectedFile = () => data?.listing.files.find((file) => file.id === selected);

function renderPanel() {
  const panel = $('drive-panel');
  const file = selectedFile();
  panel.hidden = !file;
  $('screen-drive').classList.toggle('has-panel', Boolean(file));
  const key = `files/${file?.id}`;
  write('drive-panel', file ? panelHtml(file, data!.listing.space, sharings.get(key) ?? null) : '');
  if (!file) return;
  if (!sharings.has(key)) loadSharing('files', file.id, renderPanel);
}

function renderContentSearch() {
  const link = $<HTMLAnchorElement>('drive-content-search');
  link.hidden = !query;
  link.href = links.ask({ q: query, phamVi: 'tep', bank: data!.listing.space.bank_id });
  link.textContent = `Tìm “${query}” trong nội dung tài liệu →`;
}

function markSelected() {
  for (const element of $('drive-body').querySelectorAll<HTMLElement>('[data-file]')) {
    const on = element.dataset.file === selected;
    element.classList.toggle('is-selected', on);
    if (on) element.setAttribute('aria-current', 'true');
    else element.removeAttribute('aria-current');
  }
}

function select(id: string | null) {
  selected = id;
  // Kept with the history entry, so Back and reload come back to the same row.
  history.replaceState({ ...history.state, driveRow: id }, '');
  markSelected();
  renderPanel();
}

/** Closing the panel hands the focus back to the row it described. */
function closePanel() {
  const id = selected;
  const held = focusLost() || $('drive-panel').contains(document.activeElement);
  select(null);
  if (id && held) inBody(`file:${id}`)?.focus();
}

// ---------- Upload ----------
function target(): UploadTarget | null {
  if (!data) return null;
  const { space, folder } = data.listing;
  return { bankId: space.bank_id, folderId: folder?.id ?? null, name: folder?.name ?? space.name };
}

function upload(dropped: Dropped, to: UploadTarget | null) {
  if (!to || !canWrite()) return toast('Không tải lên được vào đây', 'err');
  uploader.add(dropped, to);
}

const hasFiles = (ev: DragEvent) => Boolean(ev.dataTransfer?.types.includes('Files'));

function hideDrop() {
  window.clearTimeout(dragTimer);
  $('drive-drop').hidden = true;
}

function onDragOver(ev: DragEvent) {
  if (!hasFiles(ev)) return;
  ev.preventDefault(); // also outside the drop target, or the browser opens the file
  const to = !document.querySelector('dialog[open]') && canWrite() ? target() : null;
  ev.dataTransfer!.dropEffect = to ? 'copy' : 'none';
  if (!to) return hideDrop();
  $('drive-drop-text').textContent = `Thả để tải lên vào “${to.name}”`;
  $('drive-drop').hidden = false;
  window.clearTimeout(dragTimer);
  dragTimer = window.setTimeout(hideDrop, 200); // dragover repeats while the pointer is over the window
}

async function onDrop(ev: DragEvent) {
  if (!hasFiles(ev)) return;
  ev.preventDefault();
  hideDrop();
  if (document.querySelector('dialog[open]')) return;
  const to = target();
  const reading = readDrop(ev.dataTransfer!); // before any await
  try {
    upload(await reading, to);
  } catch (err) {
    toast(`Không đọc được thư mục đã thả: ${(err as Error).message}`, 'err');
  }
}

// ---------- Events ----------
/** On the window: a mouse click on a row leaves the focus on the page itself. */
function onEscape(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && !ev.defaultPrevented && selected && !document.querySelector('dialog[open], .ds-menu__panel')) closePanel();
}

function clearFilters() {
  query = '';
  kind = '';
  status = '';
  range = {};
  $input('drive-search').value = '';
  load();
}

function onFileClick(element: HTMLElement, event: MouseEvent) {
  const on = event.target as Element;
  if (on.closest('button')) return;
  const id = element.dataset.file!;
  const link = on.closest('a');
  if (view === 'list') {
    if (!link) select(selected === id ? null : id);
    return;
  }
  // Grid: a click shows the information, a double click or Enter opens. Small screens open at once.
  if (!link || event.detail === 0 || event.metaKey || event.ctrlKey || event.shiftKey || phone.matches) return;
  event.preventDefault();
  tileClick = { id, at: event.timeStamp };
  select(id);
}

// The first click opens the panel, which reflows the grid: the second click of a double click can
// land on something else, so it is caught before it gets there.
function onSecondClick(ev: MouseEvent) {
  if (ev.detail !== 2 || !tileClick || ev.timeStamp - tileClick.at > 500) return;
  ev.preventDefault();
  ev.stopPropagation();
  navigate(links.preview(tileClick.id));
  tileClick = null;
}

function openFileMenu(button: HTMLElement, at?: { x: number; y: number }) {
  const id = button.closest<HTMLElement>('[data-file]')!.dataset.file;
  const file = data?.listing.files.find((f) => f.id === id);
  if (file) fileMenu(button, file, context(), at);
}

function openFolderMenu(button: HTMLElement, at?: { x: number; y: number }) {
  const id = button.closest<HTMLElement>('[data-folder]')!.dataset.folder;
  const folder = [...(data?.listing.folders ?? []), ...(data?.allFolders ?? [])].find((f) => f.id === id);
  if (folder) folderMenu(button, folder, context(), at);
}

function bindEvents() {
  const root = $('screen-drive');
  const fileInput = $input('drive-file-input');

  $('drive-space').addEventListener('click', (ev) => {
    if (!data) return;
    openMenu(
      ev.currentTarget as HTMLElement,
      data.spaces.map((space) => ({
        label: `${space.bank_id === data!.listing.space.bank_id ? '✓ ' : ''}${space.name} · ${formatNumber(space.file_count)} tệp`,
        onSelect: () => {
          setSpace(space.bank_id);
          navigate(links.drive());
        },
      })),
    );
  });
  $input('drive-search').addEventListener('input', (ev) => {
    window.clearTimeout(searchTimer);
    const value = (ev.target as HTMLInputElement).value.trim();
    searchTimer = window.setTimeout(() => {
      if (value === query) return;
      query = value;
      largest = false;
      load({ silent: true });
    }, 250);
  });
  $('drive-share').addEventListener('click', () => {
    if (!data) return;
    const { type, id } = placeTarget();
    share(type, id, context());
  });
  $('drive-new-folder').addEventListener('click', () => {
    if (data) newFolder(data.listing.space.bank_id, data.listing.folder?.id ?? null, context());
  });
  $('drive-upload').addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    upload(picked(fileInput.files!), target());
    fileInput.value = '';
  });
  const versionInput = $input('drive-version-input');
  versionInput.addEventListener('change', () => {
    const file = versionInput.files![0];
    if (file && versionTarget) uploader.addVersion(file, versionTarget);
    versionInput.value = '';
  });
  $('drive-sort').addEventListener('click', (ev) => {
    openMenu(
      ev.currentTarget as HTMLElement,
      SORTS.map((item) => ({
        label: `${item.key === sort.key ? '✓ ' : ''}${item.label}`,
        onSelect: () => {
          sort = { key: item.key, desc: item.desc };
          render();
        },
      })),
    );
  });

  delegate(root, 'click', '[data-kind]', (button) => {
    kind = button.dataset.kind as Kind | '';
    render();
  });
  delegate(root, 'click', '[data-state-filter]', (button) => {
    const choose = (value: SearchState | '', label: string) => ({
      label: `${status === value ? '✓ ' : ''}${label}`,
      onSelect: () => {
        status = value;
        render();
      },
    });
    openMenu(button, [choose('', 'Tất cả'), ...STATE_FILTERS.map((item) => choose(item.value, item.label))]);
  });
  delegate(root, 'click', '[data-range-filter]', async () => {
    const next = await rangeDialog(range);
    if (!next) return;
    range = next;
    load({ silent: true });
  });
  delegate(root, 'click', '[data-sort]', (button) => {
    const key = button.dataset.sort as SortKey;
    const first = SORTS.find((item) => item.key === key)!.desc;
    sort = { key, desc: sort.key === key ? !sort.desc : first };
    largest = false;
    render();
  });
  delegate(root, 'click', '[data-clear]', clearFilters);
  delegate(root, 'click', '[data-retry]', () => load());
  delegate(root, 'click', '[data-empty-upload]', () => fileInput.click());
  delegate(root, 'click', '[data-empty-share]', () => $('drive-share').click());
  delegate(root, 'click', '[data-empty-trash]', () => emptyTrash(context()));
  delegate(root, 'click', '[data-largest]', () => {
    largest = true;
    query = '';
    kind = '';
    status = '';
    range = {};
    $input('drive-search').value = '';
    // The largest files of the whole space: leave the folder first.
    if (!folderId) return void load();
    navigate(links.drive());
    largest = true;
    load();
  });
  delegate(root, 'click', '[data-largest-close]', () => {
    largest = false;
    load();
  });

  delegate(root, 'click', '[data-file-more]', (button) => openFileMenu(button));
  delegate(root, 'click', '[data-folder-more]', (button) => openFolderMenu(button));
  delegate($('drive-body'), 'click', '[data-file]', onFileClick);
  root.addEventListener('click', onSecondClick, true);
  delegate($('drive-body'), 'contextmenu', '[data-file]', (element, ev) => {
    ev.preventDefault();
    openFileMenu(element.querySelector<HTMLElement>('[data-file-more]')!, { x: ev.clientX, y: ev.clientY });
  });
  delegate($('drive-body'), 'contextmenu', '[data-folder]', (element, ev) => {
    ev.preventDefault();
    openFolderMenu(element.querySelector<HTMLElement>('[data-folder-more]')!, { x: ev.clientX, y: ev.clientY });
  });
  delegate(root, 'click', '[data-panel-close]', closePanel);
  delegate(root, 'click', '[data-panel-share]', () => share('files', selected!, context()));
}

/** The long hint is cut in a narrow field (info panel open): say less there. */
function fitSearchHint() {
  const input = $input('drive-search');
  const long = input.placeholder;
  const pen = document.createElement('canvas').getContext('2d')!;
  new ResizeObserver(() => {
    if (!input.offsetWidth) return; // hidden
    const style = getComputedStyle(input);
    pen.font = style.font;
    const room = input.offsetWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 4;
    input.placeholder = pen.measureText(long).width > room ? 'Tìm tệp' : long;
  }).observe(input);
}

export function init() {
  fitSearchHint();
  mountPipelineBar($('drive-pipeline'), 'tep');
  const segmented = createSegmented<View>({
    label: 'Kiểu xem',
    value: view,
    options: [
      { value: 'list', label: 'Danh sách', icon: icon('list', { size: 14 }) },
      { value: 'grid', label: 'Lưới', icon: icon('grid', { size: 14 }) },
    ],
    onChange: (value) => {
      view = value;
      localStorage.setItem(VIEW_KEY, value);
      render();
      segmented.el.querySelector<HTMLElement>('[aria-checked="true"]')!.focus(); // the control moved
    },
  });
  $('drive-view-slot').append(segmented.el);
  sourceSwitch = createSwitch({
    label: 'Dùng làm nguồn cho tìm kiếm và trả lời',
    checked: true,
    onChange: async (on) => {
      const { folder, space } = data!.listing;
      try {
        if (folder) await driveApi.updateFolder(folder.id, { index_enabled: on });
        else await driveApi.updateSpace(space.bank_id, { index_enabled: on });
        toast(on ? 'Đã bật dùng làm nguồn' : 'Đã tắt: tệp vẫn xem được nhưng không vào tìm kiếm', 'ok');
      } catch (err) {
        sourceSwitch.set(!on);
        toast(`Không đổi được: ${(err as Error).message}`, 'err');
      }
      changed();
    },
  });
  $('drive-source').append(sourceSwitch.el);
  uploader = createUploader({ maxBytes: () => data?.settings.max_upload_bytes ?? 0, changed: changedSoon });
  bindEvents();
  onIdentityChange(forget);
  subscribe(() => {
    if (visible && data && !folderId && data.listing.space.bank_id !== bank()) load();
  });
}

export function show(route: Route) {
  const next = route.folderId ?? null;
  if (!visible) {
    window.addEventListener('dragover', onDragOver);
    window.addEventListener('drop', onDrop);
    window.addEventListener('keydown', onEscape);
  }
  visible = true;
  const moved = next !== folderId;
  // A folder or breadcrumb link is about to be redrawn away under the focus.
  focusOnArrival = moved && Boolean(document.activeElement?.closest('#drive-body, #drive-crumbs, #drive-bar-crumbs'));
  scrollOnArrival = true;
  leavingRow = null;
  const row: string | null = history.state?.driveRow ?? null;
  if (moved) {
    folderId = next;
    query = '';
    kind = '';
    status = '';
    range = {};
    selected = null;
    largest = false;
    $input('drive-search').value = '';
  }
  selected = row ?? selected;
  sharings.clear();
  // A listing of this very place is still drawn: the scroll can go back before the reload answers.
  if (!moved && data && (folderId || data.listing.space.bank_id === bank())) {
    markSelected();
    renderPanel();
    arrived();
  }
  // Coming back to the same place keeps it on screen while it reloads.
  load({ silent: !moved });
}

export function hide() {
  visible = false;
  seq++;
  window.clearTimeout(pollTimer);
  window.clearTimeout(searchTimer);
  hideDrop();
  thumbs.release();
  // What was drawn with the released pictures is drawn again on the next visit.
  written.delete('drive-body');
  written.delete('drive-panel');
  window.removeEventListener('dragover', onDragOver);
  window.removeEventListener('drop', onDrop);
  window.removeEventListener('keydown', onEscape);
}
