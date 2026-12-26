/** The result area of the Hỏi screen: ranked passages, and the loading, empty and error states. */
import { ApiError, apiBase } from '../core/api';
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { links } from '../core/router';
import { fileTile } from '../ui/fileTile';
import { icon } from '../ui/icons';
import { errorState } from '../ui/states';
import { effectiveScope, hasFilters, type DocumentHit, type MemoryHit, type Query, type SearchResponse } from './askData';
import { excerpt, highlight, memoryTime } from './askText';

export type Item = { key: string; number: number; strength: number } & (
  | { kind: 'document'; hit: DocumentHit }
  | { kind: 'memory'; hit: MemoryHit }
);

/**
 * Documents and memories are scored on different scales, so each hit is measured against the best of
 * its own kind: `strength` (0..1) is relative to this answer, not an absolute confidence.
 */
export function rank(response: SearchResponse): Item[] {
  const relative = <T extends { score: number }>(hits: T[]) => {
    const best = Math.max(...hits.map((h) => h.score), 0);
    return hits.map((hit) => ({ hit, strength: best > 0 ? Math.max(0, hit.score / best) : 0 }));
  };
  const items = [
    ...relative(response.documents).map((x) => ({ kind: 'document' as const, key: `doc:${x.hit.chunk.id}`, ...x })),
    ...relative(response.memories).map((x) => ({ kind: 'memory' as const, key: `mem:${x.hit.record.id}`, ...x })),
  ];
  items.sort((a, b) => b.strength - a.strength); // stable: documents first on a tie, each kind in server order
  return items.map((item, i) => ({ ...item, number: i + 1 }) as Item);
}

function relevanceHtml(strength: number): string {
  const lit = Math.max(1, Math.min(5, Math.round(strength * 5)));
  const label = `Mức độ phù hợp ${lit} trên 5, so với kết quả đầu`;
  const bars = [4, 6, 8, 10, 12].map((h, i) => `<span class="ask-bar-step${i < lit ? ' is-lit' : ''}" style="block-size:${h}px"></span>`);
  return `<span class="relevance-bars" role="img" title="${label}" aria-label="${label}">${bars.join('')}</span>`;
}

/** Developer mode: the raw numbers behind the order. */
function scoresHtml(item: Item, response: SearchResponse): string {
  const strategy = item.kind === 'document' ? `doc_mode ${response.doc_mode}` : `strategy ${response.memory_strategy}`;
  const parts = Object.entries(item.hit.score_breakdown).map(([name, value]) => `${name} ${value.toFixed(3)}`);
  return `<span class="ask-card__dev ml-code">score ${item.hit.score.toFixed(3)} · ${esc(strategy)}${parts.length ? ` · ${esc(parts.join(' · '))}` : ''}</span>`;
}

function chipsHtml(names: string[]): string {
  if (!names.length) return '';
  return `<span class="ds-cluster ask-chips">${names.slice(0, 5).map((n) => `<span class="ds-chip">${esc(n)}</span>`).join('')}</span>`;
}

function cardHtml(item: Item, query: Query, response: SearchResponse, dev: boolean, selected: string): string {
  let tile: string;
  let name: string;
  let title: string;
  let text: string;
  let chips: string[];
  if (item.kind === 'document') {
    const { hit } = item;
    const extension = hit.filename.includes('.') ? hit.filename.slice(hit.filename.lastIndexOf('.') + 1) : '';
    tile = fileTile(extension);
    title = [hit.filename, hit.heading].filter(Boolean).join(' › ');
    name = esc(hit.filename) + (hit.heading ? ` <span class="ask-card__heading">› ${esc(hit.heading)}</span>` : '');
    text = hit.chunk.text;
    chips = hit.entities.map((e) => e.name);
  } else {
    const { record } = item.hit;
    tile = `<span class="ml-filetile" aria-hidden="true">${icon('clock', { size: 13 })}</span>`;
    title = `Ký ức · ${memoryTime(record.timestamp)} · phiên ${record.session_id}`;
    name = esc(title);
    text = record.content;
    chips = record.entities.map((e) => e.name);
  }
  return `<li>
    <button type="button" class="ds-card result-card" data-res-key="${esc(item.key)}"${item.key === selected ? ' aria-current="true"' : ''}>
      <span class="ask-card__head">
        <span class="ask-cite" aria-label="Trích dẫn ${item.number}">${item.number}</span>
        ${tile}
        <span class="ask-card__name ds-truncate" title="${esc(title)}">${name}</span>
        ${relevanceHtml(item.strength)}
      </span>
      <span class="result-excerpt">${highlight(excerpt(text, query.q), query.q)}</span>
      ${chipsHtml(chips)}
      ${dev ? scoresHtml(item, response) : ''}
    </button>
  </li>`;
}

