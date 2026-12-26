/** The reading drawer: the cited passage in its context, and the ways to the original. */
import { sourceHref } from '../core/api';
import { $, delegate, esc } from '../core/dom';
import { links, navigate } from '../core/router';
import { toast } from '../ui/toast';
import { prose } from '../viz';
import { memoryHref, type DocumentHit, type MemoryHit } from './askData';
import type { Item } from './askResults';
import { isWebAddress, memoryTime, passageHtml } from './askText';

// Below this width there is no room for a second column: the drawer covers the page and is modal.
const NARROW = '(max-width: 1179.98px)';

/** PDF and text open in the browser; the server only lets HTML and other files be downloaded. */
const isViewable = (mime: string) => mime === 'application/pdf' || (mime.startsWith('text/') && mime !== 'text/html');

const isCode = (hit: DocumentHit) => hit.chunk.element_type === 'code' || Boolean(hit.chunk.language);

const previewHref = (hit: DocumentHit) =>
  links.preview(hit.chunk.document_id, { v: hit.chunk.version, doan: hit.chunk_index ?? undefined });

function position(hit: DocumentHit): string {
  if (hit.chunk_index == null) return '';
  return `đoạn ${hit.chunk_index + 1}${hit.chunk.chunk_count ? `/${hit.chunk.chunk_count}` : ''}`;
}

function chips(label: string, entities: { id: string; name: string }[]): string {
  if (!entities.length) return '';
  return `<section class="ds-stack ask-drawer__section">
    <h3 class="ml-section-label">${label}</h3>
    <div class="ds-cluster ask-chips">${entities
      .map((e) => `<button type="button" class="ds-chip entity-chip" data-jump-entity="${esc(e.id)}">${esc(e.name)}</button>`)
      .join('')}</div>
  </section>`;
}

function adjacent(label: string, text: string): string {
  if (!text) return '';
  return `<section class="ask-adjacent">
    <h3 class="ml-section-label">${label}</h3>
    <p>${esc(text)}</p>
    <button type="button" class="ask-adjacent__more" data-expand aria-expanded="false">Xem đầy đủ</button>
  </section>`;
}

function documentView(hit: DocumentHit, query: string) {
  const { chunk } = hit;
  const plain = (text: string) => (isCode(hit) ? text : prose(text ?? ''));
  const subtitle = [hit.heading, position(hit), hit.page != null ? `trang ${hit.page}` : '', `bank ${chunk.bank_id}`];
  const body = `
    ${adjacent('Đoạn trước', plain(hit.adjacent.prev_text))}
    <div class="ask-passage">${passageHtml(chunk.text, query, isCode(hit))}</div>
    ${adjacent('Đoạn tiếp theo', plain(hit.adjacent.next_text))}
    ${chips('Thực thể trong đoạn', hit.entities)}`;

  const source = sourceHref(chunk.document_id, chunk.version);
  const page = chunk.mime_type === 'application/pdf' && hit.page != null ? `#page=${hit.page}` : '';
  const original = isViewable(chunk.mime_type)
    ? `<a class="ds-btn ds-btn--secondary" href="${esc(source + page)}" target="_blank" rel="noopener" data-source-link>Mở tệp gốc</a>`
    : '';
  const web = isWebAddress(chunk.source_uri)
    ? `<a class="ds-btn ds-btn--secondary" href="${esc(chunk.source_uri)}" target="_blank" rel="noopener noreferrer">Mở trang web</a>`
    : '';
  const foot = `
    <a class="ds-btn ds-btn--primary" id="btn-drawer-open-doc" href="${esc(previewHref(hit))}">Mở tệp đầy đủ</a>
    ${original}${web}
    <a class="ds-btn ds-btn--ghost" href="${esc(sourceHref(chunk.document_id, chunk.version, true))}" download="${esc(hit.filename)}" data-source-link>Tải xuống</a>`;

  return { title: hit.filename, subtitle: subtitle.filter(Boolean).join(' · '), body, foot };
}

function memoryView(hit: MemoryHit, query: string) {
  const { record } = hit;
  const tags = record.tags.length
    ? `<div class="ds-cluster ask-chips">${record.tags.map((t) => `<span class="ds-chip">#${esc(t)}</span>`).join('')}</div>`
    : '';
  const entities = record.entities.map((e) => ({ id: e.normalized_name || e.name, name: e.name }));
  return {
    title: 'Ký ức',
    subtitle: `${memoryTime(record.timestamp)} · phiên ${record.session_id} · bank ${record.bank_id}`,
    body: `<div class="ask-passage">${passageHtml(record.content, query, false)}</div>${tags}${chips('Thực thể liên quan', entities)}`,
    foot: `<a class="ds-btn ds-btn--primary" id="btn-drawer-open-mem" href="${esc(memoryHref(record.bank_id))}">Xem trong Ký ức</a>`,
  };
}

