/** "Ảnh" in the side panel: quality hints, similar images and derived views (UC11-UC14). */
import { apiBlob, apiFetch, ApiError } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import type { Job } from '../core/types';
import { createThumbs } from '../screens/driveThumbs';
import { toast } from '../ui/toast';

const POLL_MS = 2000;

const HINTS: Record<string, string> = { blurry: 'Ảnh có thể bị mờ', tilted: 'Ảnh có thể bị nghiêng' };
const VIEWS = [
  ['scan', 'Bản quét gọn', 'ban-quet'],
  ['cutout', 'Tách nền', 'tach-nen'],
  ['thumbnail', 'Ảnh thu nhỏ', 'thu-nho'],
] as const;

type State = { available: boolean; applicable: boolean; analyzed: boolean; hints: string[]; job: Job | null };
type Similar = {
  ready: boolean;
  best: boolean;
  items: { id: string; version: string; filename: string; duplicate: boolean; best: boolean; hints: string[] }[];
};
type Made = { op: string; label: string; url: string; name: string } | { op: string; label: string; error: string };

export type PhotoHost = {
  fileId: string;
  filename: string;
  version: () => string; // the one being viewed
  canEdit: () => boolean;
};

const badge = (tone: string, text: string) => `<span class="ds-badge ds-badge--${tone} ds-badge--pill">${esc(text)}</span>`;
const hintBadges = (hints: string[]) => hints.map((code) => (HINTS[code] ? badge('neutral', HINTS[code]) : '')).join(' ');

