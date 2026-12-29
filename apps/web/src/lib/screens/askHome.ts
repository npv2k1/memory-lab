/** The home page of Hỏi: what is new, suggestions, recent questions, and the empty-store welcome. */
import { $, esc } from '../core/dom';
import { formatRelativeTime } from '../core/format';
import { links } from '../core/router';
import { fileTile } from '../ui/fileTile';
import { icon, type IconName } from '../ui/icons';
import { errorState, skeleton } from '../ui/states';
import { memoryHref, type Catalog } from './askData';
import { isWebAddress, memoryTime } from './askText';
import type { DocumentRecord } from '../core/types';

// ---------- Recent questions (this browser only) ----------
const MAX_RECENT = 6;
const recentKey = (identity: string) => `mlab_recent_questions:${identity}`;

/** `identity` is identityKey(): while it is unknown ('') nothing is read or written. */
export function recentQuestions(identity: string): string[] {
  if (!identity) return [];
  try {
    const list = JSON.parse(localStorage.getItem(recentKey(identity)) ?? '[]');
    return Array.isArray(list) ? list.filter((q) => typeof q === 'string') : [];
  } catch {
    return []; // a damaged entry is not worth an error: it is rewritten on the next search
  }
}

export function rememberQuestion(identity: string, q: string): void {
  if (!identity) return;
  const next = [q, ...recentQuestions(identity).filter((other) => other !== q)].slice(0, MAX_RECENT);
  localStorage.setItem(recentKey(identity), JSON.stringify(next));
}

export function forgetQuestions(identity: string): void {
  localStorage.removeItem(recentKey(identity));
}

// ---------- Columns ----------
const chevron = () => icon('chevronRight', { size: 12, className: 'ds-fg-tertiary' });

function place(doc: DocumentRecord): string {
  return isWebAddress(doc.source_uri) ? new URL(doc.source_uri).hostname : doc.bank_id;
}

function documentRow(doc: DocumentRecord): string {
  const when = formatRelativeTime(doc.latest_run!.updated_at ?? doc.updated_ts);
  const meta = `${doc.latest_run!.chunk_count ?? 0} đoạn · ${place(doc)} · ${when.charAt(0).toLowerCase()}${when.slice(1)}`;
  return `<a class="ml-row" href="${esc(links.doc(doc.id, { v: doc.version }))}">
    ${fileTile(isWebAddress(doc.source_uri) ? 'web' : doc.extension, 'md')}
    <span class="ask-row__text">
      <span class="ds-text-body-em ds-truncate" title="${esc(doc.filename)}">${esc(doc.filename)}</span>
      <span class="ds-text-callout ds-fg-secondary ds-truncate">${esc(meta)}</span>
    </span>
    ${chevron()}
  </a>`;
}

const emptyRow = (text: string, id: string, href: string, action: string) =>
  `<div class="ml-row ask-emptyrow"><span class="ds-fg-secondary">${text}</span> <a id="${id}" href="${href}">${action}</a></div>`;

function documentsHtml(catalog: Catalog): string {
  if (catalog.docs.error) return errorState('Không thể tải tệp', catalog.docs.error, { retry: true });
  const rows = catalog.docs.value
    .filter((d) => d.latest_run?.status === 'completed')
    .sort((a, b) => (b.latest_run!.updated_at ?? '').localeCompare(a.latest_run!.updated_at ?? ''))
    .slice(0, 4);
  return rows.length
    ? rows.map(documentRow).join('')
    : emptyRow('Chưa có tệp nào trong chỉ mục.', 'btn-empty-upload-doc', links.drive(), 'Tải tệp lên');
}

function memoriesHtml(catalog: Catalog): string {
  if (catalog.memories.error) return errorState('Không thể tải ký ức', catalog.memories.error, { retry: true });
  if (!catalog.memories.value.length) return emptyRow('Chưa có ký ức nào.', 'btn-empty-add-mem', links.memory(), 'Ghi một ký ức');
  return catalog.memories.value
    .slice(0, 3)
    .map(
      (m) => `<a class="ml-row ask-memory" href="${esc(memoryHref(m.bank_id))}">
        <span class="ask-memory__text" title="${esc(m.content)}">${esc(m.content)}</span>
        <span class="ds-text-callout ds-fg-secondary ds-truncate">${esc(`${memoryTime(m.timestamp)} · phiên ${m.session_id}`)}</span>
      </a>`,
    )
    .join('');
}

