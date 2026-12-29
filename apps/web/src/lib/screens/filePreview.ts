/** Preview of one file: #/tep/xem/{id}?v=&doan= */
import { apiFetch } from '../core/api';
import { $, esc } from '../core/dom';
import { links, navigate, type Route } from '../core/router';
import { driveApi, type DriveFileDetail, type DriveSettings, type FileVersion } from '../core/types';
import * as actions from '../preview/actions';
import { download } from '../preview/fallback';
import { mountViewer } from '../preview';
import { createExpense } from '../preview/expense';
import { createInsights } from '../preview/insights';
import { createTranslation } from '../preview/translation';
import { createPanel, type Tab } from '../preview/panel';
import { createPhoto } from '../preview/photo';
import { createSpeech } from '../preview/speech';
import type { DocDetail, Viewer } from '../preview/types';
import { onRunChange, trackRun } from '../runs';
import { fileTile } from '../ui/fileTile';
import { openMenu, type MenuItem } from '../ui/menu';
import { openShareDialog } from '../ui/shareDialog';
import { errorState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { copyLink } from './driveActions';

type Session = {
  id: string;
  wanted: string; // ?v=, '' = newest
  doan: number | null; // ?doan=
  version: string;
  file: DriveFileDetail | null;
  spaceName: string;
  comparable: boolean;
  images: boolean; // swift-ml is configured; assumed until the settings say otherwise
  picture: boolean; // the preview shows a picture
  detail: DocDetail | Error | null;
  viewer: Viewer | null;
  panel: ReturnType<typeof createPanel> | null;
  insights: ReturnType<typeof createInsights> | null;
  actions: { el: HTMLElement; reload: () => unknown; destroy: () => void }[]; // expense draft, translation
  extras: HTMLElement; // the analysis and those, as the panel places them
  photo: ReturnType<typeof createPhoto> | null;
  settings: Promise<DriveSettings>;
  meta: string[]; // the viewer's words under the file name
  siblings: { prev?: string; next?: string };
  poll: number;
};

let session: Session | null = null;
let lastTab: Tab = 'info';

/** A session that was replaced or closed must not touch the page. */
const alive = (s: Session) => s === session;

const detailUrl = (s: Session) => `/documents/${encodeURIComponent(s.id)}/versions/${encodeURIComponent(s.version)}/detail`;
const previewHref = (s: Session, doan?: number) => links.preview(s.id, { v: s.wanted || undefined, doan });

function dispose() {
  if (!session) return;
  window.clearTimeout(session.poll);
  if (session.panel) lastTab = session.panel.tab;
  session.viewer?.destroy?.();
  session.panel?.destroy();
  session.insights?.destroy();
  for (const part of session.actions) part.destroy();
  session.photo?.destroy();
  session = null;
}

/** Empty every part the previous file filled. */
function reset() {
  for (const id of ['file-preview-tile', 'file-preview-title', 'file-preview-sub', 'file-preview-tools', 'file-preview-viewer-actions', 'file-preview-rail']) {
    $(id).replaceChildren();
  }
  $('file-preview-title').removeAttribute('title');
  $('file-preview-rail').hidden = true;
  $('file-preview-rail').scrollTop = 0;
  $('file-preview-version').hidden = true;
  $('file-preview-banner').hidden = true;
  $<HTMLAnchorElement>('file-preview-back').href = links.drive();
  $('file-preview-actions').hidden = true;
  $('file-preview-aside').hidden = false;
  $('file-preview-aside').innerHTML = skeleton(3);
  $('file-preview-body').innerHTML = `<div class="fp-center">${skeleton(5)}</div>`;
}

async function load(id: string, wanted: string, doan: number | null, keepFocus = false) {
  dispose();
  const s: Session = (session = {
    id, wanted, doan, version: '', file: null, spaceName: '', comparable: false, images: true, picture: false, detail: null, viewer: null, panel: null, insights: null, photo: null,
    actions: [], extras: document.createElement('div'),
    settings: driveApi.settings(), meta: [], siblings: {}, poll: 0,
  });
  s.settings.catch(() => {}); // reported where it is used
  const focused = keepFocus ? (document.activeElement as HTMLElement | null)?.id : '';
  reset();

  try {
    const file = await driveApi.file(id);
    if (!alive(s)) return;
    s.file = file;
    s.version = wanted || file.version;
    const [preview, spaces, settings] = await Promise.all([
      driveApi.preview(id, s.version),
      driveApi.spaces().catch(() => []), // only a name: the bank id will do
      s.settings.catch(() => null),
    ]);
    if (!alive(s)) return;
    s.spaceName = spaces.find((space) => space.bank_id === file.bank_id)?.name ?? file.bank_id;
    s.comparable = preview.type === 'text';
    // HEIC has a picture only as the server's converted copy.
    s.picture = preview.type === 'image' && (preview.mime_type !== 'image/heic' || Boolean(preview.converted));
    s.images = settings ? Boolean(settings.swift_ml) : true;

    drawHeader(s);
    $('file-preview-body').replaceChildren();
    s.panel = createPanel($('file-preview-aside'), panelActions(s), doan === null ? lastTab : 'chunks');
    let myRole = 'viewer'; // until the settings arrive
    let tagging: Promise<void> = Promise.resolve(); // one after the other, so that no tag is written over
    s.insights = createInsights({
      fileId: id,
      version: () => s.version,
      isCurrent: () => s.version === s.file!.version,
      canEdit: () => s.file!.my_access === 'edit' && myRole !== 'viewer',
      tags: () => s.file!.tags,
      addTag(tag) {
        const added = tagging.catch(() => {}).then(async () => {
          const tags = [...new Set([...s.file!.tags, tag])];
          await driveApi.updateFile(id, { tags });
          s.file!.tags = tags;
          await refresh(s);
        });
        tagging = added;
        return added;
      },
      analyzed: () => s.actions.forEach((part) => part.reload()),
    });
    const isCurrent = () => s.version === s.file!.version;
    const canEdit = () => s.file!.my_access === 'edit' && myRole !== 'viewer';
    s.actions = [createExpense({ fileId: id, isCurrent }), createTranslation({ fileId: id, isCurrent, canEdit })];
    if (file.kind === 'document') s.actions.push(createSpeech({ fileId: id, version: () => s.version }));
    s.extras.className = 'fp-extras';
    s.extras.append(s.insights.el, ...s.actions.map((part) => part.el));
    if (file.kind === 'image') {
      s.photo = createPhoto({
        fileId: id,
        filename: file.filename,
        version: () => s.version,
        canEdit: () => s.file!.my_access === 'edit' && myRole !== 'viewer',
      });
    }
    s.settings.then((settings) => {
      myRole = settings.my_role;
      if (!alive(s)) return;
      s.insights?.reload();
      s.actions.forEach((part) => part.reload());
    }, () => {});
    s.viewer = mountViewer(
      {
        file,
        version: s.version,
        stage: $('file-preview-body'),
        rail: $('file-preview-rail'),
        tools: $('file-preview-tools'),
        actions: $('file-preview-viewer-actions'),
        meta: (parts) => {
          if (!alive(s)) return;
          s.meta = parts;
          drawSubtitle(s);
        },
        changed: () => void refresh(s),
      },
      preview,
      s.settings,
    );
    drawPanel(s);
    if (focused) $(focused)?.focus();
    loadSiblings(s);
    watchProcessing(s);
    await loadDetail(s);
  } catch (err) {
    if (alive(s)) showError(s, err as Error);
  }
}

function showError(s: Session, err: Error) {
  const missing = (err as { status?: number }).status === 404;
  $('file-preview-aside').hidden = true;
  $('file-preview-body').innerHTML = `<div class="fp-center">${errorState(
    missing ? 'Không tìm thấy tệp' : 'Không thể mở tệp',
    missing ? new Error('Tệp không tồn tại, đã vào thùng rác hoặc bạn không có quyền xem.') : err,
    { retry: true },
  )}${s.wanted ? `<a class="ds-btn ds-btn--ghost ds-btn--sm" href="${esc(links.preview(s.id))}">Mở bản mới nhất</a>` : ''}</div>`;
  $('file-preview-body').querySelector('[data-retry]')!.addEventListener('click', () => load(s.id, s.wanted, s.doan));
}

// ---------- Top bar ----------
function drawHeader(s: Session) {
  const file = s.file!;
  $('file-preview-tile').innerHTML = fileTile(file.extension);
  $('file-preview-title').textContent = file.filename;
  $('file-preview-title').title = file.filename;
  $<HTMLAnchorElement>('file-preview-back').href = file.folder_id ? links.folder(file.folder_id) : links.drive();
  $('file-preview-actions').hidden = false;
  drawSubtitle(s);

  const banner = $('file-preview-banner');
  const viewed = file.versions.find((v) => v.version === s.version);
  banner.hidden = s.version === file.version;
  if (!banner.hidden) {
    banner.innerHTML = `<span>Đang xem phiên bản ${viewed?.number ?? '?'}, không phải bản mới nhất.</span>
      <a class="ds-btn ds-btn--secondary ds-btn--sm" href="${esc(links.preview(file.id))}">Mở bản mới nhất</a>`;
  }
}

function drawSubtitle(s: Session) {
  const file = s.file!;
  const place = [s.spaceName, ...file.path.map((p) => p.name)].join(' › ');
  const text = [place, ...s.meta].join(' · ');
  $('file-preview-sub').textContent = text;
  $('file-preview-sub').title = text;
  const viewed = file.versions.find((v) => v.version === s.version);
  const version = $<HTMLButtonElement>('file-preview-version');
  version.hidden = !viewed;
  version.textContent = `· phiên bản ${viewed?.number}`;
  version.disabled = file.versions.length < 2;
  version.setAttribute('aria-label', `Phiên bản ${viewed?.number}, chọn phiên bản khác`);
}

function versionMenu(anchor: HTMLElement) {
  const s = session;
  if (!s?.file) return;
  openMenu(
    anchor,
    s.file.versions.map((v) => ({
      label: `${v.version === s.version ? '✓ ' : ''}Phiên bản ${v.number}${v.current ? ' · hiện tại' : ''}`,
      href: links.preview(s.id, { v: v.current ? undefined : v.version }),
    })),
  );
}

function moreMenu(anchor: HTMLElement) {
  const s = session;
  const file = s?.file;
  if (!s || !file) return;
  const canEdit = file.my_access === 'edit';
  const { state } = file.search;
  const items: MenuItem[] = [];
  if (canEdit) {
    items.push(
      { label: 'Đổi tên', onSelect: () => actions.rename(file, () => refresh(s)) },
      { label: 'Nhãn', onSelect: () => actions.editTags(file, () => refresh(s)) },
      { label: 'Tải phiên bản mới', onSelect: () => uploadVersion(s) },
    );
  }
  items.push({ label: 'Sao chép liên kết', onSelect: () => copyLink(previewHref(s)) });
  const stuck = state === 'failed' && file.kind === 'image' && !s.images; // nothing could read it
  if (canEdit && state !== 'storage_only' && !stuck) {
    const label = state === 'searchable' || state === 'excluded' ? 'Xử lý lại' : state === 'failed' ? 'Thử xử lý lại' : 'Đưa vào chỉ mục';
    items.push({ label, disabled: state === 'processing', onSelect: () => actions.process(file) });
  }
  items.push(
    'divider',
    { label: 'Tệp trước  ←', disabled: !s.siblings.prev, onSelect: () => step(-1) },
    { label: 'Tệp sau  →', disabled: !s.siblings.next, onSelect: () => step(1) },
  );
  if (canEdit) items.push('divider', { label: 'Chuyển vào thùng rác', destructive: true, onSelect: () => actions.trash(file) });
  openMenu(anchor, items);
}

function uploadVersion(s: Session) {
  actions.uploadVersion(
    s.file!,
    (text, cancel) => {
      if (!alive(s)) return;
      const banner = $('file-preview-banner');
      banner.hidden = !text;
      banner.innerHTML = text ? `<span>${esc(text)}</span><button type="button" class="ds-btn ds-btn--ghost ds-btn--sm">Huỷ</button>` : '';
      banner.querySelector('button')?.addEventListener('click', () => cancel?.());
    },
    // Show the new version, wherever in the history the upload was started from.
    () => alive(s) && (s.wanted ? navigate(links.preview(s.id), { replace: true }) : load(s.id, '', null)),
  );
}

// ---------- Side panel and chunks ----------
function drawPanel(s: Session) {
  s.panel?.render({
    file: s.file!,
    version: s.version,
    spaceName: s.spaceName,
    comparable: s.comparable,
    detail: s.file!.search.state === 'storage_only' ? { chunks: [], top_entities: [] } : s.detail,
    selected: s.doan,
    insights: s.extras,
    photo: s.photo?.el ?? null,
    images: s.images,
    picture: s.picture,
  });
}

async function loadDetail(s: Session) {
  if (s.file!.search.state === 'storage_only') return;
  try {
    const detail = await apiFetch<DocDetail>(detailUrl(s));
    if (!alive(s)) return;
    s.detail = detail;
  } catch (err) {
    if (!alive(s)) return;
    s.detail = err as Error;
  }
  drawPanel(s);
  if (s.detail instanceof Error) return;
  s.viewer?.setChunks?.(s.detail.chunks);
  select(s, s.doan);
}

function select(s: Session, doan: number | null, asked = false) {
  s.doan = doan;
  s.panel?.select(doan);
  if (!s.detail || s.detail instanceof Error) return; // applied when the chunks arrive
  const chunk = doan === null ? null : s.detail.chunks.find((c) => c.index === doan);
  if (chunk === undefined) return toast(`Tệp này không có đoạn ${doan! + 1}`);
  s.viewer?.select?.(chunk, asked);
}

function panelActions(s: Session) {
  return {
    selectChunk(index: number) {
      navigate(previewHref(s, index), { replace: true });
      // Stacked layout: the viewer is above the panel, bring it into view.
      if (matchMedia('(max-width: 819.98px)').matches) $('file-preview-body').scrollIntoView({ block: 'start' });
    },
    compare(other: FileVersion) {
      const viewed = s.file!.versions.find((v) => v.version === s.version)!;
      const [from, to] = other.number < viewed.number ? [other, viewed] : [viewed, other];
      s.viewer?.compare?.(from, to);
      if (matchMedia('(max-width: 819.98px)').matches) $('file-preview-body').scrollIntoView({ block: 'start' });
    },
    download: (v: FileVersion) => download({ file: s.file!, version: v.version }),
    editTags: () => actions.editTags(s.file!, () => refresh(s)),
    process: () => actions.process(s.file!),
    retry() {
      s.detail = null;
      drawPanel(s);
      loadDetail(s);
    },
  };
}

// ---------- Keeping the file current ----------
/** Read the file again after a change. The viewer stays unless another version became current. */
async function refresh(s: Session) {
  if (!alive(s)) return;
  try {
    const file = await driveApi.file(s.id);
    if (!alive(s)) return;
    if (!s.wanted && file.version !== s.version) return load(s.id, '', null, true);
    s.file = file;
    drawHeader(s);
    drawPanel(s);
    s.insights?.reload(); // processing queues an analysis, and tags decide what is still suggested
    s.actions.forEach((part) => part.reload());
    s.photo?.reload();
    watchProcessing(s);
    await loadDetail(s);
  } catch (err) {
    if (!alive(s)) return;
    // Trashed, or no longer shared with the caller.
    if ((err as { status?: number }).status === 404) return load(s.id, s.wanted, s.doan);
    toast(`Không tải lại được tệp: ${(err as Error).message}`, 'err');
  }
}

function watchProcessing(s: Session) {
  window.clearTimeout(s.poll);
  const { state, run_id } = s.file!.search;
  if (state !== 'processing') return;
  if (run_id) trackRun(run_id, s.id, s.file!.version);
  else s.poll = window.setTimeout(() => refresh(s), 2000); // queued: there is no run to follow yet
}

// ---------- Neighbours ----------
async function loadSiblings(s: Session) {
  try {
    const listing = await driveApi.listing({ bank_id: s.file!.bank_id, folder_id: s.file!.folder_id ?? undefined });
    if (!alive(s)) return;
    const at = listing.files.findIndex((f) => f.id === s.id);
    if (at >= 0) s.siblings = { prev: listing.files[at - 1]?.id, next: listing.files[at + 1]?.id };
  } catch {
    // The arrows stay off; the file itself is shown.
  }
}

function step(direction: 1 | -1) {
  const id = direction > 0 ? session?.siblings.next : session?.siblings.prev;
  if (id) navigate(links.preview(id), { replace: true }); // Back still leaves the preview
}

/** Arrows must keep scrolling what can be scrolled sideways. */
function scrollsSideways(element: Element | null): boolean {
  for (; element && element !== document.body; element = element.parentElement) {
    if (element.scrollWidth > element.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(element).overflowX)) return true;
  }
  return false;
}

