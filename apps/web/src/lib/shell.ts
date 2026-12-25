/** Everything around the screens: sidebar counts and connection state, mobile menu, global shortcuts. */
import { apiFetch, hasAuth, openUrl } from './core/api';
import { $, $input, delegate } from './core/dom';
import { formatNumber } from './core/format';
import { currentRoute, links, navigate } from './core/router';
import { getSummary, isDevMode, subscribe } from './core/store';
import { toast } from './ui/toast';

export async function checkHealth(): Promise<void> {
  let ok = true;
  try {
    await apiFetch('/health');
  } catch {
    ok = false;
  }
  $('conn-dot').className = `ml-conn__dot ${ok ? 'is-ok' : 'is-err'}`;
  $('conn-label').textContent = ok ? 'Đã kết nối API' : 'Mất kết nối API';
}

function renderSidebar() {
  const summary = getSummary();
  const counts = {
    'nav-badge-files': summary?.files,
    'nav-badge-docs': summary?.indexed_files,
    'nav-badge-memory': summary?.memories,
    'nav-badge-trash': summary?.trash,
  };
  for (const [id, value] of Object.entries(counts)) $(id).textContent = value === undefined ? '' : formatNumber(value);
  $('nav-dev-section').hidden = !isDevMode();
}

export function setMenuOpen(open: boolean): void {
  $('sidebar').classList.toggle('is-open', open);
  $('btn-nav-menu').setAttribute('aria-expanded', String(open));
}

function focusSearch() {
  setMenuOpen(false);
  if (currentRoute().name !== 'ask') navigate(links.ask()); // shows the screen before returning
  $input('ask-input').focus();
  $input('ask-input').select();
}

export function initShell(): void {
  subscribe(renderSidebar);
  renderSidebar();
  checkHealth();

  $('btn-nav-menu').addEventListener('click', () => setMenuOpen(!$('sidebar').classList.contains('is-open')));
  $('btn-nav-search').addEventListener('click', focusSearch);

  window.addEventListener('keydown', (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'k') {
      if (document.querySelector('dialog[open]')) return;
      ev.preventDefault();
      focusSearch();
    }
    if (ev.key === 'Escape') setMenuOpen(false);
  });

  // A plain link cannot send the API key, so fetch the file with it and open the result.
  delegate(document, 'click', 'a[data-source-link]', (element, ev) => {
    if (!hasAuth()) return;
    ev.preventDefault();
    const link = element as HTMLAnchorElement;
    openUrl(link.href, { newTab: Boolean(link.target), filename: link.download }).catch((err) =>
      toast(`Không thể mở tệp gốc: ${err.message}`, 'err'),
    );
  });
}