// ---------- Suggestions ----------
function chipRow(label: string, values: string[], extra = ''): string {
  if (!values.length) return '';
  return `<div class="ask-suggest__row">
    <span class="ml-section-label">${label}</span>
    ${values.map((v) => `<button type="button" class="ml-pill-btn" data-ask="${esc(v)}" title="${esc(v)}"><span class="ds-truncate ask-pill__text">${esc(v)}</span></button>`).join('')}
    ${extra}
  </div>`;
}

export function renderHome(catalog: Catalog | null): void {
  $('ask-recent-docs').innerHTML = catalog ? documentsHtml(catalog) : skeleton(3);
  $('ask-recent-memories').innerHTML = catalog ? memoriesHtml(catalog) : skeleton(3);
  $('ask-suggest').innerHTML =
    chipRow('Gợi ý từ kho', catalog?.entities ?? []) +
    chipRow(
      'Đã hỏi gần đây',
      recentQuestions(catalog?.identity ?? ''),
      '<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-forget>Xoá lịch sử</button>',
    );
}

// ---------- Empty store ----------

/** Nothing can be asked yet: no indexed file and no memory. */
export function isEmptyStore(catalog: Catalog): boolean {
  return catalog.summary !== null && !catalog.summary.indexed_files && !catalog.summary.memories;
}

/** A card that leads to `href`, or a button (data-web) when there is none. */
function startCard(href: string, iconName: IconName, title: string, text: string): string {
  const [open, close] = href ? [`a href="${href}"`, 'a'] : ['button type="button" data-web', 'button'];
  return `<${open} class="ds-card ask-start">
    <span class="ml-filetile ml-filetile--md ask-start__icon" aria-hidden="true">${icon(iconName, { size: 18 })}</span>
    <span class="ds-text-title-3-em">${title}</span>
    <span class="ds-text-callout ds-fg-secondary">${text}</span>
  </${close}>`;
}

export function renderOnboarding(catalog: Catalog): void {
  const { processing, files } = catalog.summary!;
  const waiting = processing
    ? `${processing} tệp đang được lập chỉ mục.`
    : files
      ? `Kho có ${files} tệp nhưng chưa tệp nào vào chỉ mục.`
      : '';
  const cards =
    catalog.role === 'viewer'
      ? '<p class="ds-text-title-3 ds-fg-secondary">Tài khoản của bạn chỉ xem được. Hãy nhờ người có quyền sửa thêm tệp hoặc ký ức.</p>'
      : `<div class="ask-start__grid">
          ${startCard(links.drive(), 'upload', 'Tải tệp lên', `Mọi loại tệp. ${catalog.images ? 'Tài liệu, ảnh' : 'Tài liệu'} và mã nguồn được tự đưa vào chỉ mục.`)}
          ${startCard('', 'globe', 'Nạp từ trang web', 'Dán một địa chỉ, chọn độ sâu và lịch tự cập nhật.')}
          ${startCard(links.memory(), 'clock', 'Ghi một ký ức', 'Một câu ngắn về quyết định hay việc cần nhớ là đủ.')}
        </div>`;
  $('ask-onboarding').innerHTML = `
    <span class="ask-start__mark" aria-hidden="true">${icon('folderPlus', { size: 34 })}</span>
    <div>
      <h1 class="ds-text-header-em">Kho tri thức đang trống</h1>
      <p class="ds-text-title-3 ds-fg-secondary ask-lead">Thêm tệp, nạp một trang web hoặc ghi một ký ức. Memory Lab sẽ lập chỉ mục, trích tri thức, rồi bạn hỏi ở đây và nhận đoạn trích kèm nguồn.</p>
    </div>
    ${cards}
    <p class="ds-text-callout ds-fg-secondary">${esc(waiting)} Ô hỏi hiện ra ngay khi kho có tệp đã lập chỉ mục hoặc ký ức đầu tiên.</p>`;
}
