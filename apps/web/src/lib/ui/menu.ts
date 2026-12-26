/**
 * Drop-down menu anchored to a button: arrow keys, Home/End, Esc, outside click; flips to stay on screen.
 * Follows its anchor on scroll and resize, and closes once the anchor is gone or out of the viewport.
 */

export type MenuItem =
  | 'divider'
  | { label: string; onSelect?: () => void; href?: string; destructive?: boolean; disabled?: boolean };

let closeOpen: (() => void) | null = null;
let openAnchor: HTMLElement | null = null;

/** Opening the menu of the anchor that is already open closes it. Returns close(). */
export function openMenu(anchor: HTMLElement, items: MenuItem[]): () => void {
  const reopening = openAnchor === anchor;
  closeOpen?.();
  if (reopening) return () => {};

  const panel = document.createElement('div');
  panel.className = 'ds-menu__panel';
  panel.setAttribute('role', 'menu');
  panel.setAttribute('popover', 'manual'); // top layer: not clipped, and works inside a modal dialog

  for (const item of items) {
    if (item === 'divider') {
      const line = document.createElement('div');
      line.className = 'ds-menu__divider';
      line.setAttribute('role', 'separator');
      panel.append(line);
      continue;
    }
    const entry = document.createElement(item.href && !item.disabled ? 'a' : 'button');
    entry.className = `ds-menu__item${item.destructive ? ' ds-menu__item--destructive' : ''}`;
    entry.setAttribute('role', 'menuitem');
    entry.tabIndex = -1;
    entry.textContent = item.label;
    if (entry instanceof HTMLAnchorElement) entry.href = item.href!;
    else {
      entry.type = 'button';
      entry.disabled = Boolean(item.disabled);
    }
    entry.addEventListener('click', () => {
      // A link must still be in the document when the browser follows it.
      if (item.href) setTimeout(() => close(true));
      else close(true);
      item.onSelect?.();
    });
    panel.append(entry);
  }

  const enabled = () => Array.from(panel.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)'));
  const focusAt = (index: number) => {
    const list = enabled();
    list[(index + list.length) % list.length]?.focus();
  };

  const onKey = (ev: KeyboardEvent) => {
    const index = enabled().indexOf(document.activeElement as HTMLElement);
    const moves: Record<string, number> = { ArrowDown: index + 1, ArrowUp: index < 0 ? -1 : index - 1, Home: 0, End: -1 };
    if (ev.key in moves) {
      ev.preventDefault();
      focusAt(moves[ev.key]);
    } else if (ev.key === 'Escape') {
      ev.preventDefault(); // or a surrounding dialog closes too
      ev.stopPropagation();
      close(true);
    } else if (ev.key === 'Tab') {
      close(true);
    }
  };
  const onPointer = (ev: PointerEvent) => {
    const target = ev.target as Node;
    if (!panel.contains(target) && !anchor.contains(target)) close(false);
  };
  // Below the anchor, right edges aligned; above it when there is no room below.
  const place = () => {
    const at = anchor.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = panel;
    const fitsBelow = at.bottom + 6 + height <= window.innerHeight - 8;
    const top = fitsBelow || at.top - 6 - height < 8 ? at.bottom + 6 : at.top - 6 - height;
    const left = at.right - width >= 8 ? at.right - width : at.left;
    panel.style.top = `${Math.max(8, Math.min(top, window.innerHeight - 8 - height))}px`;
    panel.style.left = `${Math.max(8, Math.min(left, window.innerWidth - 8 - width))}px`;
  };
  const onMove = (ev: Event) => {
    if (ev.target instanceof Node && panel.contains(ev.target)) return; // the menu scrolling itself; resize targets window
    const at = anchor.getBoundingClientRect();
    const seen = at.height > 0 && at.bottom > 0 && at.right > 0 && at.top < window.innerHeight && at.left < window.innerWidth;
    if (anchor.isConnected && seen) place();
    else close(false);
  };
  const onRoute = () => close(false);

  function close(refocus: boolean) {
    if (!panel.isConnected) return;
    panel.remove();
    anchor.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', onPointer, true);
    window.removeEventListener('resize', onMove);
    window.removeEventListener('scroll', onMove, true);
    window.removeEventListener('hashchange', onRoute);
    closeOpen = null;
    openAnchor = null;
    if (refocus && anchor.isConnected) anchor.focus();
  }

  (anchor.closest('dialog') ?? document.body).append(panel);
  panel.showPopover();
  panel.addEventListener('keydown', onKey);
  anchor.setAttribute('aria-haspopup', 'menu');
  anchor.setAttribute('aria-expanded', 'true');

  place();

  document.addEventListener('pointerdown', onPointer, true);
  window.addEventListener('resize', onMove);
  window.addEventListener('scroll', onMove, true);
  window.addEventListener('hashchange', onRoute);
  closeOpen = () => close(false);
  openAnchor = anchor;
  focusAt(0);
  return () => close(false);
}
