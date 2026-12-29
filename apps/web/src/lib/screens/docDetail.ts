/** One document of the index: #/chi-muc/{docId}?v=&doan= */
import { apiFetch, ApiError, onIdentityChange, sourceHref } from '../core/api';
import { $, esc } from '../core/dom';
import { splitTags } from '../core/format';
import { links, navigate, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { isDevMode, refreshSummary, subscribe } from '../core/store';
import { driveApi, type DriveFileDetail, type SearchState } from '../core/types';
import { askReprocessOptions } from '../reprocess';
import { onRunChange, startProcessing, trackRun, type RunChange } from '../runs';
import { confirmDialog, dialogButton, openDialog } from '../ui/dialog';
import { fileTile } from '../ui/fileTile';
import { openMenu, type MenuItem } from '../ui/menu';
import { emptyState, errorState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import * as view from './docDetailView';

type Loaded = {
  file: DriveFileDetail;
  detail: view.Detail;
  enriched: view.Enriched | null;
  enrichedError: string;
  canEdit: boolean;
  images: boolean; // the server reads images and scans
};

let current: Loaded | null = null;
let wanted: { id: string; version: string; chunk: string | null } | null = null;
let seq = 0;
const allRelations = { stated: false, shared: false };

const id = encodeURIComponent;

// ---------- Loading ----------
async function fetchDocument(docId: string, version: string): Promise<Loaded> {
  const [file, settings] = await Promise.all([driveApi.file(docId), driveApi.settings()]);
  const detail = await apiFetch<view.Detail>(`/documents/${id(docId)}/versions/${id(version || file.version)}/detail`);
  const run = detail.latest_run;
  let enriched: view.Enriched | null = null;
  let enrichedError = '';
  if (run?.status === 'completed' && run.stages?.enrich !== 'skipped') {
    try {
      enriched = await apiFetch<view.Enriched>(`/runs/${id(run.pipeline_run_id)}/enriched`);
    } catch (err) {
      enrichedError = (err as Error).message;
    }
  }
  return { file, detail, enriched, enrichedError, canEdit: file.my_access === 'edit' && settings.my_role !== 'viewer', images: Boolean(settings.swift_ml) };
}

/** `keep` refreshes what is on screen without the skeleton, after a change or a finished run. */
async function load(keep = false): Promise<void> {
  const target = wanted;
  if (!target) return;
  const mine = ++seq;
  if (!keep) {
    current = null;
    $('dd-body').hidden = true;
    $('dd-crumbs').innerHTML = `<a href="${links.drive()}">Tệp</a>`;
    $('dd-state').innerHTML = skeleton(4);
  }
  try {
    const loaded = await fetchDocument(target.id, target.version);
    if (mine !== seq) return;
    current = loaded;
  } catch (err) {
    if (mine !== seq) return;
    const refused = err instanceof ApiError && (err.status === 401 || err.status === 403);
    if (keep && current && !refused) toast(`Không tải lại được: ${(err as Error).message}`, 'err');
    else showFailure(err);
    return;
  }
  render();
  const run = current.detail.latest_run;
  if (run?.status === 'processing') trackRun(run.pipeline_run_id, current.detail.document.id, current.detail.document.version);
  if (keep) return;
  if (target.chunk !== null) showChunk(target.chunk, false);
  restoreScroll(); // coming back: the place the reader left wins over ?doan
}

function showFailure(err: unknown): void {
  current = null;
  $('dd-body').hidden = true;
  const missing = err instanceof ApiError && err.status === 404;
  $('dd-state').innerHTML = missing
    ? emptyState({
        title: 'Không tìm thấy tài liệu',
        description: 'Tài liệu đã bị xoá, nằm trong thùng rác, hoặc bạn không có quyền xem.',
        iconName: 'searchOff',
        action: { label: 'Về Chỉ mục & metadata', href: links.index() },
      })
    : errorState('Không thể mở tài liệu', err, { retry: true });
}

// ---------- Rendering ----------
function shownState({ file, detail }: Loaded): SearchState {
  const run = detail.latest_run;
  if (run?.status === 'processing') return 'processing';
  if (detail.document.version === file.version) return file.search.state;
  if (run?.status === 'completed') return 'searchable';
  return run?.status === 'failed' ? 'failed' : 'not_indexed';
}

function render(): void {
  if (!current) return;
  const { file, detail, enriched, canEdit } = current;
  const doc = detail.document;
  $('dd-state').innerHTML = '';
  $('dd-body').hidden = false;
  $('dd-crumbs').innerHTML = view.crumbs(file);
  $('dd-tile').innerHTML = fileTile(doc.extension, 'md');
  $('doc-detail-title').textContent = doc.filename;
  $('doc-detail-title').title = doc.filename;

  const download = $<HTMLAnchorElement>('doc-detail-download');
  download.href = sourceHref(doc.id, doc.version, true);
  download.download = doc.filename;
  $('doc-detail-links').innerHTML = originalLinks(doc);

  renderProgress();
  $('doc-detail-toc').innerHTML = view.toc(detail);
  $('doc-detail-topics').innerHTML = view.topics(detail);
  $('doc-detail-entities').innerHTML = view.entities(detail, enriched);
  renderRelations();
  $('dd-versions-section').hidden = file.versions.length < 2;
  $('doc-detail-versions').innerHTML = view.versions(file, doc.version);

  $('doc-detail-dev-bar').hidden = !isDevMode();
  const run = detail.latest_run;
  $('doc-detail-dev-meta').textContent = `doc:${doc.id.slice(0, 10)} · sha:${doc.content_hash.slice(0, 10)}${run ? ` · run:${run.pipeline_run_id.slice(0, 12)}` : ''}`;

  $('doc-detail-chunks').innerHTML = detail.chunks.length
    ? view.chunks(detail)
    : emptyState({
        title: 'Tài liệu chưa có đoạn văn nào',
        description: emptyReason(shownState(current), canEdit, current.images),
        iconName: 'list',
      });
}

function emptyReason(state: SearchState, canEdit: boolean, images: boolean): string {
  if (state === 'storage_only') {
    const readable = images ? 'PDF, DOCX, Markdown, text, HTML, mã nguồn và ảnh' : 'PDF, DOCX, Markdown, text, HTML và mã nguồn';
    return `Tệp này chỉ được lưu trữ: chỉ ${readable} trong giới hạn dung lượng được đọc.`;
  }
  if (state === 'processing') return 'Đang đọc và tách đoạn. Nội dung hiện ra khi xử lý xong.';
  return canEdit ? 'Chọn “Xử lý lại” trong menu để hệ thống đọc và tách đoạn cho tài liệu này.' : 'Người có quyền sửa cần xử lý tài liệu này.';
}

/** The parts that move while a run is going on. */
function renderProgress(): void {
  if (!current) return;
  const { file, detail, enriched, enrichedError } = current;
  const state = shownState(current);
  const run = detail.latest_run;
  $('doc-detail-meta').innerHTML = view.headerMeta(file, detail, state);
  $('dd-path').innerHTML = view.knowledgePath(detail, enriched, state);
  $('dd-run').hidden = !run;
  if (run) $('dd-run-body').innerHTML = view.runDetails(run);

  const notices: [string, string][] = [];
  if (detail.document.version !== file.version) notices.push(['info', 'Bạn đang xem một phiên bản cũ của tệp.']);
  if (run?.status === 'failed') notices.push(['error', `Xử lý thất bại: ${run.error_message || 'Lỗi không xác định'}. Tệp vẫn nằm trong Tệp.`]);
  else if (file.search.error && detail.document.version === file.version) notices.push(['warning', `Lần xử lý gần nhất lỗi: ${file.search.error}`]);
  if (enrichedError) notices.push(['warning', `Không tải được thực thể và quan hệ: ${enrichedError}`]);
  $('doc-detail-notice').innerHTML = notices
    .map(([tone, text]) => `<div class="ds-alert ds-alert--${tone}" role="${tone === 'error' ? 'alert' : 'note'}"><div class="ds-alert__body"><p class="ds-alert__desc">${esc(text)}</p></div></div>`)
    .join('');
}

function renderRelations(): void {
  const enriched = current?.enriched;
  $('dd-relations-section').hidden = !enriched?.relations.length;
  if (enriched) $('doc-detail-relations').innerHTML = view.relations(enriched, allRelations);
}

/** PDF, text and media open in the browser; the server only lets HTML and other files be downloaded. */
function originalLinks(doc: view.Detail['document']): string {
  const mime = doc.mime_type;
  const viewable =
    mime === 'application/pdf' || (mime.startsWith('text/') && mime !== 'text/html') || (/^(image|video|audio)\//.test(mime) && mime !== 'image/svg+xml');
  const found: string[] = [];
  if (viewable) {
    found.push(`<a class="ds-btn ds-btn--secondary" href="${esc(sourceHref(doc.id, doc.version))}" target="_blank" rel="noopener" data-source-link>Mở tệp gốc</a>`);
  }
  if (doc.source_uri && /^https?:/i.test(doc.source_uri)) {
    found.push(`<a class="ds-btn ds-btn--secondary" href="${esc(doc.source_uri)}" target="_blank" rel="noopener noreferrer">Mở trang web</a>`);
  }
  return found.join('');
}

function showChunk(index: string, smooth: boolean, picked?: HTMLElement): void {
  const chunk = document.getElementById(`doc-chunk-${index}`);
  if (!chunk) return;
  const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  chunk.scrollIntoView({ behavior: smooth && !still ? 'smooth' : 'instant', block: 'start' });
  chunk.focus({ preventScroll: true });
  for (const other of $('doc-detail-chunks').children) other.classList.toggle('is-target', other === chunk);
  const rows = [...$('doc-detail-toc').querySelectorAll<HTMLElement>('[data-scroll-chunk]')];
  const active = picked ?? rows.find((row) => row.dataset.scrollChunk === index);
  for (const row of rows) {
    if (row === active) row.setAttribute('aria-current', 'true');
    else row.removeAttribute('aria-current');
  }
}

// ---------- Actions ----------
function menuItems(loaded: Loaded): MenuItem[] {
  const { file, detail, canEdit } = loaded;
  const doc = detail.document;
  const busy = detail.latest_run?.status === 'processing' || shownState(loaded) === 'storage_only';
  const items: MenuItem[] = [{ label: 'Xem trong Tệp', href: links.preview(file.id, { v: doc.version }) }];
  if (!canEdit) return items;
  items.push(
    { label: 'Sửa tên và nhãn…', onSelect: () => editMetadata(file) },
    'divider',
    { label: 'Xử lý lại', disabled: busy, onSelect: () => startProcessing(doc.id, doc.version, doc.filename) },
    { label: 'Xử lý lại với tuỳ chọn…', disabled: busy, onSelect: () => reprocessWithOptions(doc) },
    'divider',
    { label: 'Chuyển vào thùng rác', destructive: true, onSelect: () => trash(file) },
  );
  return items;
}

async function reprocessWithOptions(doc: view.Detail['document']) {
  const config = await askReprocessOptions([doc]);
  if (config) startProcessing(doc.id, doc.version, doc.filename, config);
}

function editMetadata(file: DriveFileDetail): void {
  const form = document.createElement('form');
  form.id = 'doc-meta-form';
  form.className = 'dd-form';
  form.innerHTML = `
    <div class="ds-field">
      <label class="ds-field__label" for="doc-meta-name">Tên tệp</label>
      <input id="doc-meta-name" class="ds-input" required autocomplete="off" />
      <span class="ds-field__helper">Không đổi được phần mở rộng.</span>
    </div>
    <div class="ds-field">
      <label class="ds-field__label" for="doc-meta-tags">Nhãn</label>
      <input id="doc-meta-tags" class="ds-input" autocomplete="off" />
      <span class="ds-field__helper">Cách nhau bằng dấu phẩy</span>
    </div>
    <p class="dd-danger" role="alert" hidden></p>`;
  const name = form.querySelector<HTMLInputElement>('#doc-meta-name')!;
  const tags = form.querySelector<HTMLInputElement>('#doc-meta-tags')!;
  name.value = file.filename;
  tags.value = file.tags.join(', ');

  const save = dialogButton('Lưu', { variant: 'primary', type: 'submit', form: form.id });
  const dialog = openDialog({
    title: 'Sửa tên và nhãn',
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), save],
  });
  name.focus();
  name.setSelectionRange(0, file.filename.lastIndexOf('.') > 0 ? file.filename.lastIndexOf('.') : file.filename.length);
  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const failure = form.querySelector<HTMLElement>('[role="alert"]')!;
    failure.hidden = true;
    save.disabled = true;
    try {
      await driveApi.updateFile(file.id, { filename: name.value.trim(), tags: splitTags(tags.value) });
      dialog.close('ok');
      toast('Đã lưu thông tin tài liệu', 'ok');
      load(true);
    } catch (err) {
      save.disabled = false;
      failure.textContent = `Không lưu được: ${(err as Error).message}`;
      failure.hidden = false;
    }
  });
}

