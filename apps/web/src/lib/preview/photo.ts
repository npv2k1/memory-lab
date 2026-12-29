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

type State = {
  available: boolean;
  applicable: boolean;
  comparable: boolean; // false: it gets no fingerprint here
  heic_unreadable?: boolean; // the reason is that this server cannot read HEIC
  analyzed: boolean;
  hints: string[];
  job: Job | null;
};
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
  // The heading and the live region stay; only the content below them is drawn again.
  el.innerHTML = '<h3 class="ml-section-label">Ảnh</h3><p class="ds-sr-only" role="status"></p><div class="fp-section" tabindex="-1"></div>';
  const live = el.querySelector<HTMLElement>('[role="status"]')!;
  const content = el.querySelector<HTMLElement>(':scope > div')!;
  const thumbs = createThumbs(() => [content]);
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
  let drawn = ''; // the markup now in ``content``
  let news = ''; // what the last click led to, for the live region

  const running = () => state?.job?.status === 'queued' || state?.job?.status === 'running';
  // Never `disabled`: the button pressed would lose the keyboard focus.
  const button = (attribute: string, label: string, off = false) =>
    `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" ${attribute} data-focus="${esc(attribute)}" ${off ? 'aria-disabled="true"' : ''}>${esc(label)}</button>`;

  const failure = () =>
    String(state?.job?.error ?? '').replace(/^\w+(Error|Exception): /, '') || 'lỗi không xác định';

  function status(): string {
    if (running()) return '<p class="ds-text-callout ds-fg-secondary">Đang phân tích ảnh…</p>';
    if (state!.job?.status !== 'failed') return '';
    return `<p class="ds-text-callout fp-danger">Phân tích ảnh thất bại: ${esc(failure())}</p>
      ${host.canEdit() ? button('data-photo-retry', 'Thử lại') : ''}`;
  }

  function search(): string {
    if (!state!.comparable) {
      const analyze = !state!.analyzed && !running() && state!.job?.status !== 'failed' && host.canEdit();
      const why = state!.heic_unreadable ? 'Máy chủ này không đọc được ảnh HEIC nên chưa so sánh và xem trước được.' : 'Chưa so sánh được ảnh này.';
      return `<p class="ds-text-callout ds-fg-secondary">${why}</p>${analyze ? button('data-photo-retry', 'Phân tích ảnh') : ''}`;
    }
    return `${button('data-photo-similar', 'Tìm ảnh giống', running())}${found()}`;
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
      (item) => `<li><a class="fp-similar__row" href="${esc(links.preview(item.id))}" data-focus="${esc(item.id)}">
        <span class="fp-similar__thumb" data-thumb="${esc(item.id)}" data-version="${esc(item.version)}"></span>
        <span class="fp-similar__text"><span class="ds-text-body ds-truncate" title="${esc(item.filename)}">${esc(item.filename)}</span>
          <span>${item.duplicate ? badge('blue', 'Có thể trùng') : badge('neutral', 'Tương tự')} ${item.best ? badge('green', 'Đẹp nhất trong nhóm') : ''} ${hintBadges(item.hints)}</span></span>
      </a></li>`,
    );
    const note = similar.items.some((item) => item.duplicate)
      ? `<p class="ds-text-callout ds-fg-secondary">${similar.best ? 'Ảnh đang xem được chấm là đẹp nhất trong nhóm trùng. ' : ''}Chỉ là gợi ý, không tệp nào bị tự xóa. Hãy mở cả hai để so sánh trước khi xóa.</p>`
      : '';
    return `<ul class="fp-similar">${rows.join('')}</ul>${note}`;
  }

  function view(): string {
    if (!made) return '';
    if ('error' in made) return `<p class="ds-text-callout fp-danger">${esc(made.label)}: ${esc(made.error)}</p>`;
    return `<figure class="fp-derived"><img src="${esc(made.url)}" alt="${esc(`${made.label} của ${host.filename}`)}" />
      <figcaption class="ds-text-callout">${esc(made.label)} · <a href="${esc(made.url)}" download="${esc(made.name)}" data-focus="download">Tải xuống</a></figcaption></figure>`;
  }

  /** Written only when it changes, so that nothing is read out twice. */
  function announce() {
    const text = running() ? 'Đang phân tích ảnh…' : state?.job?.status === 'failed' ? `Phân tích ảnh thất bại: ${failure()}` : news;
    if (live.textContent !== text) live.textContent = text;
  }

  function draw() {
    el.hidden = !state?.available || !state.applicable;
    if (el.hidden) return;
    const hints = state!.hints.length ? `<p class="fp-hints">${hintBadges(state!.hints)}</p>` : '';
    const views = VIEWS.map(([op, label]) => button(`data-photo-view="${op}"`, busy === op ? 'Đang tạo…' : label, !!busy));
    const next = `${hints}${status()}${search()}
      <span class="ds-text-callout ds-fg-secondary">Bản tạo thêm, ảnh gốc giữ nguyên</span>
      <div class="ds-cluster fp-chips">${views.join('')}</div>${view()}`;
    if (next !== drawn) {
      const active = document.activeElement as HTMLElement | null;
      const focused = active && content.contains(active) ? active.dataset.focus : undefined;
      content.innerHTML = drawn = next;
      if (focused !== undefined) {
        const again = [...content.querySelectorAll<HTMLElement>('[data-focus]')].find((node) => node.dataset.focus === focused);
        (again ?? content).focus({ preventScroll: true }); // the button may be gone, e.g. "Thử lại"
      }
      thumbs.sync();
    }
    announce();
  }

  async function load() {
    const request = ++seq;
    window.clearTimeout(timer);
    try {
      const next = await apiFetch<State>(`${base}/photo${at()}`);
      const list = wanted && next.available && next.applicable ? await apiFetch<Similar>(`${base}/similar${at()}`) : null;
      if (dead || request !== seq) return;
      // Only when the result changed, so that a reload does not talk over another message.
      const changed = list?.ready && list.items.length !== similar?.items.length;
      state = next;
      similar = list;
      if (changed) news = list.items.length ? `Tìm thấy ${list.items.length} ảnh giống.` : 'Không thấy ảnh giống.';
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
    news = `Đang tạo ${label.toLowerCase()}…`;
    draw();
    try {
      const blob = await apiBlob(`${base}/derived/${op}${at()}`);
      if (dead) return;
      const stem = host.filename.replace(/\.[^.]*$/, '');
      made = { op, label, url: URL.createObjectURL(blob), name: `${stem}-${short}.${blob.type === 'image/png' ? 'png' : 'jpg'}` };
      news = `Đã tạo ${label.toLowerCase()}, có thể xem và tải xuống.`;
    } catch (err) {
      if (dead) return;
      made = { op, label, error: (err as Error).message };
      news = `${label}: ${(err as Error).message}`;
    }
    busy = '';
    draw();
  }

  el.addEventListener('click', async (ev) => {
    const target = ev.target as Element;
    const op = target.closest<HTMLElement>('[data-photo-view]')?.dataset.photoView;
    if (op) {
      if (busy) return;
      const [, label, short] = VIEWS.find((entry) => entry[0] === op)!;
      return void make(op, label, short);
    }
    if (target.closest('[data-photo-retry]')) return void analyze();
    const asked = target.closest('[data-photo-similar]');
    if (!asked || asked.getAttribute('aria-disabled')) return;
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
