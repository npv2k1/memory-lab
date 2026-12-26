/** Toasts in #toast-rack (rendered by the page). */
import { icon, type IconName } from './icons';

export type ToastKind = 'info' | 'ok' | 'err';
export type ToastOptions = { title?: string; action?: { label: string; onClick: () => void }; duration?: number };

const KINDS: Record<ToastKind, { variant: string; icon: IconName }> = {
  info: { variant: 'info', icon: 'clock' },
  ok: { variant: 'success', icon: 'checkCircle' },
  err: { variant: 'error', icon: 'errorCircle' },
};

export function toast(message: string, kind: ToastKind = 'info', { title, action, duration }: ToastOptions = {}): void {
  const rack = document.getElementById('toast-rack')!;
  while (rack.children.length >= 3) rack.firstElementChild!.remove();

  const item = document.createElement('div');
  item.className = `ds-toast ds-toast--${KINDS[kind].variant}`;
  if (kind === 'err') item.setAttribute('role', 'alert');
  item.innerHTML = `${icon(KINDS[kind].icon, { size: 18, className: 'ds-toast__icon' })}<div class="ds-toast__content"></div>`;
  const content = item.querySelector('.ds-toast__content')!;
  for (const [cls, text] of [['ds-toast__title', title], ['ds-toast__message', message]]) {
    if (!text) continue;
    const line = document.createElement('div');
    line.className = cls!;
    line.textContent = text;
    content.append(line);
  }
  if (action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'ds-btn ds-btn--ghost ds-btn--sm ds-toast__action';
    button.textContent = action.label;
    button.addEventListener('click', () => {
      item.remove();
      action.onClick();
    });
    item.append(button);
  }
  rack.append(item);
  // Re-show so the rack is the top-most layer, above a dialog opened after it.
  if (rack.matches(':popover-open')) rack.hidePopover();
  rack.showPopover();
  window.setTimeout(() => item.remove(), duration ?? (action ? 8000 : kind === 'err' ? 5000 : 3000));
}
