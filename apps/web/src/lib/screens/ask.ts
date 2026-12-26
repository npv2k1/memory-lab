/** Hỏi: one search over files and memories. The address holds the question and the filters. */
import { ApiError, apiFetch } from '../core/api';
import { $, $input, $select, delegate } from '../core/dom';
import { links, navigate, type Route } from '../core/router';
import { getSpace, isDevMode } from '../core/store';
import { checkHealth } from '../shell';
import { openWebSheet } from '../ui/webSheet';
import {
  connectionKey,
  hasFilters,
  loadCatalog,
  queryHref,
  readQuery,
  search,
  type Catalog,
  type Query,
  type SearchResponse,
} from './askData';
import { mountDrawer } from './askDrawer';
import { filterLabel, mountFilters } from './askFilters';
import { forgetQuestions, isEmptyStore, rememberQuestion, renderHome, renderOnboarding } from './askHome';
import { errorHtml, loadingHtml, noResultHtml, rank, resultsHtml, summaryText, type Item } from './askResults';

let seq = 0; // a newer show() or search makes older requests stale
let abort: AbortController | null = null;
let unwatch: (() => void) | null = null;
let query: Query = readQuery({ name: 'ask', query: new URLSearchParams() });
let catalog: Catalog | null = null;
let catalogKey = '';
let items: Item[] = [];
let response: SearchResponse | null = null;
let selected = '';
let offline = false; // the sidebar was told the server is gone
let drawer: ReturnType<typeof mountDrawer>;
let renderFilters: () => void = () => {};

const cards = () => Array.from($('ask-results-list').querySelectorAll<HTMLButtonElement>('.result-card'));
const card = (key: string) => cards().find((c) => c.dataset.resKey === key);

function select(key: string): void {
  selected = key;
  for (const c of cards()) {
    if (c.dataset.resKey === key) c.setAttribute('aria-current', 'true');
    else c.removeAttribute('aria-current');
  }
}

function openItem(key: string, options?: { focus?: boolean }): void {
  const item = items.find((i) => i.key === key);
  if (!item) return;
  select(key);
  drawer.open(item, query.q, options);
}

// ---------- Layout ----------
function renderLayout(): void {
  const searching = Boolean(query.q);
  const onboarding = !searching && catalog !== null && isEmptyStore(catalog);
  $('screen-ask').classList.toggle('has-results', searching);
  $('ask-onboarding').hidden = !onboarding;
  $('ask-main').hidden = onboarding;
  $('ask-idle').hidden = searching;
  $('ask-results-wrap').hidden = !searching;
  $('btn-clear-ask').hidden = !searching;
  $('ask-dev-controls').hidden = !isDevMode();
  renderFilters();
  if (onboarding) renderOnboarding(catalog!);
  else if (!searching) renderHome(catalog);
}

async function refreshCatalog(current: number): Promise<void> {
  const loaded = await loadCatalog();
  if (current !== seq) return;
  catalog = loaded;
  renderLayout();
}

// ---------- Search ----------
function showStatus(text: string, busy = false): void {
  $('ask-results-summary').textContent = text;
  $('ask-spinner').hidden = !busy;
}

/** A proxy in front of a stopped API answers 5xx, so ask /health before blaming the search. */
async function isOffline(error: unknown): Promise<boolean> {
  if (error instanceof ApiError && error.status === 0) return true;
  try {
    await apiFetch('/health');
    return false;
  } catch {
    return true;
  }
}

async function runSearch(current: number): Promise<void> {
  abort?.abort();
  abort = new AbortController();
  drawer.close();
  items = [];
  response = null;
  showStatus('Đang tìm trong tài liệu và ký ức…', true);
  $('btn-clear-filters').hidden = true;
  $('ask-results-list').innerHTML = loadingHtml();
  // Outside developer mode the server uses /settings/features.
  const dev: Record<string, string> = isDevMode()
    ? { doc_mode: $select('ask-dev-doc-mode').value, memory_strategy: $select('ask-dev-mem-strategy').value }
    : {};
  try {
    const found = await search(query, dev, abort.signal);
    if (current !== seq) return;
    if (offline) checkHealth();
    offline = false;
    response = found;
    items = rank(found);
    rememberQuestion(query.q);
    renderResults();
    if (items.length && !drawer.isNarrow) openItem(items[0].key);
    else if (items.length) select(items[0].key);
  } catch (error) {
    if (current !== seq || (error as Error).name === 'AbortError') return;
    offline = await isOffline(error);
    if (current !== seq) return;
    showStatus('');
    $('ask-results-list').innerHTML = errorHtml(error as Error, offline);
    if (offline) checkHealth();
  }
}