async function trash(file: DriveFileDetail): Promise<void> {
  const confirmed = await confirmDialog({
    title: 'Chuyển vào thùng rác?',
    message: `Chuyển “${file.filename}” vào thùng rác? Tệp bị ẩn khỏi Tệp, chỉ mục và tìm kiếm cho đến khi khôi phục.${file.has_translation ? ' Bản dịch tiếng Việt của tệp cũng vào thùng rác.' : ''}`,
    confirmLabel: 'Chuyển vào thùng rác',
    destructive: true,
  });
  if (!confirmed) return;
  try {
    await apiFetch(`/documents/${id(file.id)}`, { method: 'DELETE' });
  } catch (err) {
    toast(`Không thể xoá: ${(err as Error).message}`, 'err');
    return;
  }
  const restore = async () => {
    try {
      await apiFetch(`/documents/${id(file.id)}/restore`, { method: 'POST' });
      refreshSummary();
      navigate(links.doc(file.id));
    } catch (err) {
      toast(`Không khôi phục được: ${(err as Error).message}`, 'err');
    }
  };
  toast(`Đã chuyển “${file.filename}” vào thùng rác`, 'ok', { action: { label: 'Hoàn tác', onClick: restore } });
  refreshSummary();
  navigate(links.index());
}

function onRun({ docId, version, manifest, finished }: RunChange): void {
  const doc = current?.detail.document;
  if (!current || !doc || doc.id !== docId || doc.version !== version) return;
  if (finished || !manifest) {
    load(true);
    return;
  }
  current.detail.latest_run = { ...current.detail.latest_run, ...(manifest as view.Run) };
  renderProgress();
}