export function resultsHtml(items: Item[], query: Query, response: SearchResponse, dev: boolean, selected: string): string {
  return `<ol class="ask-cards">${items.map((item) => cardHtml(item, query, response, dev, selected)).join('')}</ol>`;
}

export function summaryText(items: Item[], response: SearchResponse): string {
  const parts = [`${formatNumber(items.length)} kết quả`, `${formatNumber(Math.round(response.latency_ms))} ms`];
  if (items.some((i) => i.kind === 'document')) parts.push('bản mới nhất của mỗi tệp');
  if (items.every((i) => i.hit.low_confidence)) parts.push('không có đoạn nào khớp chắc chắn');
  return parts.join(' · ');
}

export function loadingHtml(): string {
  const card = (widths: number[], first: number) =>
    `<div class="ds-card ask-skeleton"><span class="ds-skeleton ds-skeleton--title" style="inline-size:${first}%"></span>${widths
      .map((w) => `<span class="ds-skeleton ds-skeleton--text" style="inline-size:${w}%"></span>`)
      .join('')}</div>`;
  return `<div class="ds-stack" aria-hidden="true">${card([100, 85, 40], 55)}${card([100, 70], 45)}${card([90], 60)}</div>`;
}

export function noResultHtml(query: Query, filterNames: string[]): string {
  const scope = effectiveScope(query);
  const limits = [...filterNames, ...(scope === 'documents' ? ['chỉ tài liệu'] : []), ...(scope === 'memory' ? ['chỉ ký ức'] : [])];
  const other = scope === 'documents' ? 'Tìm cả ký ức' : 'Tìm cả tài liệu';
  const description = limits.length
    ? `Đang lọc theo ${limits.join(' và ')}. Thử bỏ bộ lọc hoặc mở rộng phạm vi tìm.`
    : 'Thử từ khoá ngắn hơn, hoặc thêm tệp mới vào kho.';
  return `<div class="ds-empty ask-noresult">
    <span class="ds-empty__icon">${icon('searchOff', { size: 22 })}</span>
    <h3 class="ds-empty__title">Không tìm thấy đoạn nào khớp</h3>
    <p class="ds-empty__desc">${esc(description)}</p>
    <div class="ds-cluster ask-noresult__actions">
      ${hasFilters(query) ? '<button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-clear-filters>Bỏ bộ lọc</button>' : ''}
      ${scope === 'all' ? '' : `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-widen>${other}</button>`}
    </div>
  </div>`;
}

/** `offline`: the server did not answer at all, which is not the same as refusing the search. */
export function errorHtml(error: Error, offline: boolean): string {
  // Not signed in or not allowed: the shared block says it in Vietnamese and where to go.
  if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
    return errorState('Không thể tìm kiếm', error, { retry: true });
  }
  const title = offline ? 'Không kết nối được máy chủ' : 'Không thể tìm kiếm';
  const description = offline ? `API ở ${apiBase()} không phản hồi. Câu hỏi của bạn vẫn còn trong ô tìm kiếm.` : error.message;
  return `<div class="ds-alert ds-alert--error" role="alert">
      <span class="ds-alert__icon">${icon('errorCircle', { size: 18 })}</span>
      <div class="ds-alert__body">
        <div class="ds-alert__title">${title}</div>
        <p class="ds-alert__desc">${esc(description)}</p>
      </div>
    </div>
    <div class="ds-cluster">
      <button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-retry>Thử lại</button>
      <a class="ds-btn ds-btn--secondary ds-btn--sm" href="${links.settings()}">Mở Cài đặt kết nối</a>
    </div>`;
}
