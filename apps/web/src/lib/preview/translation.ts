/** "Dịch sang tiếng Việt" in the side panel, and the link between a file and its translation (UC10). */
import { apiFetch } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import type { Job } from '../core/types';
import { toast } from '../ui/toast';

const POLL_MS = 2000;

type Linked = { file_id: string; outdated: boolean } | null;
type State = { available: boolean; translatable: boolean; job: Job | null; translation: Linked; source: Linked };

export type TranslationHost = { fileId: string; isCurrent: () => boolean; canEdit: () => boolean };

const link = (id: string, label: string) => `<a class="ds-text-callout-em" href="${esc(links.preview(id))}">${label}</a>`;
const note = (text: string) => `<p class="ds-text-callout fp-danger" role="status">${text}</p>`;

export function createTranslation(host: TranslationHost) {
  const url = `/drive/files/${encodeURIComponent(host.fileId)}/translation`;
  const el = document.createElement('div');
  el.className = 'fp-section fp-translation';
  el.hidden = true;
  let state: State | null = null;
  let sending = false;
  let dead = false;
  let timer = 0;
  let seq = 0;
  let drawn = ''; // the markup on the page
  let pending: AbortController | null = null; // the request under way

  const running = () => state?.job?.status === 'queued' || state?.job?.status === 'running';

  const button = (label: string) =>
    host.canEdit()
      ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-translate ${sending ? 'disabled' : ''}>${label}</button>`
      : '';

  function body(found: State): string {
    const parts: string[] = [];
    if (found.source) {
      parts.push(`<span class="ds-text-callout ds-fg-secondary">Đây là bản dịch máy.</span>${link(found.source.file_id, 'Mở tệp gốc')}`);
      if (found.source.outdated) parts.push(note('Tệp gốc đã có phiên bản mới: bản dịch này đã cũ.'));
    }
    if (found.translation) {
      parts.push(link(found.translation.file_id, 'Mở bản dịch tiếng Việt'));
      if (found.translation.outdated) parts.push(note('Bản dịch đã cũ: được dịch từ phiên bản trước.'));
    }
    const wanted = found.translatable && (!found.translation || found.translation.outdated);
    if (running() && (!found.translation || found.translation.outdated)) parts.push('<p class="ds-text-callout ds-fg-secondary" role="status">Đang dịch…</p>');
    else if (wanted && found.job?.status === 'failed') {
      const reason = String(found.job.error ?? '').replace(/^\w+(Error|Exception|Conflict): /, '') || 'lỗi không xác định';
      parts.push(`<p class="ds-text-callout fp-danger" role="alert">Dịch thất bại: ${esc(reason)}</p>${button('Thử lại')}`);
    } else if (wanted) parts.push(button('Dịch sang tiếng Việt'));
    return parts.join('');
  }

  function draw() {
    const content = state?.available && host.isCurrent() ? body(state) : '';
    el.hidden = !content;
    const markup = content ? `<h3 class="ml-section-label">Bản dịch</h3>${content}` : '';
    if (markup === drawn) return; // every poll redraws: the focus would be lost each time
    const held = el.contains(document.activeElement);
    el.innerHTML = drawn = markup;
    if (!held) return;
    el.tabIndex = -1;
    (el.querySelector<HTMLElement>('button:not(:disabled), a') ?? el).focus({ preventScroll: true });
  }

  async function load() {
    const request = ++seq;
    window.clearTimeout(timer);
    pending?.abort();
    pending = new AbortController();
    // An older server has no such endpoint: show nothing.
    const next = await apiFetch<State>(url, { signal: pending.signal }).catch(() => null);
    if (dead || request !== seq) return;
    state = next;
    draw();
    if (running()) timer = window.setTimeout(load, POLL_MS);
  }

  el.addEventListener('click', async (ev) => {
    if (!(ev.target as Element).closest('[data-translate]') || sending) return;
    sending = true;
    draw();
    try {
      await apiFetch(url, { method: 'POST' });
    } catch (err) {
      toast((err as Error).message, 'err');
    }
    sending = false;
    if (!dead) await load();
  });

  return {
    el,
    reload: load,
    destroy() {
      dead = true;
      window.clearTimeout(timer);
      pending?.abort();
    },
  };
}
