/**
 * Window scroll per history entry. The router calls `enterEntry` on every route; a screen calls
 * `restoreScroll` once its content is on the page.
 */
const KEY = 'mlabKey'; // in history.state, next to whatever a screen keeps there
const STORE = 'mlab_scroll';

const positions = new Map<string, number>();
let current = '';
let pending: number | null = null; // where to go back to, until restored or the user takes over

/** Mark the current entry, keeping the rest of its state. */
function stamp(key: string): void {
  history.replaceState({ ...history.state, [KEY]: key }, '');
}

/** Called with the address already changed. An entry seen before means Back, Forward or reload. */
export function enterEntry(): void {
  const known: string | undefined = history.state?.[KEY];
  if (known && known === current) return; // same entry: a replace, or the same link again
  const key = known ?? Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
  if (!known) stamp(key);
  current = key;
  pending = known ? (positions.get(key) ?? null) : null;
  window.scrollTo({ top: 0, behavior: 'instant' });
}

export function restoreScroll(): void {
  if (pending === null) return;
  window.scrollTo({ top: pending, behavior: 'instant' });
  pending = null;
}

/** Start recording. Not done on import: Astro also loads this module on the server, through core/router. */
export function startScroll(): void {
  history.scrollRestoration = 'manual';
  for (const [key, top] of JSON.parse(sessionStorage.getItem(STORE) ?? '[]')) positions.set(key, top);

  // While a restore is pending the page is still loading: its scroll position says nothing.
  window.addEventListener('scroll', () => {
    if (pending === null && current) positions.set(current, window.scrollY);
  }, { passive: true });

  for (const type of ['wheel', 'touchstart', 'pointerdown', 'keydown']) {
    window.addEventListener(type, () => (pending = null), { passive: true, capture: true });
  }

  // A screen that replaced history.state without keeping it must not lose the mark before we leave.
  document.addEventListener('click', (ev) => {
    if ((ev.target as Element).closest?.('a[href^="#/"]') && current && history.state?.[KEY] !== current) stamp(current);
  }, true);

  window.addEventListener('pagehide', () => {
    sessionStorage.setItem(STORE, JSON.stringify([...positions].slice(-50)));
  });
}