function renderResults(): void {
  if (!response) return;
  $('btn-clear-filters').hidden = !hasFilters(query) || !items.length;
  if (!items.length) {
    showStatus(`0 kết quả cho “${query.q}”`);
    const names = (['bank', 'tag', 'type', 'tep', 'month'] as const)
      .filter((key) => query[key])
      .map((key) => {
        const value = filterLabel(key, query, catalog);
        return { bank: `bank ${value}`, tag: `nhãn ${value}`, type: `loại ${value}`, tep: `tệp ${value}`, month: value }[key];
      });
    $('ask-results-list').innerHTML = noResultHtml(query, names);
    return;
  }
  showStatus(summaryText(items, response));
  $('ask-results-list').innerHTML = resultsHtml(items, query, response, isDevMode(), selected);
}

/** Every change goes through the address; a new question is a new history entry, a filter is not. */
function apply(next: Query, { replace = true } = {}): void {
  navigate(queryHref(next), { replace });
}

function ask(q: string): void {
  apply({ ...query, q }, { replace: false });
}

// ---------- Keyboard ----------
/** Up and down walk the results; an open drawer follows. */
function onListKey(ev: KeyboardEvent): void {
  const list = cards();
  const index = list.indexOf(document.activeElement as HTMLButtonElement);
  if (index < 0) return;
  const target = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: list.length - 1 }[ev.key];
  if (target === undefined) return;
  ev.preventDefault();
  if (target < 0) return $input('ask-input').focus();
  const next = list[Math.min(target, list.length - 1)];
  next.focus();
  if (drawer.isOpen) openItem(next.dataset.resKey!);
  else select(next.dataset.resKey!);
}

function onEscape(ev: KeyboardEvent): void {
  if (ev.key !== 'Escape' || ev.defaultPrevented || document.querySelector('dialog[open], [role="menu"]')) return;
  if (drawer.isOpen) {
    ev.preventDefault();
    drawer.close();
  } else if ($('ask-results-list').contains(document.activeElement)) {
    $input('ask-input').focus();
  }
}

export function init() {
  drawer = mountDrawer((key) => card(key)?.focus({ preventScroll: true }));
  renderFilters = mountFilters(() => ({ query, catalog }), (next) => apply(next));

  $('ask-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const q = $input('ask-input').value.trim();
    if (q) ask(q);
    else if (query.q) navigate(links.ask());
    else $input('ask-input').focus();
  });
  $input('ask-input').addEventListener('keydown', (ev) => {
    if (ev.key !== 'ArrowDown' || !cards().length || !query.q) return;
    ev.preventDefault();
    cards()[0].focus();
  });
  $('btn-clear-ask').addEventListener('click', () => {
    navigate(links.ask());
    $input('ask-input').focus();
  });
  $('btn-clear-filters').addEventListener('click', () => apply({ ...query, tep: '', bank: '', tag: '', type: '', month: '' }));
  for (const id of ['ask-dev-doc-mode', 'ask-dev-mem-strategy']) {
    $(id).addEventListener('change', () => {
      if (query.q) runSearch(++seq);
    });
  }

  const list = $('ask-results-list');
  list.addEventListener('keydown', onListKey);
  delegate(list, 'click', '.result-card', (button, ev) => {
    // detail 0: activated from the keyboard, so move the focus into the drawer.
    openItem(button.dataset.resKey!, { focus: ev.detail === 0 });
  });
  delegate(list, 'click', '[data-retry]', () => runSearch(++seq));
  delegate(list, 'click', '[data-clear-filters]', () => $('btn-clear-filters').click());
  delegate(list, 'click', '[data-widen]', () => apply({ ...query, scope: 'all', tep: '', tag: '', type: '', month: '' }));

  delegate($('ask-idle'), 'click', '[data-ask]', (button) => ask(button.dataset.ask!));
  delegate($('ask-idle'), 'click', '[data-forget]', () => {
    forgetQuestions();
    renderHome(catalog);
    $input('ask-input').focus();
  });
  delegate($('ask-idle'), 'click', '[data-retry]', () => refreshCatalog(seq));
  delegate($('ask-onboarding'), 'click', '[data-web]', () => {
    const banks = catalog?.spaces.map((space) => space.bank_id) ?? [];
    openWebSheet({ bank: getSpace() ?? '', banks, onSaved: () => navigate(links.index()) });
  });
}

export async function show(route: Route) {
  const current = ++seq;
  const previous = query;
  query = readQuery(route);
  // Text being typed on the home page survives a filter change.
  if (query.q || previous.q) $input('ask-input').value = query.q;
  // Lists cached from another server or tenant must not be drawn.
  if (connectionKey() !== catalogKey) catalog = null;
  catalogKey = connectionKey();
  abort?.abort();
  drawer.close();
  selected = '';
  unwatch ??= drawer.watch();
  window.addEventListener('keydown', onEscape); // the same function is only added once

  if (query.q) showStatus('Đang tìm trong tài liệu và ký ức…', true);
  renderLayout();
  if (query.tep && !query.q) $input('ask-input').focus();
  const loading = refreshCatalog(current);
  if (query.q) await runSearch(current);
  await loading;
}

export function hide() {
  seq++;
  abort?.abort();
  drawer.close();
  unwatch?.();
  unwatch = null;
  window.removeEventListener('keydown', onEscape);
}
