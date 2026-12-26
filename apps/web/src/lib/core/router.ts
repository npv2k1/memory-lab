/** Hash router: the address is the only record of which screen is open. */
import { enterEntry, startScroll } from './scroll';

export type ScreenName =
  | 'ask' | 'drive' | 'filePreview' | 'index' | 'docDetail' | 'explore' | 'memory' | 'trash' | 'settings'
  | 'devPipeline' | 'devAtlas' | 'devEval' | 'devLogs';
export type ExploreView = 'chu-de' | 'do-thi' | 'bang';
export type DevTool = 'pipeline' | 'atlas' | 'eval' | 'logs';

export type Route = {
  name: ScreenName;
  folderId?: string;
  docId?: string;
  view?: ExploreView; // absent for "#/tri-thuc"
  query: URLSearchParams;
};

type QueryValue = string | number | null | undefined;

function withQuery(path: string, params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') search.set(name, String(value));
  }
  return search.size ? `${path}?${search}` : path;
}

const seg = encodeURIComponent;

/** Build every in-app href here, so the URL shapes live in one place. */
export const links = {
  ask: (p: { q?: string; phamVi?: 'tep' | 'ky-uc' | ''; tep?: string; bank?: string } = {}) =>
    withQuery('#/hoi', { q: p.q, 'pham-vi': p.phamVi, tep: p.tep, bank: p.bank }),
  drive: () => '#/tep',
  folder: (folderId: string) => `#/tep/thu-muc/${seg(folderId)}`,
  preview: (docId: string, p: { v?: string; doan?: number } = {}) => withQuery(`#/tep/xem/${seg(docId)}`, p),
  index: () => '#/chi-muc',
  doc: (docId: string, p: { v?: string; doan?: number } = {}) => withQuery(`#/chi-muc/${seg(docId)}`, p),
  explore: (view: ExploreView = 'chu-de', entity?: string) => withQuery(`#/tri-thuc/${view}`, { 'thuc-the': entity }),
  memory: () => '#/ky-uc',
  trash: () => '#/thung-rac',
  settings: () => '#/cai-dat',
  dev: (tool: DevTool) => `#/dev/${tool}`,
};

const DEV_SCREENS: Record<DevTool, ScreenName> = { pipeline: 'devPipeline', atlas: 'devAtlas', eval: 'devEval', logs: 'devLogs' };

/** null when the hash is not a route of the app. */
export function parseRoute(hash: string): Route | null {
  const [path, search = ''] = hash.replace(/^#\/?/, '').split('?');
  const query = new URLSearchParams(search);
  let parts: string[];
  try {
    parts = path.split('/').filter(Boolean).map(decodeURIComponent);
  } catch {
    return null; // malformed %-escape
  }
  const [first, second, third] = parts;
  const route = (name: ScreenName, extra: Partial<Route> = {}): Route => ({ name, query, ...extra });

  if (!first || first === 'hoi') return route('ask');
  if (first === 'tep') {
    if (second === 'thu-muc' && third) return route('drive', { folderId: third });
    if (second === 'xem' && third) return route('filePreview', { docId: third });
    return second ? null : route('drive');
  }
  if (first === 'chi-muc') return second ? route('docDetail', { docId: second }) : route('index');
  if (first === 'tri-thuc') {
    const view = second === 'chu-de' || second === 'do-thi' || second === 'bang' ? second : undefined;
    return route('explore', { view });
  }
  if (first === 'ky-uc') return route('memory');
  if (first === 'thung-rac') return route('trash');
  if (first === 'cai-dat') return route('settings');
  if (first === 'dev' && Object.hasOwn(DEV_SCREENS, second ?? '')) return route(DEV_SCREENS[second as DevTool]);
  return null;
}

let onRoute: (route: Route) => void = () => {};

export function currentRoute(): Route {
  return parseRoute(location.hash) ?? { name: 'ask', query: new URLSearchParams() };
}

function dispatch(): void {
  const route = parseRoute(location.hash);
  if (!route) return navigate(links.ask(), { replace: true });
  enterEntry();
  onRoute(route);
}

/**
 * Go to an app href. The screen is shown before this returns. Going to the current address shows it again.
 * `replace` keeps the history entry (filters, redirects).
 */
export function navigate(href: string, { replace = false } = {}): void {
  if (href !== location.hash) {
    // A replaced entry is still the same entry: keep its state (scroll mark, selection).
    if (replace) history.replaceState(history.state, '', href);
    else history.pushState(null, '', href);
  }
  dispatch();
}

export function startRouter(handler: (route: Route) => void): void {
  onRoute = handler;
  startScroll();
  // Fires for <a href="#/..."> clicks and for back/forward; navigate() does not trigger it.
  window.addEventListener('hashchange', dispatch);
  if (!location.hash) history.replaceState(null, '', links.ask());
  dispatch();
}