export function createPhoto(host: PhotoHost) {
  const el = document.createElement('div');
  el.className = 'fp-section fp-photo';
  el.hidden = true;
  const thumbs = createThumbs(() => [el]);
  const base = `/drive/files/${encodeURIComponent(host.fileId)}`;
  const at = () => `?version=${encodeURIComponent(host.version())}`;
  let state: State | null = null;
  let similar: Similar | null = null;
  let wanted = false; // "Tìm ảnh giống" was pressed
  let made: Made | null = null;
  let busy = ''; // the view being made
  let dead = false;
  let timer = 0;
  let seq = 0;

  const running = () => state?.job?.status === 'queued' || state?.job?.status === 'running';
  const button = (attribute: string, label: string, disabled = false) =>
    `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" ${attribute} ${disabled ? 'disabled' : ''}>${esc(label)}</button>`;

  function status(): string {
    if (running()) return '<p class="ds-text-callout ds-fg-secondary" role="status">Đang phân tích ảnh…</p>';
    if (state!.job?.status !== 'failed') return '';
    const reason = String(state!.job.error ?? '').replace(/^\w+(Error|Exception): /, '') || 'lỗi không xác định';
    return `<p class="ds-text-callout fp-danger" role="alert">Phân tích ảnh thất bại: ${esc(reason)}</p>
      ${host.canEdit() ? button('data-photo-retry', 'Thử lại') : ''}`;
  }

  function found(): string {
    if (!wanted || !similar) return '';
    if (!similar.ready) {
      return running() || state!.job?.status === 'failed'
        ? ''
        : '<p class="ds-text-callout ds-fg-secondary">Ảnh này chưa được phân tích nên chưa tìm được ảnh giống.</p>';
    }
    if (!similar.items.length) return '<p class="ds-text-callout ds-fg-secondary">Không thấy ảnh giống trong số ảnh đã phân tích.</p>';
    const rows = similar.items.map(
      (item) => `<li><a class="fp-similar__row" href="${esc(links.preview(item.id))}">
        <span class="fp-similar__thumb" data-thumb="${esc(item.id)}" data-version="${esc(item.version)}"></span>
        <span class="fp-similar__text"><span class="ds-text-body ds-truncate" title="${esc(item.filename)}">${esc(item.filename)}</span>
          <span>${item.duplicate ? badge('blue', 'Có thể trùng') : ''} ${item.best ? badge('green', 'Đẹp nhất trong nhóm') : ''} ${hintBadges(item.hints)}</span></span>
      </a></li>`,
    );
    const note = similar.items.some((item) => item.duplicate)
      ? `<p class="ds-text-callout ds-fg-secondary">${similar.best ? 'Ảnh đang xem được chấm là đẹp nhất trong nhóm trùng. ' : ''}Chỉ là gợi ý, không tệp nào bị tự xóa. Giấy tờ cùng mẫu cũng có thể bị coi là trùng: hãy mở cả hai để so sánh trước khi xóa.</p>`
      : '';
    return `<ul class="fp-similar">${rows.join('')}</ul>${note}`;
  }

  function view(): string {
    if (!made) return '';
    if ('error' in made) return `<p class="ds-text-callout fp-danger" role="alert">${esc(made.label)}: ${esc(made.error)}</p>`;
    return `<figure class="fp-derived"><img src="${esc(made.url)}" alt="${esc(`${made.label} của ${host.filename}`)}" />
      <figcaption class="ds-text-callout">${esc(made.label)} · <a href="${esc(made.url)}" download="${esc(made.name)}">Tải xuống</a></figcaption></figure>`;
  }

  function draw() {
    el.hidden = !state?.available || !state.applicable;
    if (el.hidden) return void (el.innerHTML = '');
    const hints = state!.hints.length ? `<p class="fp-hints">${hintBadges(state!.hints)}</p>` : '';
    const views = VIEWS.map(([op, label]) => button(`data-photo-view="${op}"`, busy === op ? 'Đang tạo…' : label, !!busy));
    el.innerHTML = `<h3 class="ml-section-label">Ảnh</h3>${hints}${status()}
      ${button('data-photo-similar', 'Tìm ảnh giống', running())}${found()}
      <span class="ds-text-callout ds-fg-secondary">Bản tạo thêm, ảnh gốc giữ nguyên</span>
      <div class="ds-cluster fp-chips">${views.join('')}</div>${view()}`;
    thumbs.sync();
  }

  async function load() {
    const request = ++seq;
    window.clearTimeout(timer);
    try {
      const next = await apiFetch<State>(`${base}/photo${at()}`);
      const list = wanted && next.available && next.applicable ? await apiFetch<Similar>(`${base}/similar${at()}`) : null;
      if (dead || request !== seq) return;
      state = next;
      similar = list;
    } catch (err) {
      if (dead || request !== seq) return;
      if (state) toast(`Không tải được phần ảnh: ${(err as Error).message}`, 'err');
    }
    draw();
    if (running()) timer = window.setTimeout(load, POLL_MS);
  }

  async function analyze() {
    try {
      await apiFetch<Job>(`${base}/photo${at()}`, { method: 'POST' });
    } catch (err) {
      if (!dead) toast(err instanceof ApiError && err.status === 403 ? 'Bạn không có quyền phân tích tệp này.' : (err as Error).message, 'err');
    }
    if (!dead) await load();
  }

  function forget() {
    if (made && 'url' in made) URL.revokeObjectURL(made.url);
    made = null;
  }

  async function make(op: string, label: string, short: string) {
    busy = op;
    forget();
    draw();
    try {
      const blob = await apiBlob(`${base}/derived/${op}${at()}`);
      if (dead) return;
      const stem = host.filename.replace(/\.[^.]*$/, '');
      made = { op, label, url: URL.createObjectURL(blob), name: `${stem}-${short}.${blob.type === 'image/png' ? 'png' : 'jpg'}` };
    } catch (err) {
      if (dead) return;
      made = { op, label, error: (err as Error).message };
    }
    busy = '';
    draw();
  }

  el.addEventListener('click', async (ev) => {
    const target = ev.target as Element;
    const op = target.closest<HTMLElement>('[data-photo-view]')?.dataset.photoView;
    if (op && !busy) {
      const [, label, short] = VIEWS.find((entry) => entry[0] === op)!;
      return void make(op, label, short);
    }
    if (target.closest('[data-photo-retry]')) return void analyze();
    if (!target.closest('[data-photo-similar]')) return;
    wanted = true;
    await load();
    // An image from before the feature is analysed when its owner asks.
    if (!dead && similar && !similar.ready && !running() && host.canEdit()) await analyze();
  });

  load();
  return {
    el,
    /** The file changed: processing queues a photo job, sharing and the trash change the list. */
    reload: load,
    destroy() {
      dead = true;
      window.clearTimeout(timer);
      thumbs.release();
      forget();
    },
  };
}