export function init() {
  onRunChange(onRun);
  onIdentityChange(() => {
    seq++;
    current = null;
    $('dd-body').hidden = true;
    if (!$('screen-doc-detail').hidden) load();
  });
  subscribe(() => {
    if (current) $('doc-detail-dev-bar').hidden = !isDevMode();
  });
  $('doc-detail-menu').addEventListener('click', () => {
    if (current) openMenu($('doc-detail-menu'), menuItems(current));
  });
  $('dd-state').addEventListener('click', (ev) => {
    if ((ev.target as Element).closest('[data-retry]')) load();
  });
  $('doc-detail-toc').addEventListener('click', (ev) => {
    const row = (ev.target as Element).closest<HTMLElement>('[data-scroll-chunk]');
    if (row) showChunk(row.dataset.scrollChunk!, true, row);
  });
  $('doc-detail-relations').addEventListener('click', (ev) => {
    const more = (ev.target as Element).closest<HTMLElement>('[data-all-relations]');
    if (!more) return;
    allRelations[more.dataset.allRelations as keyof typeof allRelations] = true;
    renderRelations();
  });
}

export function show(route: Route) {
  wanted = { id: route.docId!, version: route.query.get('v') ?? '', chunk: route.query.get('doan') };
  allRelations.stated = allRelations.shared = false;
  $<HTMLDetailsElement>('dd-run').open = false;
  load();
}

export function hide() {
  seq++;
  wanted = null;
  current = null;
}
