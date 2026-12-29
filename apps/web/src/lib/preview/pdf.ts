/** PDF pages rendered as they come near, with a text layer and the selected chunk boxed. pdf.js loads on first use. */
import type { PDFDocumentProxy, PDFPageProxy, RenderTask, TextLayer } from 'pdfjs-dist';
import { authHeaders, sourceHref } from '../core/api';
import { esc } from '../core/dom';
import { errorState, skeleton } from '../ui/states';
import { fractions, placeBox } from './boxes';
import { fold, sharedRuns } from './match';
import type { Chunk, Host, Viewer } from './types';

const CSS_UNITS = 96 / 72; // PDF points to CSS pixels
const MAX_CANVAS_PIXELS = 16_000_000; // browsers give up on larger canvases
const STREAM_LIMIT = 10 * 1024 * 1024; // above this, fetch only the ranges that are shown
const ZOOMS = [0.25, 0.5, 0.67, 0.75, 0.9, 1, 1.25, 1.5, 2, 3, 4];

type Page = {
  el: HTMLElement;
  size: { width: number; height: number } | null; // in points
  visible: boolean;
  drawn: number; // zoom it is rendered at, 0 = not rendered
  ready: Promise<void> | null;
  proxy?: PDFPageProxy;
  task?: RenderTask;
  layer?: TextLayer;
};