/** The quoted passage with where it comes from, ready to paste. */
function citation(item: Item): string {
  if (item.kind === 'memory') {
    const { record } = item.hit;
    return `“${record.content.trim()}”\n— Ký ức ${memoryTime(record.timestamp)}, phiên ${record.session_id}, bank ${record.bank_id}`;
  }
  const { hit } = item;
  const where = [hit.filename, hit.heading, hit.page != null ? `trang ${hit.page}` : '', position(hit)].filter(Boolean);
  return `“${hit.chunk.text.trim()}”\n— ${where.join(', ')}\n${location.origin}${location.pathname}${previewHref(hit)}`;
}

/** `onDismiss` is only for the user closing the drawer; `onClose` also follows close() by the screen. */
export function mountDrawer(onClose: (key: string) => void, onDismiss: (key: string) => void) {
  const drawer = $('reading-drawer');
  const narrow = window.matchMedia(NARROW);
  let item: Item | null = null;

  /** In the narrow layout everything behind the drawer is inert, which keeps the focus inside it. */
  function layout() {
    const overlay = item !== null && narrow.matches;
    $('drawer-backdrop').hidden = !overlay;
    for (const behind of [$('ask-column'), $('sidebar')]) behind.toggleAttribute('inert', overlay);
    drawer.setAttribute('role', overlay ? 'dialog' : 'complementary');
    if (overlay) drawer.setAttribute('aria-modal', 'true');
    else drawer.removeAttribute('aria-modal');
    $('screen-ask').classList.toggle('has-drawer', item !== null);
  }

  function open(next: Item, query: string, { focus = false } = {}) {
    item = next;
    const view = next.kind === 'document' ? documentView(next.hit, query) : memoryView(next.hit, query);
    $('drawer-title').textContent = view.title;
    $('drawer-title').title = view.title;
    $('drawer-subtitle').textContent = `[${next.number}] ${view.subtitle}`;
    $('drawer-body').innerHTML = view.body;
    $('drawer-foot').innerHTML = view.foot;
    $('drawer-body').scrollTop = 0;
    // A block that already fits needs no "Xem đầy đủ".
    drawer.hidden = false;
    for (const block of drawer.querySelectorAll<HTMLElement>('.ask-adjacent')) {
      const text = block.querySelector('p')!;
      block.querySelector('button')!.hidden = text.scrollHeight <= text.clientHeight + 1;
    }
    layout();
    if (focus || narrow.matches) $('btn-close-drawer').focus();
  }

  function close() {
    if (!item) return;
    const { key } = item;
    item = null;
    drawer.hidden = true;
    layout();
    onClose(key);
  }

  function dismiss() {
    if (!item) return;
    onDismiss(item.key);
    close();
  }

  $('btn-close-drawer').addEventListener('click', dismiss);
  $('drawer-backdrop').addEventListener('click', dismiss);
  $('btn-copy-cite').addEventListener('click', async () => {
    if (!item) return;
    try {
      await navigator.clipboard.writeText(citation(item));
      toast('Đã chép trích dẫn', 'ok');
    } catch {
      toast('Trình duyệt không cho chép vào bộ nhớ tạm', 'err');
    }
  });
  delegate(drawer, 'click', '[data-jump-entity]', (button) => navigate(links.explore('do-thi', button.dataset.jumpEntity)));
  delegate(drawer, 'click', '[data-expand]', (button) => {
    const expanded = button.getAttribute('aria-expanded') !== 'true';
    button.setAttribute('aria-expanded', String(expanded));
    button.textContent = expanded ? 'Thu gọn' : 'Xem đầy đủ';
    button.parentElement!.classList.toggle('is-expanded', expanded);
  });

  return {
    open,
    close,
    dismiss,
    get isOpen() {
      return item !== null;
    },
    get isNarrow() {
      return narrow.matches;
    },
    /** Follow the window width while the screen is shown. Returns the unbind function. */
    watch() {
      narrow.addEventListener('change', layout);
      return () => narrow.removeEventListener('change', layout);
    },
  };
}
