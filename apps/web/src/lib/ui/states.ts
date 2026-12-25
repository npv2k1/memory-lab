/** Empty, error and loading blocks as HTML strings. All text is escaped here. */
import { esc } from '../core/dom';
import { icon, type IconName } from './icons';

export function emptyState({
  title,
  description = '',
  iconName,
  action,
}: {
  title: string;
  description?: string;
  iconName?: IconName;
  action?: { label: string; href: string };
}): string {
  return `<div class="ds-empty">
    ${iconName ? `<span class="ds-empty__icon">${icon(iconName, { size: 24 })}</span>` : ''}
    <div class="ds-empty__title">${esc(title)}</div>
    ${description ? `<p class="ds-empty__desc">${esc(description)}</p>` : ''}
    ${action ? `<a class="ds-btn ds-btn--primary" href="${esc(action.href)}">${esc(action.label)}</a>` : ''}
  </div>`;
}

/** With `retry`, bind the click on [data-retry] yourself. */
export function errorState(title: string, error: unknown, { retry = false } = {}): string {
  const message = error instanceof Error ? error.message : String(error);
  return `<div class="ds-empty" role="alert">
    <span class="ds-empty__icon">${icon('warning', { size: 24 })}</span>
    <div class="ds-empty__title">${esc(title)}</div>
    <p class="ds-empty__desc">${esc(message)}</p>
    ${retry ? '<button type="button" class="ds-btn ds-btn--secondary" data-retry>Thử lại</button>' : ''}
  </div>`;
}

export function skeleton(rows = 3): string {
  return `<div class="ds-stack" role="status" aria-label="Đang tải">${'<span class="ds-skeleton ds-skeleton--rect" style="block-size:44px"></span>'.repeat(rows)}</div>`;
}
