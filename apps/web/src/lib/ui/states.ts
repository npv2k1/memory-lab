/** Empty, error and loading blocks as HTML strings. All text is escaped here. */
import { ApiError } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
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

/** What to say when the server refuses: its own English reason helps nobody. */
const REFUSED: Record<number, [title: string, message: string]> = {
  401: ['Cần đăng nhập', 'Máy chủ yêu cầu khoá API. Nhập khoá trong Cài đặt để tiếp tục.'],
  403: ['Không có quyền truy cập', 'Tài khoản hiện tại không được phép xem hoặc thay đổi mục này.'],
};

/**
 * With `retry`, bind the click on [data-retry] yourself. On 401 the retry button is a link to Cài đặt
 * instead; a hidden [data-retry] stays so that the binding still finds it.
 */
export function errorState(title: string, error: unknown, { retry = false } = {}): string {
  const status = error instanceof ApiError ? error.status : 0;
  const [heading, message] = REFUSED[status] ?? [title, error instanceof Error ? error.message : String(error)];
  let action = retry ? '<button type="button" class="ds-btn ds-btn--secondary" data-retry>Thử lại</button>' : '';
  if (status === 401) {
    action = `<a class="ds-btn ds-btn--primary" href="${links.settings()}">Mở Cài đặt</a>${retry ? '<button type="button" data-retry hidden></button>' : ''}`;
  }
  return `<div class="ds-empty" role="alert">
    <span class="ds-empty__icon">${icon('warning', { size: 24 })}</span>
    <div class="ds-empty__title">${esc(heading)}</div>
    <p class="ds-empty__desc">${esc(message)}</p>
    ${action}
  </div>`;
}

export function skeleton(rows = 3): string {
  return `<div class="ds-stack" role="status" aria-label="Đang tải">${'<span class="ds-skeleton ds-skeleton--rect" style="block-size:44px"></span>'.repeat(rows)}</div>`;
}
