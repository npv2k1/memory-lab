/** HTML of the Ký ức timeline. All text from the API is escaped here. */
import { esc } from '../core/dom';
import { daysAgo, formatDateTime, formatTime, toDate } from '../core/format';
import { icon } from '../ui/icons';
import type { MemoryRecord } from './askData';

const MAX_ENTITIES = 6;

export const entityKey = (entity: MemoryRecord['entities'][number]) => entity.normalized_name || entity.name.toLowerCase();

/** "Hôm nay", "Hôm qua", "Tuần này", then one group per month. Records come newest first. */
function groupLabel(date: Date): string {
  if (Number.isNaN(date.getTime())) return 'Trước đó';
  const days = daysAgo(date);
  if (days <= 0) return 'Hôm nay';
  if (days === 1) return 'Hôm qua';
  if (days <= 7) return 'Tuần này';
  return `Tháng ${date.getMonth() + 1}/${date.getFullYear()}`;
}

/** The time, with the day under it when the group does not already say which day. */
function timeHtml(date: Date): string {
  if (Number.isNaN(date.getTime())) return '';
  const day = daysAgo(date) > 1 ? `<span>${date.getDate()}/${date.getMonth() + 1}</span>` : '';
  return `<time datetime="${date.toISOString()}" title="${esc(formatDateTime(date))}">${esc(formatTime(date))}${day}</time>`;
}

function rowHtml(record: MemoryRecord, expanded: boolean): string {
  const entities = record.entities
    .slice(0, MAX_ENTITIES)
    .map((e) => `<button type="button" class="ds-chip entity-chip" data-jump-entity="${esc(entityKey(e))}">${esc(e.name)}</button>`);
  const tags = record.tags.map((tag) => `<span class="ds-chip">#${esc(tag)}</span>`);
  return `<article class="ml-row memory-card${expanded ? ' is-expanded' : ''}" data-id="${esc(record.id)}">
    <span class="mem-time ds-text-callout-em ds-fg-secondary">${timeHtml(toDate(record.timestamp))}</span>
    <div class="mem-body">
      <p class="memory-content">${esc(record.content)}</p>
      <button type="button" class="mem-more" data-more aria-expanded="${expanded}" hidden>${expanded ? 'Thu gọn' : 'Xem đầy đủ'}</button>
      <div class="ds-cluster mem-chips">
        ${entities.join('')}${tags.join('')}
        <span class="ds-text-callout ds-fg-secondary mem-session" title="${esc(record.session_id)}">phiên ${esc(record.session_id)}</span>
      </div>
    </div>
    <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-menu aria-haspopup="menu" aria-label="Tuỳ chọn ký ức">${icon('dots', { size: 16 })}</button>
  </article>`;
}

export function timelineHtml(records: MemoryRecord[], expanded: Set<string>): string {
  const groups = new Map<string, MemoryRecord[]>();
  for (const record of records) {
    const label = groupLabel(toDate(record.timestamp));
    const group = groups.get(label);
    if (group) group.push(record);
    else groups.set(label, [record]);
  }
  return Array.from(groups, ([label, items]) => {
    return `<section class="mem-group">
      <h2 class="ml-section-label">${esc(label)} · ${items.length}</h2>
      <div class="ml-group">${items.map((r) => rowHtml(r, expanded.has(r.id))).join('')}</div>
    </section>`;
  }).join('');
}

/** Show "Xem đầy đủ" only where the text is actually cut off. */
export function markClipped(root: HTMLElement): void {
  for (const row of root.querySelectorAll<HTMLElement>('.memory-card')) {
    const text = row.querySelector<HTMLElement>('.memory-content')!;
    row.querySelector<HTMLElement>('[data-more]')!.hidden =
      !row.classList.contains('is-expanded') && text.scrollHeight <= text.clientHeight + 1;
  }
}