function onKey(ev: KeyboardEvent) {
  if (ev.defaultPrevented || ev.altKey || ev.ctrlKey || ev.metaKey) return;
  const target = ev.target as Element;
  if (document.querySelector('dialog[open], .ds-menu__panel')) return;
  if (target.closest('input, textarea, select, video, audio, [contenteditable], [role="slider"], [role="radiogroup"], [role="tablist"]')) return;
  if (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') {
    if (ev.shiftKey || scrollsSideways(target)) return;
    ev.preventDefault();
    step(ev.key === 'ArrowRight' ? 1 : -1);
  } else if (ev.key === '+' || ev.key === '=') session?.viewer?.zoom?.(1);
  else if (ev.key === '-') session?.viewer?.zoom?.(-1);
  else if (ev.key === '0') session?.viewer?.zoom?.(0);
}

// ---------- Screen ----------
export function init() {
  $('file-preview-download').addEventListener('click', () => {
    if (session?.file) download({ file: session.file, version: session.version });
  });
  $('file-preview-share').addEventListener('click', async () => {
    const s = session;
    if (s?.file && (await openShareDialog('files', s.id))) refresh(s);
  });
  $('file-preview-more').addEventListener('click', (ev) => moreMenu(ev.currentTarget as HTMLElement));
  $('file-preview-version').addEventListener('click', (ev) => versionMenu(ev.currentTarget as HTMLElement));
  onRunChange(({ docId, manifest, finished }) => {
    const s = session;
    if (!s?.file || s.id !== docId) return;
    if (finished) return void refresh(s);
    if (!manifest || s.file.search.state !== 'processing') return;
    s.file.search.progress = manifest.progress ?? s.file.search.progress;
    drawPanel(s);
  });
}

export function show(route: Route) {
  const id = route.docId!;
  const wanted = route.query.get('v') ?? '';
  const raw = route.query.get('doan');
  const doan = raw !== null && /^\d+$/.test(raw) ? Number(raw) : null;
  document.addEventListener('keydown', onKey); // added once however often show() runs
  if (session?.file && session.viewer && session.id === id && session.wanted === wanted) {
    // Repainting an open list would drop the focus from the row just clicked.
    if (doan !== null && session.panel && session.panel.tab !== 'chunks') session.panel.open('chunks');
    return select(session, doan, true); // a click or a link, not a refresh of the file
  }
  load(id, wanted, doan);
}

export function hide() {
  document.removeEventListener('keydown', onKey);
  dispose();
  reset();
}
