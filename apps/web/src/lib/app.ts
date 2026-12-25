/** Entry point of the page: start the shell and the screens, then follow the address. */
import { $ } from './core/dom';
import { links, navigate, startRouter, type Route, type ScreenName } from './core/router';
import { isDevMode, refreshSummary, subscribe } from './core/store';
import { initTheme } from './core/theme';
import { initShell, setMenuOpen } from './shell';

import * as ask from './screens/ask';
import * as devAtlas from './screens/devAtlas';
import * as devEval from './screens/devEval';
import * as devLogs from './screens/devLogs';
import * as devPipeline from './screens/devPipeline';
import * as docDetail from './screens/docDetail';
import * as drive from './screens/drive';
import * as explore from './screens/explore';
import * as filePreview from './screens/filePreview';
import * as index from './screens/index';
import * as memory from './screens/memory';
import * as settings from './screens/settings';
import * as trash from './screens/trash';

type Screen = {
  module: { init(): void; show(route: Route): void; hide(): void };
  section: string; // id of its <section>
  nav: string; // data-screen of the sidebar entry to mark
};

const SCREENS: Record<ScreenName, Screen> = {
  ask: { module: ask, section: 'screen-ask', nav: 'ask' },
  drive: { module: drive, section: 'screen-drive', nav: 'drive' },
  filePreview: { module: filePreview, section: 'screen-file-preview', nav: 'drive' },
  index: { module: index, section: 'screen-docs', nav: 'docs' },
  docDetail: { module: docDetail, section: 'screen-doc-detail', nav: 'docs' },
  explore: { module: explore, section: 'screen-explore', nav: 'explore' },
  memory: { module: memory, section: 'screen-memory', nav: 'memory' },
  trash: { module: trash, section: 'screen-trash', nav: 'trash' },
  settings: { module: settings, section: 'screen-settings', nav: 'settings' },
  devPipeline: { module: devPipeline, section: 'screen-dev-pipeline', nav: 'dev-pipeline' },
  devAtlas: { module: devAtlas, section: 'screen-dev-atlas', nav: 'dev-atlas' },
  devEval: { module: devEval, section: 'screen-dev-eval', nav: 'dev-eval' },
  devLogs: { module: devLogs, section: 'screen-dev-logs', nav: 'dev-logs' },
};

let active: Screen | null = null;

function showRoute(route: Route) {
  if (route.name.startsWith('dev') && !isDevMode()) return navigate(links.ask(), { replace: true });
  const next = SCREENS[route.name];
  if (next !== active) {
    active?.module.hide();
    for (const screen of Object.values(SCREENS)) $(screen.section).hidden = screen !== next;
    document.querySelector('.ml-root')!.classList.toggle('is-bare', route.name === 'filePreview');
    for (const link of document.querySelectorAll<HTMLElement>('.ml-nav-item[data-screen]')) {
      if (link.dataset.screen === next.nav) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    window.scrollTo({ top: 0, behavior: 'instant' });
    active = next;
  }
  setMenuOpen(false);
  next.module.show(route);
  refreshSummary();
}

initTheme();
initShell();
for (const screen of Object.values(SCREENS)) screen.module.init();
// Developer mode switched off while a developer screen is open.
subscribe(() => {
  if (active?.nav.startsWith('dev-') && !isDevMode()) navigate(links.ask(), { replace: true });
});
startRouter(showRoute);
