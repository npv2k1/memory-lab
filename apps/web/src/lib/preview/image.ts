/** Bitmap images: fit or zoom, quarter turns, drag to pan. */
import { formatNumber } from '../core/format';
import { icon } from '../ui/icons';
import { skeleton } from '../ui/states';
import { fractions, placeBox } from './boxes';
import { convertedSource, mediaSource, noPreview } from './fallback';
import type { Chunk, Host, Viewer } from './types';

const ZOOMS = [0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 8];

export function imageViewer(host: Host, converted = false): Viewer {
  let dead = false;
  let zoom: number | null = null; // null = fit
  let turns = 0;
  let chunk: Chunk | null = null;
  let revealed: string | null = null; // the chunk already scrolled to
  let resize: ResizeObserver | null = null;
  const source = converted ? convertedSource(host) : mediaSource(host);

  host.stage.innerHTML = `<div class="fp-image">
    <div class="fp-scroll fp-image__scroll" tabindex="0" role="region" aria-label="Ảnh, kéo để di chuyển">
      <div class="fp-image__canvas">${skeleton(1)}</div>
    </div>
    <div class="ml-glass fp-zoombar" role="group" aria-label="Thu phóng">
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-step="-1" aria-label="Thu nhỏ">−</button>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm fp-zoom" data-fit title="Vừa khung">Vừa khung</button>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-step="1" aria-label="Phóng to">+</button>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm" data-turn aria-label="Xoay 90 độ">${icon('refresh', { size: 14 })}</button>
    </div>
  </div>`;
  const scroller = host.stage.querySelector<HTMLElement>('.fp-image__scroll')!;
  const canvas = host.stage.querySelector<HTMLElement>('.fp-image__canvas')!;
  const label = host.stage.querySelector<HTMLElement>('[data-fit]')!;
  const image = new Image();
  image.alt = host.file.filename;
  image.draggable = false;
  const overlay = document.createElement('div');
  overlay.className = 'fp-image__marks';
  const told = document.createElement('p'); // the frames in words, on screen only when there are none
  told.className = 'ds-sr-only';
  told.setAttribute('role', 'status');
  host.stage.querySelector('.fp-image')!.prepend(told);

  const quarter = () => turns % 2 === 1;
  const fitScale = () => {
    const width = quarter() ? image.naturalHeight : image.naturalWidth;
    const height = quarter() ? image.naturalWidth : image.naturalHeight;
    return Math.min(1, (scroller.clientWidth - 32) / width, (scroller.clientHeight - 80) / height);
  };
  const scale = () => zoom ?? Math.max(0.01, fitScale());

  function layout() {
    if (!image.naturalWidth) return;
    const s = scale();
    const width = image.naturalWidth * s;
    const height = image.naturalHeight * s;
    canvas.style.width = `${quarter() ? height : width}px`;
    canvas.style.height = `${quarter() ? width : height}px`;
    // The overlay covers the image exactly, so its frames follow zoom and rotation.
    for (const el of [image, overlay]) {
      el.style.width = `${width}px`;
      el.style.height = `${height}px`;
      el.style.transform = `translate(-50%, -50%) rotate(${turns * 90}deg)`;
    }
    label.textContent = zoom === null ? 'Vừa khung' : `${formatNumber(Math.round(s * 100))}%`;
  }

  /** Frame the selected chunk; when the selection changes, bring its main part into view. */
  function mark() {
    if (!image.naturalWidth) return; // applied once the image is loaded
    const size = { width: image.naturalWidth, height: image.naturalHeight };
    const found = fractions(chunk?.boxes ?? [], size);
    const frames = found.map((box) => {
      const el = document.createElement('div');
      el.className = 'fp-mark';
      placeBox(el, box);
      return el;
    });
    overlay.replaceChildren(...frames);
    const missing = !!chunk?.boxes?.length && !frames.length; // `[]`: nothing was ever placed
    told.className = missing ? 'fp-pdf__note' : 'ds-sr-only';
    const words = missing
      ? `Không khoanh được đoạn ${chunk!.index + 1} trên ảnh.`
      : frames.length
        ? `Đã khoanh đoạn ${chunk!.index + 1} trên ảnh: ${chunk!.text.slice(0, 200)}`
        : '';
    if (told.textContent !== words) told.textContent = words; // a repeat would be read out again
    if (!chunk) revealed = null;
    if (!frames.length || revealed === chunk!.id) return; // a refresh of the file leaves the view alone
    revealed = chunk!.id;
    const view = scroller.getBoundingClientRect();
    const at = frames[Math.max(0, found.findIndex((box) => box.main))].getBoundingClientRect();
    scroller.scrollLeft += at.left + at.width / 2 - (view.left + view.width / 2);
    scroller.scrollTop += at.top + at.height / 2 - (view.top + view.height / 2);
  }

  function setZoom(step: 1 | -1 | 0) {
    if (!step) zoom = null;
    else {
      const now = scale();
      zoom = (step > 0 ? ZOOMS.find((z) => z > now + 0.001) : [...ZOOMS].reverse().find((z) => z < now - 0.001)) ?? now;
    }
    layout();
  }

  host.stage.querySelectorAll<HTMLButtonElement>('[data-step]').forEach((button) => {
    button.addEventListener('click', () => setZoom(Number(button.dataset.step) as 1 | -1));
  });
  label.addEventListener('click', () => setZoom(0));
  host.stage.querySelector('[data-turn]')!.addEventListener('click', () => {
    turns = (turns + 1) % 4;
    layout();
  });

  let grab: { x: number; y: number; left: number; top: number } | null = null;
  scroller.addEventListener('pointerdown', (ev) => {
    if (ev.button !== 0 || ev.pointerType === 'touch') return; // touch scrolls natively
    grab = { x: ev.clientX, y: ev.clientY, left: scroller.scrollLeft, top: scroller.scrollTop };
    scroller.setPointerCapture(ev.pointerId);
  });
  scroller.addEventListener('pointermove', (ev) => {
    if (!grab) return;
    scroller.scrollLeft = grab.left - (ev.clientX - grab.x);
    scroller.scrollTop = grab.top - (ev.clientY - grab.y);
  });
  scroller.addEventListener('pointerup', () => (grab = null));
  scroller.addEventListener('pointercancel', () => (grab = null));

  const failed = (reason = 'tệp bị hỏng hoặc trình duyệt không đọc được định dạng này.') => {
    if (!dead) noPreview(host, `Không tải được ảnh: ${reason}`);
  };
  image.addEventListener('load', () => {
    if (dead) return;
    canvas.replaceChildren(image, overlay);
    host.meta(['Ảnh', `${image.naturalWidth} × ${image.naturalHeight} px`]);
    layout();
    mark();
    resize = new ResizeObserver(layout);
    resize.observe(scroller);
  });
  image.addEventListener('error', () => failed());
  // The server says why it could not convert a picture.
  source.url.then((url) => !dead && (image.src = url), (err) => failed(converted ? (err as Error).message : undefined));

  return {
    select(next, asked) {
      if (asked) revealed = null;
      chunk = next;
      mark();
    },
    zoom: setZoom,
    destroy() {
      dead = true;
      resize?.disconnect();
      source.release();
    },
  };
}