export function pdfViewer(host: Host): Viewer {
  let dead = false;
  let doc: PDFDocumentProxy | null = null;
  let destroyTask: () => void = () => {};
  let pages: Page[] = [];
  let zoom = 1;
  let mode: 'auto' | 'width' | 'free' = 'auto';
  let current = 0;
  let chunk: Chunk | null = null;
  let chunkPage = -1; // where the chunk was found
  let selectSeq = 0;
  let pageWatcher: IntersectionObserver | null = null;
  let thumbWatcher: IntersectionObserver | null = null;
  let resize: ResizeObserver | null = null;

  host.stage.innerHTML = `<div class="fp-scroll fp-pdf" tabindex="0" role="region" aria-label="Nội dung tệp PDF">
    <p class="fp-pdf__note" role="status" hidden></p><div class="fp-pdf__pages">${skeleton(4)}</div></div>`;
  const scroller = host.stage.querySelector<HTMLElement>('.fp-pdf')!;
  const list = host.stage.querySelector<HTMLElement>('.fp-pdf__pages')!;
  const note = host.stage.querySelector<HTMLElement>('.fp-pdf__note')!;

  host.tools.innerHTML = `
    <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-zoom="-1" aria-label="Thu nhỏ">−</button>
    <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm fp-zoom" data-fit title="Vừa chiều rộng">100%</button>
    <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-zoom="1" aria-label="Phóng to">+</button>
    <span class="fp-bar__rule" aria-hidden="true"></span>
    <label class="ds-text-callout ds-fg-secondary fp-pager">Trang
      <input type="text" inputmode="numeric" class="fp-pager__input" value="1" aria-label="Số trang" /> / <span data-total>…</span></label>`;
  const zoomLabel = host.tools.querySelector<HTMLButtonElement>('[data-fit]')!;
  const pageInput = host.tools.querySelector<HTMLInputElement>('input')!;

  const scaleOf = () => zoom * CSS_UNITS;
  const sizeOf = (page: Page) => page.size ?? pages[0].size!;

  function fitZoom(): number {
    const room = scroller.clientWidth - 48;
    const full = room / (pages[0].size!.width * CSS_UNITS);
    return Math.max(0.1, mode === 'auto' ? Math.min(1, full) : full);
  }

  function place(page: Page) {
    const { width, height } = sizeOf(page);
    page.el.style.width = `${Math.floor(width * scaleOf())}px`;
    page.el.style.height = `${Math.floor(height * scaleOf())}px`;
    page.el.style.setProperty('--total-scale-factor', String(scaleOf()));
    page.el.style.setProperty('--scale-factor', String(scaleOf()));
  }

  function release(page: Page) {
    page.task?.cancel();
    page.layer?.cancel();
    page.task = page.layer = undefined;
    page.drawn = 0;
    page.ready = null;
    const canvas = page.el.querySelector('canvas');
    if (canvas) canvas.width = canvas.height = 0; // free the bitmap now, not at the next collection
    page.el.replaceChildren();
  }

  /** Resolves when the page and its text are on screen. */
  function draw(index: number): Promise<void> {
    const page = pages[index];
    if (page.ready && page.drawn === zoom) return page.ready;
    release(page);
    const at = (page.drawn = zoom);
    const stale = () => dead || page.drawn !== at;
    page.ready = (async () => {
      const proxy = (page.proxy = await doc!.getPage(index + 1));
      if (stale()) return;
      const base = proxy.getViewport({ scale: 1 });
      page.size = { width: base.width, height: base.height };
      place(page);
      const viewport = proxy.getViewport({ scale: scaleOf() });
      const ratio = Math.min(window.devicePixelRatio || 1, Math.sqrt(MAX_CANVAS_PIXELS / (viewport.width * viewport.height)));
      const canvas = document.createElement('canvas');
      canvas.setAttribute('aria-hidden', 'true'); // the text layer is what assistive tech reads
      canvas.width = Math.floor(viewport.width * ratio);
      canvas.height = Math.floor(viewport.height * ratio);
      page.el.append(canvas);
      page.task = proxy.render({ canvas, viewport, transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0] });
      await page.task.promise;
      if (stale()) return;
      const text = document.createElement('div');
      text.className = 'textLayer';
      page.el.append(text);
      const { TextLayer } = await loadPdfjs();
      if (stale()) return;
      page.layer = new TextLayer({ textContentSource: proxy.streamTextContent(), container: text, viewport });
      await page.layer.render();
      if (stale()) return;
      mark(index);
    })().catch((err) => {
      if (stale() || err?.name === 'RenderingCancelledException' || err?.name === 'AbortException') return;
      page.drawn = 0;
      page.ready = null;
      page.el.innerHTML = `<p class="fp-page__error" role="alert">Không vẽ được trang ${index + 1}: ${esc(err.message)}</p>`;
    });
    return page.ready;
  }

  // ---------- Chunk highlight ----------
  type Box = { left: number; top: number; right: number; bottom: number };

  /** Union of the line boxes that touch, so a paragraph gets one frame and two columns get two. */
  function blocks(rects: Box[]): Box[] {
    const out: Box[] = [];
    for (const rect of rects.sort((a, b) => a.top - b.top || a.left - b.left)) {
      const gap = (rect.bottom - rect.top) * 2.2; // a paragraph break or the space under a heading
      const near = out.find((box) => rect.top <= box.bottom + gap && rect.left <= box.right + 24 && rect.right >= box.left - 24);
      if (!near) {
        out.push({ ...rect });
        continue;
      }
      near.left = Math.min(near.left, rect.left);
      near.right = Math.max(near.right, rect.right);
      near.bottom = Math.max(near.bottom, rect.bottom);
    }
    return out;
  }

  /** Rectangles of the chunk in the text layer of a drawn page, relative to the page. */
  function chunkRects(page: Page, needle: string): Box[] {
    const layer = page.el.querySelector('.textLayer');
    if (!layer) return [];
    const nodes: { node: Text; start: number }[] = [];
    let text = '';
    const walker = document.createTreeWalker(layer, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode as Text;
      nodes.push({ node, start: text.length });
      text += node.data;
    }
    const hay = fold(text);
    const origin = page.el.getBoundingClientRect();
    const rects: Box[] = [];
    for (const [from, to] of sharedRuns(hay.text, needle)) {
      const start = hay.from[from];
      const end = hay.to[to - 1];
      for (const { node, start: base } of nodes) {
        const lo = Math.max(start - base, 0);
        const hi = Math.min(end - base, node.data.length);
        if (hi <= lo) continue;
        const range = document.createRange();
        range.setStart(node, lo);
        range.setEnd(node, hi);
        for (const r of range.getClientRects()) {
          if (r.width && r.height) rects.push({ left: r.left - origin.left, top: r.top - origin.top, right: r.right - origin.left, bottom: r.bottom - origin.top });
        }
      }
    }
    return rects;
  }

  /** Frame the selected chunk on this page; a chunk may continue on the page after the one it starts on. */
  function mark(index: number) {
    const page = pages[index];
    page.el.querySelectorAll('.fp-mark').forEach((el) => el.remove());
    if (!chunk || chunkPage < 0) return;
    const badge = `<span class="ds-badge ds-badge--blue fp-mark__badge">Đoạn ${chunk.index + 1}</span>`;
    // Scanned pages have no text to match; the parser says where the chunk is.
    const boxed = chunk.boxes?.filter((box) => box.page === index + 1) ?? [];
    const found = page.size ? fractions(boxed, page.size) : [];
    if (found.length) {
      // Screen readers hear the chunk's place once, on its main page when that one has a frame.
      const spoken = chunk.boxes!.some((box) => box.page === chunk!.main_page) ? chunk.main_page : chunk.boxes![0].page;
      const main = Math.max(0, found.findIndex((box) => box.main));
      found.forEach((box, i) => {
        const el = document.createElement('div');
        el.className = 'fp-mark';
        if (spoken === index + 1 && i === main) {
          el.setAttribute('role', 'img');
          el.setAttribute('aria-label', `Vị trí đoạn ${chunk!.index + 1} trên trang ${index + 1}`);
        } else el.setAttribute('aria-hidden', 'true');
        if (box.main) el.dataset.main = '';
        placeBox(el, box);
        if (i === 0 && index === chunkPage) el.innerHTML = badge;
        page.el.append(el);
      });
      return;
    }
    if (index < chunkPage || index > Math.max(chunkPage + 1, (chunk.main_page ?? 0) - 1)) return;
    const { width, height } = page.el.getBoundingClientRect();
    blocks(chunkRects(page, fold(chunk.text).text)).forEach((box, i) => {
      const el = document.createElement('div');
      el.className = 'fp-mark';
      el.style.left = `${((box.left - 8) / width) * 100}%`;
      el.style.top = `${((box.top - 5) / height) * 100}%`;
      el.style.width = `${((box.right - box.left + 16) / width) * 100}%`;
      el.style.height = `${((box.bottom - box.top + 10) / height) * 100}%`;
      if (i === 0 && index === chunkPage) el.innerHTML = badge;
      page.el.append(el);
    });
  }

  /** Pages already on screen do not draw again, so they are framed from here. */
  const markDrawn = () => pages.forEach((page, index) => page.drawn && mark(index));

  /** For chunks without a page number: the first page whose text holds the chunk. */
  async function findPage(needle: string, seq: number): Promise<number> {
    for (let index = 0; index < doc!.numPages; index++) {
      const content = await (await doc!.getPage(index + 1)).getTextContent();
      if (dead || seq !== selectSeq) return -1;
      const text = content.items.map((item) => ('str' in item ? item.str : '')).join(' ');
      if (sharedRuns(fold(text).text, needle).length) return index;
    }
    return -1;
  }

  async function select(next: Chunk | null) {
    chunk = next;
    chunkPage = -1;
    note.hidden = true;
    const seq = ++selectSeq;
    if (!doc) return; // applied once the file is open
    pages.forEach((_, index) => mark(index));
    if (!next) return;
    const needle = fold(next.text).text;
    const index = next.page != null && next.page <= pages.length ? next.page - 1 : await findPage(needle, seq);
    if (dead || seq !== selectSeq) return;
    if (index < 0) return say(`Không tìm thấy nguyên văn đoạn ${next.index + 1} trong tệp.`);
    chunkPage = index;
    // Open where most of the chunk is, not where its overlap starts.
    const target = next.main_page && next.main_page <= pages.length ? next.main_page - 1 : index;
    markDrawn();
    goTo(target);
    // The pane may refit while the page is being drawn, which starts that page again: wait for the drawing that stays.
    let drawnAt: number;
    do {
      drawnAt = zoom;
      await draw(target);
      if (dead || seq !== selectSeq) return;
    } while (drawnAt !== zoom);
    markDrawn();
    const box = pages[target].el.querySelector<HTMLElement>('.fp-mark[data-main]') ?? pages[target].el.querySelector<HTMLElement>('.fp-mark');
    if (!box) return say(`Không tìm thấy nguyên văn đoạn ${next.index + 1} trên trang ${target + 1}; đã mở trang này.`);
    const offset = box.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += offset - Math.max(24, (scroller.clientHeight - box.offsetHeight) / 3);
  }

  function say(text: string) {
    note.textContent = text;
    note.hidden = false;
  }

  // ---------- Navigation ----------
  function goTo(index: number) {
    scroller.scrollTop += pages[index].el.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 16;
    show(index);
  }

  function show(index: number) {
    current = index;
    if (document.activeElement !== pageInput) pageInput.value = String(index + 1);
    host.rail.querySelectorAll('[aria-current]').forEach((el) => el.removeAttribute('aria-current'));
    const thumb = host.rail.children[index] as HTMLElement | undefined;
    thumb?.setAttribute('aria-current', 'page');
    if (!thumb) return;
    // Scroll the rail only; scrollIntoView would move the whole window on small screens.
    const rail = host.rail.getBoundingClientRect();
    const at = thumb.getBoundingClientRect();
    if (at.top < rail.top) host.rail.scrollTop += at.top - rail.top - 8;
    else if (at.bottom > rail.bottom) host.rail.scrollTop += at.bottom - rail.bottom + 8;
  }

  /** The page under a line a third down the view. */
  function onScroll() {
    const line = scroller.getBoundingClientRect().top + scroller.clientHeight / 3;
    let lo = 0;
    let hi = pages.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (pages[mid].el.getBoundingClientRect().top <= line) lo = mid;
      else hi = mid - 1;
    }
    if (lo !== current) show(lo);
  }

  function apply(next: number) {
    zoomLabel.textContent = `${Math.round(next * 100)}%`;
    if (next === zoom && pages[0].el.style.width) return;
    const page = pages[current].el;
    const depth = (scroller.getBoundingClientRect().top - page.getBoundingClientRect().top) / (page.offsetHeight || 1);
    zoom = next;
    for (const item of pages) {
      release(item);
      place(item);
    }
    scroller.scrollTop += page.getBoundingClientRect().top - scroller.getBoundingClientRect().top + depth * page.offsetHeight;
    pages.forEach((item, index) => item.visible && draw(index));
  }

  function setZoom(step: 1 | -1 | 0) {
    if (!doc) return;
    if (step === 0) {
      mode = 'auto';
      return apply(fitZoom());
    }
    mode = 'free';
    const next = step > 0 ? ZOOMS.find((z) => z > zoom + 0.001) : [...ZOOMS].reverse().find((z) => z < zoom - 0.001);
    if (next) apply(next);
  }

  // ---------- Thumbnails ----------
  async function drawThumb(button: HTMLElement) {
    const paper = button.querySelector<HTMLElement>('.fp-thumb__paper')!;
    if (paper.childElementCount) return;
    const canvas = document.createElement('canvas');
    paper.append(canvas);
    try {
      const page = await doc!.getPage(Number(button.dataset.page));
      const base = page.getViewport({ scale: 1 });
      const scale = Math.min(72 / base.width, 96 / base.height);
      const viewport = page.getViewport({ scale: scale * Math.min(window.devicePixelRatio || 1, 2) });
      if (dead) return;
      canvas.width = Math.floor(viewport.width);
      canvas.height = Math.floor(viewport.height);
      paper.style.width = `${Math.floor(base.width * scale)}px`;
      paper.style.height = `${Math.floor(base.height * scale)}px`;
      await page.render({ canvas, viewport }).promise;
    } catch {
      paper.replaceChildren(); // tried again when it scrolls back into view; the page itself reports errors
    }
  }

  function buildRail() {
    host.rail.hidden = false;
    host.rail.innerHTML = pages
      .map(
        (_, i) => `<button type="button" class="fp-thumb" data-page="${i + 1}" aria-label="Trang ${i + 1}">
          <span class="ml-page fp-thumb__paper"></span><span class="fp-thumb__num">${i + 1}</span></button>`,
      )
      .join('');
    thumbWatcher = new IntersectionObserver(
      (entries) => entries.forEach((entry) => entry.isIntersecting && drawThumb(entry.target as HTMLElement)),
      { root: host.rail, rootMargin: '300px' },
    );
    for (const button of host.rail.children) thumbWatcher.observe(button);
  }

  const onRail = (ev: Event) => {
    const button = (ev.target as Element).closest<HTMLElement>('[data-page]');
    if (button) goTo(Number(button.dataset.page) - 1);
  };
  host.rail.addEventListener('click', onRail);
  host.tools.querySelectorAll<HTMLButtonElement>('[data-zoom]').forEach((button) => {
    button.addEventListener('click', () => setZoom(Number(button.dataset.zoom) as 1 | -1));
  });
  zoomLabel.addEventListener('click', () => {
    if (!doc) return;
    mode = mode === 'auto' ? 'width' : 'auto';
    apply(fitZoom());
  });
  pageInput.addEventListener('change', () => {
    const wanted = Math.round(Number(pageInput.value));
    if (doc && wanted >= 1) goTo(Math.min(wanted, pages.length) - 1);
    pageInput.value = String(current + 1);
  });
  pageInput.addEventListener('keydown', (ev) => ev.key === 'Enter' && pageInput.blur());

  async function open() {
    const pdfjs = await loadPdfjs();
    const { documentOptions } = await import('./pdfjs');
    if (dead) return;
    const large = host.file.size_bytes > STREAM_LIMIT;
    const task = pdfjs.getDocument({
      url: sourceHref(host.file.id, host.version),
      httpHeaders: authHeaders(),
      disableAutoFetch: large,
      disableStream: large,
      ...documentOptions,
    });
    destroyTask = () => void task.destroy();
    task.onPassword = () => {
      list.innerHTML = errorState('Tệp được đặt mật khẩu', new Error('Không xem trước được. Hãy tải xuống để mở.'));
      destroyTask();
    };
    const loaded = await task.promise;
    const first = await loaded.getPage(1);
    if (dead) return;
    doc = loaded;
    const base = first.getViewport({ scale: 1 });
    list.replaceChildren();
    pages = Array.from({ length: loaded.numPages }, (_, i) => {
      const el = document.createElement('div');
      el.className = 'ml-page fp-page';
      el.dataset.page = String(i + 1);
      list.append(el);
      return { el, size: i === 0 ? { width: base.width, height: base.height } : null, visible: false, drawn: 0, ready: null };
    });
    host.tools.querySelector('[data-total]')!.textContent = String(loaded.numPages);
    pageInput.style.width = `${String(loaded.numPages).length}ch`;
    zoom = fitZoom();
    pages.forEach(place);
    zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
    buildRail();
    show(0);
    pageWatcher = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const index = Number((entry.target as HTMLElement).dataset.page) - 1;
          const page = pages[index];
          page.visible = entry.isIntersecting;
          if (page.visible) draw(index);
          else if (page.drawn) release(page);
        }
      },
      { root: scroller, rootMargin: '600px 0px' },
    );
    pages.forEach((page) => pageWatcher!.observe(page.el));
    scroller.addEventListener('scroll', onScroll, { passive: true });
    resize = new ResizeObserver(() => mode !== 'free' && apply(fitZoom()));
    resize.observe(scroller);
    if (chunk) select(chunk);
  }

  open().catch((err) => {
    if (dead) return;
    list.innerHTML = errorState('Không thể hiển thị tệp PDF', err, { retry: true });
    list.querySelector('[data-retry]')?.addEventListener('click', () => {
      list.innerHTML = skeleton(4);
      open().catch((again) => {
        if (!dead) list.innerHTML = errorState('Không thể hiển thị tệp PDF', again);
      });
    });
  });

  return {
    select,
    zoom: setZoom,
    destroy() {
      dead = true;
      pageWatcher?.disconnect();
      thumbWatcher?.disconnect();
      resize?.disconnect();
      host.rail.removeEventListener('click', onRail);
      pages.forEach(release);
      destroyTask();
    },
  };
}

let library: Promise<typeof import('pdfjs-dist')> | null = null;

function loadPdfjs(): Promise<typeof import('pdfjs-dist')> {
  library ??= import('./pdfjs').then((module) => module.pdfjs);
  library.catch(() => (library = null)); // a failed download can be retried
  return library;
}
