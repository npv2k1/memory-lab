/**
 * Theme setting `mlab_theme`: auto (follow the OS, live), light or dark.
 * The inline script in pages/index.astro applies it before first paint; keep the two in step.
 */
export type Theme = 'auto' | 'light' | 'dark';

const KEY = 'mlab_theme';
const osDark = () => window.matchMedia('(prefers-color-scheme: dark)');

export function getTheme(): Theme {
  const saved = localStorage.getItem(KEY);
  return saved === 'light' || saved === 'dark' ? saved : 'auto';
}

function apply(): void {
  const theme = getTheme();
  const resolved = theme === 'auto' ? (osDark().matches ? 'dark' : 'light') : theme;
  document.documentElement.dataset.theme = resolved;
}

export function setTheme(theme: Theme): void {
  localStorage.setItem(KEY, theme);
  apply();
}

/** Call once at start-up. */
export function initTheme(): void {
  apply();
  osDark().addEventListener('change', apply);
}
